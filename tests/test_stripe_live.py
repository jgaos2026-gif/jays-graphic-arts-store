"""Stripe live-mode + public/owner split tests — stdlib only, no network.

Fake keys only (sk_test_/sk_live_ + clearly-fake suffixes, test env
only). No real Stripe calls, no real charges, no real key values.
Covers: health mode detection, link selection per mode (including
the rule that a test link is NEVER served in live mode), the
record_payment accept/reject matrix, discount codes, the BCT
Prove-it panel, and the hidden owner route.
"""
import json
import os
import sys
import threading
import unittest
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import jga  # noqa: E402
from jga import JGAError, JGAStore  # noqa: E402
from server import ThreadingHTTPServer, Handler, OWNER_PATH  # noqa: E402

FAKE_TEST_KEY = "sk_test_fake_for_tests_only"
FAKE_LIVE_KEY = "sk_live_fake_for_tests_only"
FAKE_TEST_PUB = "pk_test_fake_for_tests_only"
FAKE_LIVE_PUB = "pk_live_fake_for_tests_only"
FAKE_RK_TEST_KEY = "rk_test_fake_for_tests_only"
FAKE_RK_LIVE_KEY = "rk_live_fake_for_tests_only"

LIVE_LINKS = {
    "quick": {"full": "https://buy.stripe.com/live_quick_full",
              "deposit": "https://buy.stripe.com/live_quick_dep",
              "balance": "https://buy.stripe.com/live_quick_bal"},
    "logo": {"full": "https://buy.stripe.com/live_logo_full",
             "deposit": "https://buy.stripe.com/live_logo_dep",
             "balance": "https://buy.stripe.com/live_logo_bal"},
}

TEST_LINKS = {
    "quick": ("https://buy.stripe.com/test_aFa3cxgJN2285H586SdAk04",
              "https://buy.stripe.com/test_fZu9AV2SX7msb1pcn8dAk0n",
              "https://buy.stripe.com/test_6oUbJ3515gX26L9af0dAk0d"),
    "logo": ("https://buy.stripe.com/test_8x28wReBF8qwb1p9aWdAk05",
             "https://buy.stripe.com/test_4gMfZjgJN0Y40mL0EqdAk0o",
             "https://buy.stripe.com/test_00w3cx659ayEedBgDodAk0e"),
}


class EnvCase(unittest.TestCase):
    """Save/restore the Stripe env vars around every test."""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in
                       ("STRIPE_SECRET_KEY", "STRIPE_PUBLISHABLE_KEY",
                        "STRIPE_LIVE_LINKS")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def set_env(self, secret=None, publishable=None, live_links=None):
        for k in ("STRIPE_SECRET_KEY", "STRIPE_PUBLISHABLE_KEY",
                  "STRIPE_LIVE_LINKS"):
            os.environ.pop(k, None)
        if secret is not None:
            os.environ["STRIPE_SECRET_KEY"] = secret
        if publishable is not None:
            os.environ["STRIPE_PUBLISHABLE_KEY"] = publishable
        if live_links is not None:
            os.environ["STRIPE_LIVE_LINKS"] = live_links


def _store_with_order(price_pkg="quick"):
    store = JGAStore()
    store.create_owner("owner-password")
    owner = store.login_owner("owner-password")
    store.create_client("Test Client", "client@example.com",
                        "client-password")
    client, _cid = store.login_client("client@example.com",
                                      "client-password")
    order = store.create_order(client, package_id=price_pkg)
    return store, owner, client, order


