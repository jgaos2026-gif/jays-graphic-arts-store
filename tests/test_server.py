"""Jay's Graphic Arts server tests — stdlib only. Starts the real server in a thread."""
import json
import os
import sys
import threading
import unittest
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as server_module  # noqa: E402
from server import ThreadingHTTPServer, Handler  # noqa: E402

LINKS = {
    "quick": ("https://buy.stripe.com/test_aFa3cxgJN2285H586SdAk04",
              "https://buy.stripe.com/test_fZu9AV2SX7msb1pcn8dAk0n",
              "https://buy.stripe.com/test_6oUbJ3515gX26L9af0dAk0d"),
    "logo": ("https://buy.stripe.com/test_8x28wReBF8qwb1p9aWdAk05",
             "https://buy.stripe.com/test_4gMfZjgJN0Y40mL0EqdAk0o",
             "https://buy.stripe.com/test_00w3cx659ayEedBgDodAk0e"),
    "brand": ("https://buy.stripe.com/test_28EfZj9hl4ag3yX5YKdAk06",
              "https://buy.stripe.com/test_bJeeVfeBF6ioc5tdrcdAk0p",
              "https://buy.stripe.com/test_5kQ4gBeBFeOUd9xevgdAk0f"),
    "launch": ("https://buy.stripe.com/test_bJe9AV659ayE8Th5YKdAk07",
               "https://buy.stripe.com/test_6oU9AV8dh36c5H586SdAk0q",
               "https://buy.stripe.com/test_fZucN7bpt4ag4D10EqdAk0g"),
}


