"""Upgrade-pass tests — Jay's Graphic Arts (v1.2).

Verifies the canonical numbers, the version bump, the Stripe mode
wiring, the Supabase unconfigured fallback, the owner-only BCT
verdict endpoint, and that the public sales page carries prices but
no owner route and no BCT content. Fake keys only, no network.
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
from supabase_store import SupabaseStore  # noqa: E402


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "jga_server_upgrade", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jga_server_upgrade"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None):
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            try:
                return r.status, json.loads(data.decode())
            except ValueError:
                return r.status, data.decode()
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_key = os.environ.get("STRIPE_SECRET_KEY")
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_for_tests_only"
        cls._saved_token = os.environ.get("JGA_OWNER_SETUP_TOKEN")
        os.environ["JGA_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        cls.mod = load_isolated_server()
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        _, r = call(cls.base, "/api/setup-owner", {
            "password": "owner-pass-123",
            "setup_token": os.environ["JGA_OWNER_SETUP_TOKEN"]})
        assert r.get("ok"), r
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})
        cls.owner = r["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        if cls._saved_token is None:
            os.environ.pop("JGA_OWNER_SETUP_TOKEN", None)
        else:
            os.environ["JGA_OWNER_SETUP_TOKEN"] = cls._saved_token
        if cls._saved_key is None:
            os.environ.pop("STRIPE_SECRET_KEY", None)
        else:
            os.environ["STRIPE_SECRET_KEY"] = cls._saved_key

    def _client(self, name):
        email = "%s@example.com" % name
        s, _ = call(self.base, "/api/clients",
                    {"name": name, "email": email, "password": "client-pass-123"})
        self.assertEqual(s, 200)
        s, login = call(self.base, "/api/login-client",
                        {"email": email, "password": "client-pass-123"})
        return login["token"]

    def test_version_bumped_and_consistent(self):
        s, h = call(self.base, "/api/health")
        self.assertEqual(h["version"], "1.2.0-render")
        with open(os.path.join(HERE, "app.json")) as f:
            app_json = json.load(f)
        self.assertEqual(app_json["version"], "1.2.0-render")

    def test_canonical_package_prices(self):
        s, cat = call(self.base, "/api/public")
        prices = {p["id"]: p["price_cents"] for p in cat["packages"]}
        self.assertEqual(prices, {"quick": 7500, "logo": 35000, "brand": 75000,
                                  "launch": 125000, "social": 29900,
                                  "design-subscription": 49900})

    def test_deposit_is_35_percent_and_discounts_apply(self):
        tok = self._client("UpgradeAlice")
        s, o = call(self.base, "/api/orders",
                    {"package_id": "logo", "brief": "Logo"}, tok)
        self.assertEqual(o["price_cents"], 35000)
        self.assertEqual(o["deposit_cents"], 12250)
        self.assertEqual(o["balance_cents"], 22750)
        for code, expected in (("ARTIST30", 24500), ("ARTIST40", 21000),
                               ("ARTIST50", 17500)):
            s, d = call(self.base, "/api/orders",
                        {"package_id": "logo", "brief": "Logo",
                         "discount_code": code}, tok)
            self.assertEqual(s, 200, d)
            self.assertEqual(d["price_cents"], expected, code)
            self.assertEqual(d["discount_code"], code)
            self.assertEqual(d["deposit_cents"], (expected * 35 + 50) // 100, code)

    def test_stripe_mode_follows_the_environment(self):
        saved = os.environ.get("STRIPE_SECRET_KEY")
        try:
            os.environ["STRIPE_SECRET_KEY"] = "sk_live_fake_for_tests_only"
            _, h = call(self.base, "/api/health")
            self.assertEqual(h["stripe_mode"], "live")
            os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_for_tests_only"
            _, h = call(self.base, "/api/health")
            self.assertEqual(h["stripe_mode"], "test")
            os.environ.pop("STRIPE_SECRET_KEY", None)
            _, h = call(self.base, "/api/health")
            self.assertEqual(h["stripe_mode"], "not_configured")
            self.assertFalse(h["stripe_configured"])
        finally:
            if saved is None:
                os.environ.pop("STRIPE_SECRET_KEY", None)
            else:
                os.environ["STRIPE_SECRET_KEY"] = saved

    def test_supabase_unconfigured_falls_back_cleanly(self):
        saved_url = os.environ.pop("SUPABASE_URL", None)
        saved_key = os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
        try:
            store = SupabaseStore.from_env()
            self.assertFalse(store.configured)
            self.assertFalse(store.initialize())
        finally:
            if saved_url is not None:
                os.environ["SUPABASE_URL"] = saved_url
            if saved_key is not None:
                os.environ["SUPABASE_SERVICE_ROLE_KEY"] = saved_key

    def test_bct_verify_endpoint_verdict_and_tamper(self):
        tok = self._client("UpgradeBob")
        s, o = call(self.base, "/api/orders",
                    {"package_id": "logo", "brief": "Verify me"}, tok)
        oid = o["order_id"]
        # No transition yet: unchained, not a failure.
        s, v = call(self.base, "/api/owner/bct/verify", None, self.owner)
        self.assertEqual(s, 200, v)
        self.assertTrue(v["all_verified"])
        self.assertEqual(v["unchained"], 1)
        self.assertIsNone(v["evidence_chain_valid"])  # in-memory store
        # One certified transition chains the head: verified.
        call(self.base, "/api/orders/%s/state" % oid, {"state": "IN_DESIGN"},
             self.owner)
        s, v = call(self.base, "/api/owner/bct/verify", None, self.owner)
        self.assertTrue(v["all_verified"])
        self.assertEqual(v["chained"], 1)
        self.assertEqual(v["unverified"], [])
        # A tampered head is caught by the recompute.
        self.mod.APP._bct_chain_head[oid] = "sha256:" + "0" * 64
        s, v = call(self.base, "/api/owner/bct/verify", None, self.owner)
        self.assertFalse(v["all_verified"])
        self.assertEqual(v["unverified"], [oid])
        # Owner-only: the public cannot ask for a verdict.
        s, _ = call(self.base, "/api/owner/bct/verify")
        self.assertEqual(s, 400)

    def test_public_sales_page_has_prices_but_no_owner_or_bct(self):
        s, body = call(self.base, "/")
        self.assertEqual(s, 200)
        for text in ("$75", "$1,250", "$299", "35%"):
            self.assertIn(text, body)
        self.assertNotIn("jga-owner-7f3k9q2x", body)
        self.assertNotIn("chain_head", body)
        self.assertNotIn("/api/owner/bct", body)

    def test_outbox_policy_still_served_after_upgrade(self):
        s, policy = call(self.base, "/api/outbox/policy")
        self.assertEqual(s, 200)
        self.assertIn("first-ever visit", policy["boundary"])


if __name__ == "__main__":
    unittest.main()