class ModeDetectionTests(EnvCase):
    def test_live_key_is_live(self):
        self.set_env(secret=FAKE_LIVE_KEY)
        self.assertEqual(jga.stripe_mode(), "live")

    def test_test_key_is_test(self):
        self.set_env(secret=FAKE_TEST_KEY)
        self.assertEqual(jga.stripe_mode(), "test")

    def test_unset_is_not_configured(self):
        self.set_env()
        self.assertEqual(jga.stripe_mode(), "not_configured")

    def test_garbage_key_is_not_configured(self):
        self.set_env(secret="not-a-stripe-key")
        self.assertEqual(jga.stripe_mode(), "not_configured")

    def test_status_never_contains_key_material(self):
        self.set_env(secret=FAKE_LIVE_KEY, publishable=FAKE_LIVE_PUB)
        status = jga.stripe_status()
        blob = json.dumps(status)
        self.assertNotIn("sk_live_", blob)
        self.assertNotIn("pk_live_", blob)
        self.assertNotIn("fake_for_tests", blob)
        self.assertEqual(status["mode"], "live")
        self.assertTrue(status["configured"])
        self.assertTrue(status["publishable_configured"])
        self.assertTrue(status["publishable_key_mode_matches"])

    def test_publishable_mode_mismatch_is_flagged(self):
        self.set_env(secret=FAKE_LIVE_KEY, publishable=FAKE_TEST_PUB)
        status = jga.stripe_status()
        self.assertFalse(status["publishable_key_mode_matches"])

    def test_status_unset_publishable_is_none_match(self):
        self.set_env(secret=FAKE_TEST_KEY)
        status = jga.stripe_status()
        self.assertFalse(status["publishable_configured"])
        self.assertIsNone(status["publishable_key_mode_matches"])


class LiveLinksParsingTests(EnvCase):
    def test_malformed_json_is_not_configured_not_a_crash(self):
        self.set_env(secret=FAKE_LIVE_KEY, live_links="{not json")
        self.assertEqual(jga._live_links_from_env(), {})

    def test_non_object_json_is_not_configured(self):
        self.set_env(secret=FAKE_LIVE_KEY, live_links='["a", "b"]')
        self.assertEqual(jga._live_links_from_env(), {})

    def test_test_mode_link_in_live_links_is_rejected(self):
        self.set_env(secret=FAKE_LIVE_KEY, live_links=json.dumps({
            "quick": {"full": "https://buy.stripe.com/test_abc",
                      "deposit": "https://buy.stripe.com/live_quick_dep",
                      "balance": "https://buy.stripe.com/live_quick_bal"}}))
        links = jga._live_links_from_env()
        self.assertNotIn("full", links["quick"])
        self.assertEqual(links["quick"]["deposit"],
                         "https://buy.stripe.com/live_quick_dep")

    def test_non_https_link_is_rejected(self):
        self.set_env(secret=FAKE_LIVE_KEY, live_links=json.dumps({
            "quick": {"full": "http://buy.stripe.com/live_quick_full"}}))
        self.assertEqual(jga._live_links_from_env(), {})


class LinkSelectionTests(EnvCase):
    def _links(self):
        return {p["id"]: p for p in JGAStore().stripe_links()["packages"]}

    def test_test_mode_serves_hardcoded_test_links(self):
        self.set_env(secret=FAKE_TEST_KEY)
        store = JGAStore()
        self.assertEqual(store.stripe_links()["mode"], "test")
        pkgs = self._links()
        for pid, (full, dep, bal) in TEST_LINKS.items():
            self.assertEqual(pkgs[pid]["full_link"], full, pid)
            self.assertEqual(pkgs[pid]["deposit_link"], dep, pid)
            self.assertEqual(pkgs[pid]["balance_link"], bal, pid)

    def test_live_mode_serves_env_links(self):
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps(LIVE_LINKS))
        pkgs = self._links()
        self.assertEqual(pkgs["quick"]["full_link"],
                         "https://buy.stripe.com/live_quick_full")
        self.assertEqual(pkgs["logo"]["balance_link"],
                         "https://buy.stripe.com/live_logo_bal")

    def test_live_mode_never_serves_a_test_link(self):
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps(LIVE_LINKS))
        store = JGAStore()
        blob = json.dumps(store.stripe_links()) + json.dumps(
            store.public_catalog())
        self.assertNotIn("/test_", blob)
        self.assertNotIn("buy.stripe.com/test_", blob)

    def test_live_mode_missing_package_is_not_configured(self):
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps(LIVE_LINKS))
        pkgs = self._links()
        # brand / launch have no live links in LIVE_LINKS
        for pid in ("brand", "launch"):
            self.assertEqual(pkgs[pid]["full_link"], "not_configured", pid)
            self.assertEqual(pkgs[pid]["deposit_link"], "not_configured", pid)
            self.assertEqual(pkgs[pid]["balance_link"], "not_configured", pid)

    def test_live_mode_partial_package_only_missing_slots(self):
        self.set_env(secret=FAKE_LIVE_KEY, live_links=json.dumps({
            "quick": {"full": "https://buy.stripe.com/live_quick_full"}}))
        pkgs = self._links()
        self.assertEqual(pkgs["quick"]["full_link"],
                         "https://buy.stripe.com/live_quick_full")
        self.assertEqual(pkgs["quick"]["deposit_link"], "not_configured")
        self.assertEqual(pkgs["quick"]["balance_link"], "not_configured")

    def test_not_configured_serves_no_links(self):
        self.set_env()
        store = JGAStore()
        self.assertEqual(store.stripe_links()["mode"], "not_configured")
        pkgs = self._links()
        for pid in ("quick", "logo", "brand", "launch"):
            self.assertEqual(pkgs[pid]["full_link"], "not_configured", pid)
        # packages with no Stripe price at all stay None, not a marker
        self.assertIsNone(pkgs["social"]["full_link"])
        self.assertIsNone(pkgs["design-subscription"]["full_link"])

    def test_public_catalog_mode_follows_env(self):
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps(LIVE_LINKS))
        cat = JGAStore().public_catalog()
        self.assertEqual(cat["stripe"]["mode"], "live")
        self.assertNotIn("TEST", cat["stripe"]["notice"])
        self.set_env(secret=FAKE_TEST_KEY)
        cat = JGAStore().public_catalog()
        self.assertEqual(cat["stripe"]["mode"], "test")
        self.assertIn("TEST MODE", cat["stripe"]["notice"])