def call(base, path, body=None, token=None):
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestJGA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Fake test key only (never a real key): record_payment() is
        # fail-closed and refuses to record anything with no key set.
        cls._saved_key = os.environ.get("STRIPE_SECRET_KEY")
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_for_tests_only"
        cls._saved_token = os.environ.get("JGA_OWNER_SETUP_TOKEN")
        os.environ["JGA_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls._saved_verify = server_module.verify_stripe_payment
        def fake_stripe_payment(payment_intent_id, expected_amount_cents, order_id):
            if not isinstance(payment_intent_id, str) or not payment_intent_id.startswith("pi_"):
                from jga import JGAError
                raise JGAError("only a Stripe PaymentIntent ID (pi_) is accepted")
            return {"id": payment_intent_id, "status": "succeeded",
                    "currency": "usd", "amount_received": expected_amount_cents,
                    "livemode": False, "metadata": {"order_id": order_id}}
        server_module.verify_stripe_payment = fake_stripe_payment
        _, r = call(cls.base, "/api/setup-owner", {
            "password": "owner-pass-123",
            "setup_token": os.environ["JGA_OWNER_SETUP_TOKEN"]
        })
        assert r.get("ok")
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})
        cls.owner = r["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        server_module.verify_stripe_payment = cls._saved_verify
        if cls._saved_token is None:
            os.environ.pop("JGA_OWNER_SETUP_TOKEN", None)
        else:
            os.environ["JGA_OWNER_SETUP_TOKEN"] = cls._saved_token
        if cls._saved_key is None:
            os.environ.pop("STRIPE_SECRET_KEY", None)
        else:
            os.environ["STRIPE_SECRET_KEY"] = cls._saved_key

    def test_health_and_public(self):
        s, h = call(self.base, "/api/health")
        self.assertEqual(s, 200)
        self.assertEqual(h["stripe_mode"], "test")
        s, cat = call(self.base, "/api/public")
        self.assertEqual(s, 200)
        self.assertEqual(len(cat["packages"]), 6)
        self.assertTrue(len(cat["services"]) >= 11)
        self.assertEqual(cat["business"]["phone"], "(779) 381-3167")
        # Stripe links are the real test-mode links, verbatim
        s, links = call(self.base, "/api/stripe/links")
        pkgs = {p["id"]: p for p in links["packages"]}
        for pid, (full, dep, bal) in LINKS.items():
            self.assertEqual(pkgs[pid]["full_link"], full, pid)
            self.assertEqual(pkgs[pid]["deposit_link"], dep, pid)
            self.assertEqual(pkgs[pid]["balance_link"], bal, pid)
        # Social Design / Design Subscription have no Stripe price yet
        self.assertIsNone(pkgs["social"]["price_id"])
        self.assertIsNone(pkgs["design-subscription"]["price_id"])

    def test_vistaprint_quote_example(self):
        # $50.00 cost + $8.00 delivery -> $60.00 + $8.00 = $68.00 x 1.05 = $71.40
        s, q = call(self.base, "/api/vistaprint/quote",
                    {"vistaprint_cost_cents": 5000, "delivery_cents": 800})
        self.assertEqual(s, 200)
        self.assertEqual(q["product_cents"], 6000)
        self.assertEqual(q["delivery_cents"], 800)
        self.assertEqual(q["subtotal_cents"], 6800)
        self.assertEqual(q["final_markup_cents"], 340)
        self.assertEqual(q["total_cents"], 7140)
        s, _ = call(self.base, "/api/vistaprint/quote",
                    {"vistaprint_cost_cents": -100, "delivery_cents": 0})
        self.assertEqual(s, 400)

    def test_order_flow_end_to_end(self):
        b, owner = self.base, self.owner
        # two clients; second must never see the first's orders
        s, c1 = call(b, "/api/clients", {"name": "Alice", "email": "alice@example.com",
                                         "password": "alice-pass-123"})
        self.assertEqual(s, 200, c1)
        s, l1 = call(b, "/api/login-client", {"email": "alice@example.com",
                                              "password": "alice-pass-123"})
        atok = l1["token"]
        s, c2 = call(b, "/api/clients", {"name": "Bob", "email": "bob@example.com",
                                         "password": "bob-pass-123"})
        s, l2 = call(b, "/api/login-client", {"email": "bob@example.com",
                                              "password": "bob-pass-123"})
        btok = l2["token"]
        # unauthenticated order must be refused
        s, _ = call(b, "/api/orders", {"package_id": "logo", "brief": "logo please"})
        self.assertEqual(s, 400)
        # Alice orders Logo Launch: $350, deposit $122.50, balance $227.50
        s, o = call(b, "/api/orders", {"package_id": "logo", "brief": "Bold logo"},
                    atok)
        self.assertEqual(s, 200, o)
        self.assertEqual(o["price_cents"], 35000)
        self.assertEqual(o["deposit_cents"], 12250)
        self.assertEqual(o["balance_cents"], 22750)
        oid = o["order_id"]
        # Bob cannot see Alice's order
        s, _ = call(b, "/api/orders/" + oid, None, btok)
        self.assertEqual(s, 400)
        s, mine = call(b, "/api/orders", None, btok)
        self.assertEqual(mine, [])
        # owner cannot deliver before proof approval + full payment
        call(b, "/api/orders/%s/state" % oid, {"state": "IN_DESIGN"}, owner)
        call(b, "/api/orders/%s/state" % oid, {"state": "PROOF_SENT"}, owner)
        s, _ = call(b, "/api/orders/%s/state" % oid, {"state": "DELIVERED"}, owner)
        self.assertEqual(s, 400)
        # wrong-amount payment refused; missing Stripe id refused
        s, _ = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_test123", "amount_cents": 9999,
                     "kind": "deposit"}, owner)
        self.assertEqual(s, 400)
        s, _ = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "not-a-stripe-id", "amount_cents": 12250,
                     "kind": "deposit"}, owner)
        self.assertEqual(s, 400)
        # A prefix-only PaymentIntent lookalike must not become a URL/path payload.
        s, _ = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_test/../../api", "amount_cents": 12250,
                     "kind": "deposit"}, owner)
        self.assertEqual(s, 400)
        # deposit recorded, then client approves the proof
        s, o = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_testdeposit", "amount_cents": 12250,
                     "kind": "deposit"}, owner)
        self.assertEqual(s, 200)
        self.assertTrue(o["deposit_paid"])
        # A PaymentIntent already consumed by one order cannot be replayed
        # against another order, even if the amounts happen to match.
        s, other = call(b, "/api/orders", {"package_id": "logo", "brief": "Second logo"}, atok)
        self.assertEqual(s, 200)
        s, _ = call(b, "/api/orders/%s/record-payment" % other["order_id"],
                    {"stripe_object_id": "pi_testdeposit",
                     "amount_cents": 12250, "kind": "deposit"}, owner)
        self.assertEqual(s, 400)
        # A full payment cannot be stacked on top of an already-recorded deposit.
        s, _ = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_testfullafterdeposit",
                     "amount_cents": 35000, "kind": "full"}, owner)
        self.assertEqual(s, 400)
        # A Stripe object cannot be reused for another payment on this order.
        s, _ = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_testdeposit",
                     "amount_cents": 22750, "kind": "balance"}, owner)
        self.assertEqual(s, 400)
        s, o = call(b, "/api/orders/%s/approve-proof" % oid, {}, atok)
        self.assertEqual(s, 200)
        self.assertEqual(o["state"], "PROOF_APPROVED")
        # still cannot deliver: balance unpaid
        s, _ = call(b, "/api/orders/%s/state" % oid, {"state": "DELIVERED"}, owner)
        self.assertEqual(s, 400)
        s, o = call(b, "/api/orders/%s/record-payment" % oid,
                    {"stripe_object_id": "pi_testbalance", "amount_cents": 22750,
                     "kind": "balance"}, owner)
        self.assertEqual(s, 200)
        self.assertTrue(o["paid_in_full"])
        s, o = call(b, "/api/orders/%s/state" % oid, {"state": "DELIVERED"}, owner)
        self.assertEqual(s, 200)
        self.assertTrue(o["clean_files_released"])

    def test_print_order_uses_vistaprint_formula(self):
        b, owner = self.base, self.owner
        s, l1 = call(b, "/api/login-client", {"email": "alice@example.com",
                                              "password": "alice-pass-123"})
        atok = l1["token"]
        s, o = call(b, "/api/orders", {"print_product_id": "print-flyers",
                                       "brief": "100 flyers",
                                       "vistaprint_cost_cents": 1,
                                       "delivery_cents": 0}, atok)
        self.assertEqual(s, 200, o)
        self.assertTrue(o["quote_pending"])
        self.assertIsNone(o["price_cents"])
        # A client cannot set their own print price. Only owner quote can price it.
        oid = o["order_id"]
        s, _ = call(b, "/api/orders/%s/vistaprint-quote" % oid,
                    {"vistaprint_cost_cents": 5000, "delivery_cents": 800}, atok)
        self.assertEqual(s, 400)
        s, o = call(b, "/api/orders/%s/vistaprint-quote" % oid,
                    {"vistaprint_cost_cents": 5000, "delivery_cents": 800}, owner)
        self.assertEqual(s, 200, o)
        self.assertFalse(o["quote_pending"])
        self.assertEqual(o["price_cents"], 7140)
        self.assertEqual(o["deposit_cents"], 2499)  # 35% of 7140
        self.assertEqual(o["vistaprint"]["total_cents"], 7140)


    def test_monthly_order_first_month_half_off(self):
        # John's rule (2026-11-16): monthly packages are first month
        # half off, paid in full to start — no 35% deposit, no balance.
        b = self.base
        s, _ = call(b, "/api/clients", {"name": "Monthly Mia",
                                        "email": "mia@example.com",
                                        "password": "mia-pass-123"})
        self.assertEqual(s, 200)
        s, l1 = call(b, "/api/login-client", {"email": "mia@example.com",
                                              "password": "mia-pass-123"})
        atok = l1["token"]
        s, o = call(b, "/api/orders", {"package_id": "social",
                                       "brief": "Social posts"},
                    atok)
        self.assertEqual(s, 200, o)
        self.assertEqual(o["billing"], "monthly")
        self.assertEqual(o["full_price_cents"], 29900)
        self.assertEqual(o["price_cents"], 14950)
        self.assertEqual(o["deposit_cents"], 14950)
        self.assertEqual(o["balance_cents"], 0)
        # Design Subscription with a discount: discount applies to the
        # regular $499 first, then the first month is half of that.
        s, o = call(b, "/api/orders",
                    {"package_id": "design-subscription",
                     "brief": "Ongoing design", "discount_code": "ARTIST30"},
                    atok)
        self.assertEqual(s, 200, o)
        self.assertEqual(o["full_price_cents"], 49900)
        self.assertEqual(o["price_cents"], 17465)  # half of $349.30
        self.assertEqual(o["deposit_cents"], 17465)
        self.assertEqual(o["balance_cents"], 0)
        # The catalog carries the first-month price for the frontend.
        s, cat = call(b, "/api/public")
        pkgs = {p["id"]: p for p in cat["packages"]}
        self.assertEqual(pkgs["social"]["first_month_cents"], 14950)
        self.assertEqual(pkgs["design-subscription"]["first_month_cents"],
                         24950)

    def test_chat_facts_carry_first_month_not_trial(self):
        # The facts contract for AVA chat: a "first_month" fact with
        # the half-off prices, no "trial" fact at all, and no trial
        # wording anywhere in the facts.
        facts = server_module._ava_chat_facts()
        self.assertIn("first_month", facts)
        self.assertNotIn("trial", facts)
        self.assertIn("Social Design", facts["first_month"])
        self.assertIn("$149.50", facts["first_month"])
        self.assertIn("$299", facts["first_month"])
        self.assertIn("$249.50", facts["first_month"])
        self.assertIn("$499", facts["first_month"])
        self.assertIn("35%", facts["first_month"])
        self.assertNotIn("trial", json.dumps(facts).lower())
        # End to end through the public chat endpoint: a question
        # about a free trial is answered with the first-month offer.
        s, r = call(self.base, "/api/ava/chat",
                    {"message": "is there a free trial?"})
        self.assertEqual(s, 200, r)
        self.assertIn("$149.50", r["reply"])

    def test_no_trial_word_in_jga_owned_files(self):
        # John's rule (2026-11-16): no free trial anywhere. The word
        # must not appear in any JGA-owned app/frontend file.
        # ava_chat.py is excluded: the parent owns it (it answers
        # trial questions from the first_month fact) — its mentions
        # are the parent's to clear. tests/ are excluded: test names
        # asserting the trial is gone may name it.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        skip_dirs = {"__pycache__", ".pytest_cache", "spine", "tests",
                     ".git"}
        skip_files = {"ava_chat.py"}
        hits = []
        for root, dirs, files in os.walk(here):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for name in files:
                if name in skip_files or name.endswith(".pyc"):
                    continue
                path = os.path.join(root, name)
                try:
                    with open(path, encoding="utf-8",
                              errors="ignore") as f:
                        text = f.read()
                except OSError:
                    continue
                if "trial" in text.lower() or "7-day" in text:
                    hits.append(os.path.relpath(path, here))
        self.assertEqual(hits, [])

    def test_owner_pay_kind_labels_branch_on_billing(self):
        # Monthly orders have no 35% deposit and no balance: the
        # owner records the first month (or full payment). Project
        # orders keep Deposit 35% / Balance 65%.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "frontend", "owner.js"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertIn('o.billing === "monthly"', text)
        self.assertIn('<option value="deposit">First month</option>'
                      '<option value="full">Full payment</option>', text)
        self.assertIn('<option value="deposit">Deposit 35%</option>'
                      '<option value="balance">Balance 65%</option>',
                      text)

    def test_pay_buttons_notice_shown_once_per_package(self):
        # QA sweep: a project package with all three links
        # "not_configured" showed the "Payment link not set up yet"
        # notice three times (once per link slot). payButtons must
        # emit that notice at most once per package, however many
        # slots are unconfigured, and still show any configured
        # link as a button.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "frontend", "app.js"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(text.count("Payment link not set up yet"), 1)
        self.assertIn("unconfigured", text)

    def test_see_packages_button_tolerates_missing_packages(self):
        # QA sweep: "See packages" threw on a first-ever offline
        # visit — #packages is only rendered after the catalog
        # loads, so getElementById('packages') is null and the
        # unguarded scrollIntoView() threw. The click must guard.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "frontend", "index.html"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertIn("getElementById('packages')", text)
        self.assertIn("if(p)p.scrollIntoView()", text)
        self.assertNotIn("getElementById('packages').scrollIntoView()",
                         text)

    def test_server_docstring_bearer_token_not_redacted(self):
        # QA sweep: the server.py docstring read "needs a Bearer
        # <redacted>" — a redaction pass mangled "Bearer token."
        # The docstring must name the token plainly again, and no
        # "<redacted>" may remain in the file.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "server.py"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertIn("needs a Bearer token.", text)
        self.assertNotIn("<redacted>", text)


if __name__ == "__main__":
    unittest.main()
