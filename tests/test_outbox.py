"""Offline outbox tests — Jay's Graphic Arts (v1.2).

Covers the queue-while-offline / sync-on-reconnect / no-double-apply
contract at both levels: the pure outbox module, and the real server
in a thread (fake sk_test_ key only — never a real key, no network,
no real charges).

What is asserted here — and what is NOT:
- Replaying an idempotency key returns the original result and
  applies nothing twice (orders, client signup, payment recording).
- A queued order syncs once; the same batch replayed syncs nothing
  new (idempotent_replay).
- A payment queued offline is NEVER auto-applied: an unknown key
  goes to needs-review and no payment is recorded.
- A payment attempt offline is classified pending-not-paid.
- The policy endpoint states the honest boundary.
- A sync without a session fails the authed items (they are kept,
  not dropped); the public signup kind syncs without a session.
- Stale marking carries a timestamp and never pretends to be fresh.
NOT covered here (browser-only, needs a live browser): the
localStorage queue in frontend/outbox.js, the service-worker cache,
and the on-screen PENDING list. Those are code-reviewed, not
pytest-proven — the report says so plainly.
"""
import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import outbox as outbox_mod  # noqa: E402
from outbox import Outbox, classify, new_idempotency_key, stale_mark  # noqa: E402


def load_isolated_server():
    """Load server.py a second time under an isolated module name, so
    this file's owner setup cannot disturb tests/test_server.py
    (which asserts its own setup-owner succeeds on the shared
    module) — the same pattern tests/test_public_owner.py uses."""
    spec = importlib.util.spec_from_file_location(
        "jga_server_outbox", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jga_server_outbox"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None, headers=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers=h,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestOutboxModule(unittest.TestCase):
    def test_keys_are_unique(self):
        keys = {new_idempotency_key() for _ in range(50)}
        self.assertEqual(len(keys), 50)

    def test_classify_payment_is_never_auto_retried(self):
        p = classify("payment.record")
        self.assertFalse(p["auto_retry"])
        self.assertTrue(p["is_payment"])
        self.assertIn("review_reason", p)

    def test_classify_order_is_auto_retry(self):
        self.assertTrue(classify("order.create")["auto_retry"])
        self.assertFalse(classify("order.create")["is_payment"])
        self.assertTrue(classify("client.signup")["auto_retry"])

    def test_classify_unknown_kind_is_never_auto_applied(self):
        p = classify("something.made.up")
        self.assertFalse(p["auto_retry"])
        self.assertIn("owner must decide", p["review_reason"])

    def test_enqueue_dedups_by_key(self):
        box = Outbox()
        item, created = box.enqueue({"idempotency_key": "k1", "kind": "order.create",
                                     "path": "/api/orders", "body": {}})
        self.assertTrue(created)
        same, created2 = box.enqueue({"idempotency_key": "k1", "kind": "order.create",
                                      "path": "/api/orders", "body": {}})
        self.assertFalse(created2)
        self.assertIs(item, same)
        self.assertEqual(len(box.pending()), 1)

    def test_synced_items_leave_the_pending_queue(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k1", "kind": "order.create", "body": {}})
        box.enqueue({"idempotency_key": "k2", "kind": "order.create", "body": {}})
        box.mark_synced("k1", {"order_id": "order-0001"})
        self.assertEqual([i["idempotency_key"] for i in box.pending()], ["k2"])
        self.assertEqual(box.get("k1")["status"], "synced")

    def test_needs_review_keeps_the_item_visible(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k9", "kind": "payment.record", "body": {}})
        box.mark_needs_review("k9", "check Stripe first")
        item = box.get("k9")
        self.assertEqual(item["status"], "needs-review")
        self.assertEqual(item["last_error"], "check Stripe first")
        self.assertEqual(len(box.pending()), 1)  # kept, not dropped

    def test_public_list_never_shows_bodies(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k1", "kind": "client.signup",
                     "body": {"password": "super-secret-123"}})
        listed = json.dumps(box.public_list())
        self.assertNotIn("super-secret-123", listed)
        self.assertIn("client.signup", listed)

    def test_stale_mark_is_timestamped_and_flagged(self):
        marked = stale_mark({"price_cents": 35000}, cached_at="2026-11-16T08:00:00Z")
        self.assertTrue(marked["stale"])
        self.assertEqual(marked["cached_at"], "2026-11-16T08:00:00Z")
        self.assertEqual(marked["data"]["price_cents"], 35000)


class TestOutboxServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Fake test key only (never a real key).
        cls._saved_key = os.environ.get("STRIPE_SECRET_KEY")
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_for_tests_only"
        cls._saved_token = os.environ.get("JGA_OWNER_SETUP_TOKEN")
        os.environ["JGA_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        cls.mod = load_isolated_server()
        cls._saved_verify = cls.mod.verify_stripe_payment
        def fake_stripe_payment(payment_intent_id, expected_amount_cents, order_id):
            if not isinstance(payment_intent_id, str) or not payment_intent_id.startswith("pi_"):
                from jga import JGAError
                raise JGAError("only a Stripe PaymentIntent ID (pi_) is accepted")
            return {"id": payment_intent_id, "status": "succeeded",
                    "currency": "usd", "amount_received": expected_amount_cents,
                    "livemode": False, "metadata": {"order_id": order_id}}
        cls.mod.verify_stripe_payment = fake_stripe_payment
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        _, r = call(cls.base, "/api/setup-owner", {
            "password": "owner-pass-123",
            "setup_token": os.environ["JGA_OWNER_SETUP_TOKEN"]})
        assert r.get("ok")
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})
        cls.owner = r["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.mod.verify_stripe_payment = cls._saved_verify
        if cls._saved_token is None:
            os.environ.pop("JGA_OWNER_SETUP_TOKEN", None)
        else:
            os.environ["JGA_OWNER_SETUP_TOKEN"] = cls._saved_token
        if cls._saved_key is None:
            os.environ.pop("STRIPE_SECRET_KEY", None)
        else:
            os.environ["STRIPE_SECRET_KEY"] = cls._saved_key

    def _client(self, name):
        b = self.base
        email = "%s@example.com" % name
        s, _ = call(b, "/api/clients", {"name": name, "email": email,
                                        "password": "client-pass-123"})
        self.assertEqual(s, 200)
        s, login = call(b, "/api/login-client", {"email": email,
                                                 "password": "client-pass-123"})
        self.assertEqual(s, 200)
        return login["token"]

    def test_policy_states_the_honest_boundary(self):
        s, policy = call(self.base, "/api/outbox/policy")
        self.assertEqual(s, 200)
        self.assertIn("first-ever visit", policy["boundary"])
        self.assertIn("never claimed as", policy["boundary"])
        self.assertFalse(policy["kinds"]["payment.record"]["auto_retry"])
        self.assertTrue(policy["kinds"]["payment.record"]["is_payment"])
        self.assertTrue(policy["kinds"]["order.create"]["auto_retry"])

    def test_same_idempotency_key_creates_one_order(self):
        tok = self._client("OutboxAlice")
        key = new_idempotency_key()
        s, o1 = call(self.base, "/api/orders",
                     {"package_id": "logo", "brief": "Bold logo"}, tok,
                     headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, o1)
        s, o2 = call(self.base, "/api/orders",
                     {"package_id": "logo", "brief": "Bold logo"}, tok,
                     headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, o2)
        self.assertEqual(o1["order_id"], o2["order_id"])
        self.assertTrue(o2.get("idempotent_replay"))
        s, mine = call(self.base, "/api/orders", None, tok)
        self.assertEqual(len([o for o in mine if o["order_id"] == o1["order_id"]]), 1)

    def test_different_keys_create_different_orders(self):
        tok = self._client("OutboxBob")
        s, o1 = call(self.base, "/api/orders",
                     {"package_id": "quick", "brief": "Help"}, tok,
                     headers={"Idempotency-Key": new_idempotency_key()})
        s, o2 = call(self.base, "/api/orders",
                     {"package_id": "quick", "brief": "Help"}, tok,
                     headers={"Idempotency-Key": new_idempotency_key()})
        self.assertEqual(s, 200)
        self.assertNotEqual(o1["order_id"], o2["order_id"])

    def test_sync_replays_a_queued_order_once(self):
        tok = self._client("OutboxCarol")
        key = new_idempotency_key()
        items = [{"idempotency_key": key, "kind": "order.create",
                  "path": "/api/orders",
                  "body": {"package_id": "logo", "brief": "Synced logo"}}]
        s, r1 = call(self.base, "/api/outbox/sync", {"items": items}, tok)
        self.assertEqual(s, 200, r1)
        self.assertEqual(r1["results"][0]["status"], "synced")
        oid = r1["results"][0]["result"]["order_id"]
        # The exact same batch, delivered again (retry after a lost
        # response): replays, applies nothing new.
        s, r2 = call(self.base, "/api/outbox/sync", {"items": items}, tok)
        self.assertEqual(r2["results"][0]["status"], "synced")
        self.assertTrue(r2["results"][0]["idempotent_replay"])
        self.assertEqual(r2["results"][0]["result"]["order_id"], oid)
        s, mine = call(self.base, "/api/orders", None, tok)
        self.assertEqual(len([o for o in mine if o["order_id"] == oid]), 1)

    def test_sync_of_a_direct_post_key_does_not_double_apply(self):
        # The lost-response case: the direct POST applied, the client
        # never saw it, the queued copy syncs with the SAME key.
        tok = self._client("OutboxDave")
        key = new_idempotency_key()
        s, o = call(self.base, "/api/orders",
                    {"package_id": "logo", "brief": "Lost response"}, tok,
                    headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, o)
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": key, "kind": "order.create",
             "path": "/api/orders",
             "body": {"package_id": "logo", "brief": "Lost response"}}]}, tok)
        self.assertEqual(r["results"][0]["status"], "synced")
        self.assertTrue(r["results"][0]["idempotent_replay"])
        self.assertEqual(r["results"][0]["result"]["order_id"], o["order_id"])
        s, mine = call(self.base, "/api/orders", None, tok)
        self.assertEqual(len(mine), 1)

    def test_payment_queued_offline_is_never_auto_applied(self):
        tok = self._client("OutboxErin")
        s, o = call(self.base, "/api/orders",
                    {"package_id": "logo", "brief": "Pay me"}, tok)
        self.assertEqual(s, 200, o)
        oid = o["order_id"]
        # A payment with a key the server has never seen: needs-review,
        # and nothing is recorded.
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "payment.record",
             "path": "/api/orders/%s/record-payment" % oid,
             "body": {"order_id": oid, "stripe_object_id": "pi_testoffline1",
                      "amount_cents": 12250, "kind": "deposit"}}]}, self.owner)
        self.assertEqual(s, 200, r)
        self.assertEqual(r["results"][0]["status"], "needs-review")
        s, mine = call(self.base, "/api/orders/" + oid, None, tok)
        self.assertFalse(mine["deposit_paid"])
        self.assertEqual(mine["payments"], [])

    def test_payment_replay_returns_the_original_record_once(self):
        tok = self._client("OutboxFrank")
        s, o = call(self.base, "/api/orders",
                    {"package_id": "logo", "brief": "Replay pay"}, tok)
        oid = o["order_id"]
        key = new_idempotency_key()
        body = {"stripe_object_id": "pi_testreplay1", "amount_cents": 12250,
                "kind": "deposit"}
        s, p1 = call(self.base, "/api/orders/%s/record-payment" % oid, body,
                     self.owner, headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, p1)
        self.assertTrue(p1["deposit_paid"])
        # Same key again — direct or via sync — replays, records nothing new.
        s, p2 = call(self.base, "/api/orders/%s/record-payment" % oid, body,
                     self.owner, headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, p2)
        self.assertTrue(p2.get("idempotent_replay"))
        self.assertEqual(len(p2["payments"]), 1)
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": key, "kind": "payment.record",
             "path": "/api/orders/%s/record-payment" % oid,
             "body": dict(body, order_id=oid)}]}, self.owner)
        self.assertEqual(r["results"][0]["status"], "synced")
        self.assertTrue(r["results"][0]["idempotent_replay"])
        s, mine = call(self.base, "/api/orders/" + oid, None, tok)
        self.assertEqual(len(mine["payments"]), 1)

    def test_sync_without_a_session_fails_authed_items_but_not_signup(self):
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "order.create",
             "path": "/api/orders",
             "body": {"package_id": "logo", "brief": "No session"}},
            {"idempotency_key": new_idempotency_key(), "kind": "client.signup",
             "path": "/api/clients",
             "body": {"name": "OutboxGrace", "email": "grace-outbox@example.com",
                      "password": "grace-pass-123"}}]})
        self.assertEqual(s, 200, r)
        self.assertEqual(r["results"][0]["status"], "failed")
        self.assertIn("sign in", r["results"][0]["error"])
        self.assertEqual(r["results"][1]["status"], "synced")

    def test_sync_unknown_kind_goes_to_review_not_to_the_engine(self):
        tok = self._client("OutboxHank")
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "do.anything",
             "path": "/api/orders", "body": {}}]}, tok)
        self.assertEqual(r["results"][0]["status"], "needs-review")
        s, mine = call(self.base, "/api/orders", None, tok)
        self.assertEqual(mine, [])


if __name__ == "__main__":
    unittest.main()