class VerifyStripePaymentRestrictedKeyTests(EnvCase):
    def test_restricted_live_key_verifies_live_payment_intent(self):
        # The Dashboard creates restricted keys (rk_live_) by default;
        # verify_stripe_payment must accept one for live intents.
        import server as server_module
        from unittest import mock
        self.set_env(secret=FAKE_RK_LIVE_KEY)
        payload = {"id": "pi_rklive1", "status": "succeeded",
                   "currency": "usd", "livemode": True,
                   "metadata": {"order_id": "ord_1"},
                   "amount_received": 17500}
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        with mock.patch.object(server_module.urllib.request, "urlopen",
                               return_value=resp):
            out = server_module.verify_stripe_payment("pi_rklive1", 17500,
                                                      "ord_1")
        self.assertEqual(out["id"], "pi_rklive1")

    def test_restricted_test_key_refuses_live_payment_intent(self):
        import server as server_module
        from unittest import mock
        self.set_env(secret=FAKE_RK_TEST_KEY)
        payload = {"id": "pi_rklive1", "status": "succeeded",
                   "currency": "usd", "livemode": True,
                   "metadata": {"order_id": "ord_1"},
                   "amount_received": 17500}
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        with mock.patch.object(server_module.urllib.request, "urlopen",
                               return_value=resp):
            with self.assertRaises(JGAError):
                server_module.verify_stripe_payment("pi_rklive1", 17500,
                                                    "ord_1")


class RecordPaymentMatrixTests(EnvCase):
    def _order(self, mode_secret):
        self.set_env(secret=mode_secret)
        return _store_with_order()

    def _verified(self, order_id, pid, amount, livemode):
        """A fake server-verified PaymentIntent dict, shaped like what
        server.verify_stripe_payment returns for a succeeded payment."""
        return {"id": pid, "status": "succeeded", "currency": "usd",
                "livemode": livemode, "metadata": {"order_id": order_id},
                "amount_received": amount}

    def test_test_payment_accepted_with_test_key(self):
        store, owner, _c, order = self._order(FAKE_TEST_KEY)
        verified = self._verified(order["order_id"], "pi_testdeposit",
                                  order["deposit_cents"], False)
        out = store.record_payment(owner, order["order_id"],
                                   "pi_testdeposit", order["deposit_cents"],
                                   "deposit", verified_payment=verified)
        self.assertTrue(out["deposit_paid"])
        self.assertEqual(out["payments"][0]["stripe_mode"], "test")

    def test_live_payment_rejected_with_test_key(self):
        store, owner, _c, order = self._order(FAKE_TEST_KEY)
        verified = self._verified(order["order_id"], "pi_livedeposit",
                                  order["deposit_cents"], True)
        with self.assertRaises(JGAError):
            store.record_payment(owner, order["order_id"],
                                 "pi_livedeposit", order["deposit_cents"],
                                 "deposit", verified_payment=verified)
        self.assertFalse(store.orders[order["order_id"]]["deposit_paid"])

    def test_live_payment_accepted_with_live_key(self):
        store, owner, _c, order = self._order(FAKE_LIVE_KEY)
        verified = self._verified(order["order_id"], "pi_livedeposit",
                                  order["deposit_cents"], True)
        out = store.record_payment(owner, order["order_id"],
                                   "pi_livedeposit", order["deposit_cents"],
                                   "deposit", verified_payment=verified)
        self.assertTrue(out["deposit_paid"])
        self.assertEqual(out["payments"][0]["stripe_mode"], "live")

    def test_test_payment_rejected_with_live_key(self):
        store, owner, _c, order = self._order(FAKE_LIVE_KEY)
        verified = self._verified(order["order_id"], "pi_testdeposit",
                                  order["deposit_cents"], False)
        with self.assertRaises(JGAError):
            store.record_payment(owner, order["order_id"],
                                 "pi_testdeposit", order["deposit_cents"],
                                 "deposit", verified_payment=verified)
        self.assertFalse(store.orders[order["order_id"]]["deposit_paid"])

    def test_unverified_payment_is_refused(self):
        store, owner, _c, order = self._order(FAKE_LIVE_KEY)
        with self.assertRaises(JGAError):
            store.record_payment(owner, order["order_id"],
                                 "pi_livefull", order["price_cents"],
                                 "full")
        self.assertEqual(store.orders[order["order_id"]]["payments"], [])

    def test_verified_live_payment_follows_configured_mode(self):
        store, owner, _c, order = self._order(FAKE_LIVE_KEY)
        verified = self._verified(order["order_id"], "pi_livefull",
                                  order["price_cents"], True)
        out = store.record_payment(owner, order["order_id"],
                                   "pi_livefull", order["price_cents"],
                                   "full", verified_payment=verified)
        self.assertTrue(out["paid_in_full"])
        self.assertEqual(out["payments"][0]["stripe_mode"], "live")

    def test_live_payment_accepted_with_restricted_live_key(self):
        # Key "G" is a restricted key (rk_live_); record_payment must
        # treat it as live, same as a standard sk_live_ key.
        store, owner, _c, order = self._order(FAKE_RK_LIVE_KEY)
        verified = self._verified(order["order_id"], "pi_livedeposit",
                                  order["deposit_cents"], True)
        out = store.record_payment(owner, order["order_id"],
                                   "pi_livedeposit", order["deposit_cents"],
                                   "deposit", verified_payment=verified)
        self.assertTrue(out["deposit_paid"])
        self.assertEqual(out["payments"][0]["stripe_mode"], "live")

    def test_no_key_configured_records_nothing(self):
        self.set_env()
        store, owner, _c, order = _store_with_order()
        verified_test = self._verified(order["order_id"], "pi_anything",
                                       order["deposit_cents"], False)
        verified_live = self._verified(order["order_id"], "pi_anything",
                                       order["deposit_cents"], True)
        for verified in (None, verified_test, verified_live):
            with self.assertRaises(JGAError):
                store.record_payment(owner, order["order_id"],
                                     "pi_anything", order["deposit_cents"],
                                     "deposit", verified_payment=verified)
        self.assertEqual(store.orders[order["order_id"]]["payments"], [])

    def test_full_live_flow_to_delivery(self):
        store, owner, client, order = self._order(FAKE_LIVE_KEY)
        oid = order["order_id"]
        verified = self._verified(oid, "pi_livefull",
                                  order["price_cents"], True)
        store.record_payment(owner, oid, "pi_livefull",
                             order["price_cents"], "full",
                             verified_payment=verified)
        store.set_order_state(owner, oid, "IN_DESIGN")
        store.set_order_state(owner, oid, "PROOF_SENT")
        store.approve_proof(client, oid)
        out = store.set_order_state(owner, oid, "DELIVERED")
        self.assertTrue(out["clean_files_released"])


class DiscountTests(EnvCase):
    def test_artist40_discounts_logo(self):
        self.set_env(secret=FAKE_TEST_KEY)
        store = JGAStore()
        store.create_owner("owner-password")
        owner = store.login_owner("owner-password")
        store.create_client("T", "t@example.com", "client-password")
        client, _ = store.login_client("t@example.com", "client-password")
        order = store.create_order(client, package_id="logo",
                                   discount_code="ARTIST40")
        self.assertEqual(order["full_price_cents"], 35000)
        self.assertEqual(order["price_cents"], 21000)  # 40% off $350
        self.assertEqual(order["deposit_cents"], 7350)  # 35% of $210
        self.assertEqual(order["discount_code"], "ARTIST40")
        self.assertEqual(order["discount_pct"], 40)

    def test_unknown_discount_code_rejected(self):
        self.set_env(secret=FAKE_TEST_KEY)
        store = JGAStore()
        store.create_owner("owner-password")
        store.create_client("T", "t@example.com", "client-password")
        client, _ = store.login_client("t@example.com", "client-password")
        with self.assertRaises(JGAError):
            store.create_order(client, package_id="logo",
                               discount_code="NOPE99")

    def test_no_code_means_full_price(self):
        store = JGAStore()
        store.create_owner("owner-password")
        store.create_client("T", "t@example.com", "client-password")
        client, _ = store.login_client("t@example.com", "client-password")
        order = store.create_order(client, package_id="logo")
        self.assertEqual(order["price_cents"], 35000)
        self.assertEqual(order["discount_pct"], 0)
        self.assertIsNone(order["discount_code"])

    def test_eleven_vt_rates_are_the_locked_rates(self):
        self.assertEqual(jga.ELEVEN_VT_RATES,
                         {"V1": 15, "V2": 7.5, "V3": 3.5, "V4": 5, "V5": 2,
                          "V6": 15, "V7": 12, "V8": 20, "V9": 10,
                          "V10": 8, "V11": 2})


class MonthlyFirstMonthTests(EnvCase):
    """Monthly packages: first month half off (John, 2026-11-16) —
    replaces the 35% first-month deposit. The first-month charge IS
    the deposit, paid in full to start; the balance is 0. Project
    packages keep the 35% deposit (see DiscountTests)."""

    def _store(self):
        self.set_env(secret=FAKE_TEST_KEY)
        store = JGAStore()
        store.create_owner("owner-password")
        owner = store.login_owner("owner-password")
        store.create_client("T", "t@example.com", "client-password")
        client, _ = store.login_client("t@example.com", "client-password")
        return store, owner, client

    def test_social_first_month_is_half_off(self):
        store, _o, client = self._store()
        order = store.create_order(client, package_id="social")
        self.assertEqual(order["billing"], "monthly")
        self.assertEqual(order["full_price_cents"], 29900)
        self.assertEqual(order["price_cents"], 14950)
        self.assertEqual(order["deposit_cents"], 14950)
        self.assertEqual(order["balance_cents"], 0)

    def test_design_subscription_first_month_is_half_off(self):
        store, _o, client = self._store()
        order = store.create_order(client,
                                   package_id="design-subscription")
        self.assertEqual(order["billing"], "monthly")
        self.assertEqual(order["full_price_cents"], 49900)
        self.assertEqual(order["price_cents"], 24950)
        self.assertEqual(order["deposit_cents"], 24950)
        self.assertEqual(order["balance_cents"], 0)

    def test_monthly_discount_applies_to_regular_price_first(self):
        store, _o, client = self._store()
        # ARTIST40: regular $299 -> $179.40, first month half of that.
        order = store.create_order(client, package_id="social",
                                   discount_code="ARTIST40")
        self.assertEqual(order["full_price_cents"], 29900)
        self.assertEqual(order["price_cents"], 8970)
        self.assertEqual(order["deposit_cents"], 8970)
        self.assertEqual(order["balance_cents"], 0)
        # ARTIST50: regular $499 -> $249.50, first month $124.75.
        order = store.create_order(client,
                                   package_id="design-subscription",
                                   discount_code="ARTIST50")
        self.assertEqual(order["full_price_cents"], 49900)
        self.assertEqual(order["price_cents"], 12475)
        self.assertEqual(order["deposit_cents"], 12475)
        self.assertEqual(order["balance_cents"], 0)

    def test_monthly_expected_amounts_and_deposit_settles_in_full(self):
        store, owner, client = self._store()
        order = store.create_order(client, package_id="social")
        oid = order["order_id"]
        self.assertEqual(store.expected_payment_amount(owner, oid, "deposit"),
                         14950)
        self.assertEqual(store.expected_payment_amount(owner, oid, "balance"),
                         0)
        self.assertEqual(store.expected_payment_amount(owner, oid, "full"),
                         14950)
        verified = {"id": "pi_testfirstmonth", "status": "succeeded",
                    "currency": "usd", "livemode": False,
                    "metadata": {"order_id": oid},
                    "amount_received": 14950}
        out = store.record_payment(owner, oid, "pi_testfirstmonth", 14950,
                                   "deposit", verified_payment=verified)
        self.assertTrue(out["deposit_paid"])
        # Balance is 0, so the first-month payment settles the order.
        self.assertTrue(out["paid_in_full"])
        # Project control: Logo keeps 35% / 65% / full.
        porder = store.create_order(client, package_id="logo")
        poid = porder["order_id"]
        self.assertEqual(store.expected_payment_amount(owner, poid, "deposit"),
                         12250)
        self.assertEqual(store.expected_payment_amount(owner, poid, "balance"),
                         22750)
        self.assertEqual(store.expected_payment_amount(owner, poid, "full"),
                         35000)

    def test_catalog_carries_first_month_cents(self):
        self.set_env(secret=FAKE_TEST_KEY)
        pkgs = {p["id"]: p for p in JGAStore().public_catalog()["packages"]}
        self.assertEqual(pkgs["social"]["first_month_cents"], 14950)
        self.assertEqual(pkgs["design-subscription"]["first_month_cents"],
                         24950)
        self.assertEqual(pkgs["social"]["price_cents"], 29900)
        self.assertEqual(pkgs["design-subscription"]["price_cents"], 49900)

    def test_monthly_deposit_link_is_not_configured_in_live_mode(self):
        # No live link configured for social: the first-month
        # (deposit) link resolves to "not_configured" — never a test
        # link. The full/balance slots stay None (no Stripe price).
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps(LIVE_LINKS))
        pkgs = {p["id"]: p for p in JGAStore().stripe_links()["packages"]}
        self.assertEqual(pkgs["social"]["deposit_link"], "not_configured")
        self.assertIsNone(pkgs["social"]["full_link"])
        self.assertIsNone(pkgs["social"]["balance_link"])
        blob = json.dumps(JGAStore().public_catalog())
        self.assertNotIn("/test_", blob)
        # With a live link configured for the monthly deposit, it is
        # served as the first-month charge.
        self.set_env(secret=FAKE_LIVE_KEY,
                     live_links=json.dumps({
                         "social": {"deposit":
                                    "https://buy.stripe.com/live_social_dep"}}))
        pkgs = {p["id"]: p for p in JGAStore().stripe_links()["packages"]}
        self.assertEqual(pkgs["social"]["deposit_link"],
                         "https://buy.stripe.com/live_social_dep")


class BctStatusTests(EnvCase):
    def test_fresh_order_has_no_chain_yet(self):
        store, owner, _c, order = _store_with_order()
        status = store.bct_status(owner)
        entry = [o for o in status["orders"]
                 if o["order_id"] == order["order_id"]][0]
        self.assertFalse(entry["has_chain"])
        self.assertIsNone(entry["chain_head"])
        self.assertEqual(status["rejections"], [])

    def test_transitioned_order_verifies(self):
        store, owner, _c, order = _store_with_order()
        oid = order["order_id"]
        store.set_order_state(owner, oid, "IN_DESIGN")
        entry = [o for o in store.bct_status(owner)["orders"]
                 if o["order_id"] == oid][0]
        self.assertTrue(entry["has_chain"])
        self.assertTrue(entry["verified"])

    def test_tampered_head_fails_verification(self):
        store, owner, _c, order = _store_with_order()
        oid = order["order_id"]
        store.set_order_state(owner, oid, "IN_DESIGN")
        store._bct_chain_head[oid] = "sha256:" + "0" * 64
        entry = [o for o in store.bct_status(owner)["orders"]
                 if o["order_id"] == oid][0]
        self.assertFalse(entry["verified"])

    def test_bct_status_is_owner_only(self):
        store, owner, client, _o = _store_with_order()
        with self.assertRaises(JGAError):
            store.bct_status(client)


def _call(base, path, body=None, token=None):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + token} if token else {})},
        method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class ServerModeTests(EnvCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_health_mode_follows_env_per_request(self):
        self.set_env(secret=FAKE_TEST_KEY)
        s, body = _call(self.base, "/api/health")
        h = json.loads(body)
        self.assertEqual(s, 200)
        self.assertEqual(h["stripe_mode"], "test")
        self.assertTrue(h["stripe_configured"])
        self.set_env(secret=FAKE_LIVE_KEY)
        s, body = _call(self.base, "/api/health")
        self.assertEqual(json.loads(body)["stripe_mode"], "live")
        self.set_env()
        s, body = _call(self.base, "/api/health")
        h = json.loads(body)
        self.assertEqual(h["stripe_mode"], "not_configured")
        self.assertFalse(h["stripe_configured"])

    def test_health_restricted_keys_count_as_configured(self):
        # The Dashboard creates restricted keys (rk_live_/rk_test_) by
        # default; they are real API keys for the same account and mode.
        self.set_env(secret=FAKE_RK_TEST_KEY)
        s, body = _call(self.base, "/api/health")
        h = json.loads(body)
        self.assertEqual(s, 200)
        self.assertEqual(h["stripe_mode"], "test")
        self.assertTrue(h["stripe_configured"])
        self.set_env(secret=FAKE_RK_LIVE_KEY)
        s, body = _call(self.base, "/api/health")
        self.assertEqual(json.loads(body)["stripe_mode"], "live")

    def test_health_never_leaks_key_material(self):
        self.set_env(secret=FAKE_LIVE_KEY, publishable=FAKE_LIVE_PUB)
        s, body = _call(self.base, "/api/health")
        self.assertNotIn("sk_live_", body)
        self.assertNotIn("pk_live_", body)
        self.assertNotIn("fake_for_tests", body)

    def test_public_page_has_no_owner_link_or_route(self):
        s, body = _call(self.base, "/")
        self.assertEqual(s, 200)
        self.assertNotIn(OWNER_PATH, body)
        self.assertNotIn("jga-owner-", body)
        self.assertNotIn(">Owner<", body)
        self.assertNotIn("data-view=\"owner\"", body)

    def test_hidden_owner_route_serves_owner_console(self):
        s, body = _call(self.base, OWNER_PATH)
        self.assertEqual(s, 200)
        self.assertIn("Owner", body)

    def test_owner_html_not_reachable_by_filename(self):
        s, _body = _call(self.base, "/frontend/owner.html")
        self.assertEqual(s, 404)

    def test_owner_js_has_no_owner_route_or_secret(self):
        s, body = _call(self.base, "/frontend/owner.js")
        self.assertEqual(s, 200)
        self.assertNotIn(OWNER_PATH, body)
        self.assertNotIn("sk_live_", body)
        self.assertNotIn("sk_test_", body)

    def test_owner_bct_and_eleven_vt_require_owner(self):
        s, body = _call(self.base, "/api/owner/bct")
        self.assertEqual(s, 400)  # no token -> JGAError -> 400
        s, body = _call(self.base, "/api/owner/eleven-vt")
        self.assertEqual(s, 400)

    def test_owner_eleven_vt_rates(self):
        self.set_env(secret=FAKE_TEST_KEY)
        os.environ["JGA_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        # Owner may already be set up by another test module sharing
        # this process's server app — log in, setting up only if needed.
        s, body = _call(self.base, "/api/login-owner",
                        {"password": "owner-pass-123"})
        if s != 200:
            s, _ = _call(self.base, "/api/setup-owner",
                         {"password": "owner-pass-123",
                          "setup_token": "test-only-bootstrap-token"})
            self.assertEqual(s, 200)
            s, body = _call(self.base, "/api/login-owner",
                            {"password": "owner-pass-123"})
        self.assertEqual(s, 200)
        token = json.loads(body)["token"]
        s, body = _call(self.base, "/api/owner/eleven-vt", None, token)
        self.assertEqual(s, 200)
        data = json.loads(body)
        self.assertEqual(data["rates"]["V1"], 15)
        self.assertEqual(data["rates"]["V8"], 20)
        self.assertEqual(data["tier_discounts"]["pro"]["pct"], 40)
        self.assertEqual(data["tier_discounts"]["full-label"]["code"],
                         "ARTIST50")


if __name__ == "__main__":
    unittest.main()
