"""Jay's Graphic Arts — store engine (stdlib only, in-memory v1).

Black-and-gold storefront for Jay's Graphic Arts LLC, Peoria, IL.
Real rules, unchanged from the business:

- Packages: Quick Creative Help from $75, Logo Launch from $350,
  Business Brand from $750, Brand & Social Launch from $1,250,
  Social Design from $299/month, Design Subscription $499/month.
- Terms: project packages 35% to start, balance before final clean
  files; monthly packages first month half off, then the regular
  monthly price, no balance. Proof approval before anything is
  final, clean files only after final payment + proof approval.
- Vistaprint print pricing: final = (Vistaprint cost x 1.20 +
  delivery at cost) x 1.05, full breakdown shown. Delivery is never
  marked up.
- Stripe mode follows the environment: STRIPE_SECRET_KEY starting
  with sk_live_ or rk_live_ means LIVE (real money — live payment
  links only, never a test link), sk_test_ or rk_test_ means TEST
  (the sandbox account's links below), unset means NOT CONFIGURED
  (Stripe shown unavailable, no payment links served, no payments
  recorded). The Dashboard creates restricted keys (rk_) by default.
  Live payment links come from the STRIPE_LIVE_LINKS env var (JSON:
  {"quick": {"full": "...", "deposit": "...", "balance": "..."}, ...});
  a live package with no live link configured reports that link as
  "not_configured" — never a test link. Social Design and Design
  Subscription have NO Stripe price yet: they are ordered in-app and
  billed by the owner from the Stripe Dashboard (invoice / payment
  link).
- Money is receipt-only: the app records cleared Stripe payments
  only after retrieving and verifying the PaymentIntent directly
  with Stripe (server-side): succeeded, USD, the exact expected
  amount, bound to the order by metadata[order_id], and in the mode
  matching the configured key (live key = live payments only, test
  key = test only). A PaymentIntent already recorded on any order
  is refused (cross-order replay). The app moves no bank funds.
  record_payment() is fail-closed on mode: with no key configured
  no payment is recorded at all.
- Artist tier discounts (Talent Agent Plus tiers, applied to JGA
  orders by discount code): Starter 30% (ARTIST30), Pro 40%
  (ARTIST40), Full Label 50% (ARTIST50). The 11VT reference rates
  (V1 15%, V2 7.5%, V3 3.5%, V4 5%, V5 2%, V6 15%, V7 12%, V8 20%,
  V9 10%, V10 8%, V11 2%) are recorded in ELEVEN_VT_RATES for the
  owner's reference; this store's own durable ledger uses the
  Brick 1 10-bucket allocation (supabase_store.py), not 11VT.
- Privacy: a signed-in client sees ONLY their own orders. The owner
  sees all orders. Signed-out visitors see only the public catalog.
"""
import bct_verify
import hashlib
import json
import os
import re
import secrets
import time

VERSION = "1.2.0-render"

BUSINESS = {
    "name": "Jay's Graphic Arts LLC",
    "display_name": "Jay's Graphic Arts",
    "city": "Peoria, Illinois",
    "phone": "(779) 381-3167",
    "email": "jgaos2026@gmail.com",
    "terms": "Project packages: 35% to start, balance before final "
             "clean files. Monthly packages: first month half off, "
             "then the regular monthly price. Proof approval before "
             "anything is final.",
}

# -- Stripe mode + live links (env-driven, read at call time) ---------
# Mode is derived ONLY from the STRIPE_SECRET_KEY prefix, never from
# a stored flag: "live" (sk_live_), "test" (sk_test_),
# "not_configured" (unset or anything else). No key value is ever
# returned, logged, or included in any response — mode string only.
# Fake keys (sk_test_/sk_live_ + anything) are for tests only.
LIVE_LINK_BASE = "https://buy.stripe.com/"
NOT_CONFIGURED = "not_configured"


def stripe_mode():
    """Current Stripe mode from STRIPE_SECRET_KEY (call-time read, so
    tests and a key change without restart both see the live value).
    Accepts restricted keys too: the Dashboard creates rk_live_ /
    rk_test_ by default, and they are real API keys for the same
    account and mode."""
    key = os.environ.get("STRIPE_SECRET_KEY") or ""
    if key.startswith(("sk_live_", "rk_live_")):
        return "live"
    if key.startswith(("sk_test_", "rk_test_")):
        return "test"
    return NOT_CONFIGURED


def stripe_status():
    """Health-safe Stripe status: mode + configured flags only.
    Never contains any key value. `publishable_key_mode_matches` is
    False when a publishable key is set for the other mode (e.g. a
    pk_test_ key while the secret key is live) — a misconfiguration
    John should fix in Render; it does not block the app."""
    mode = stripe_mode()
    pub = os.environ.get("STRIPE_PUBLISHABLE_KEY") or ""
    pub_mode = None
    if pub.startswith("pk_live_"):
        pub_mode = "live"
    elif pub.startswith("pk_test_"):
        pub_mode = "test"
    return {
        "mode": mode,
        "configured": mode != NOT_CONFIGURED,
        "publishable_configured": bool(pub),
        "publishable_key_mode_matches": (None if pub_mode is None
                                         else pub_mode == mode),
    }


def _live_links_from_env():
    """Parse STRIPE_LIVE_LINKS (JSON: package id -> {full, deposit,
    balance} of live buy.stripe.com links). Malformed JSON, a
    non-object, a non-https link, or a link containing '/test_'
    is treated as not configured for that slot — never served, never
    a crash. Returns {} when the var is unset."""
    raw = os.environ.get("STRIPE_LIVE_LINKS") or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for pkg_id, links in data.items():
        if not isinstance(links, dict):
            continue
        clean = {}
        for kind in ("full", "deposit", "balance"):
            url = links.get(kind)
            if (isinstance(url, str) and url.startswith(LIVE_LINK_BASE)
                    and "/test_" not in url):
                clean[kind] = url
        if clean:
            out[pkg_id] = clean
    return out


def resolved_package_links(pkg):
    """The payment links to serve for one package in the current
    mode. Test mode: the hardcoded test links, exactly as before.
    Live mode: the live links from STRIPE_LIVE_LINKS; any slot with
    no live link configured returns the literal marker
    "not_configured" — a test link is NEVER served in live mode.
    Monthly packages have no Stripe price yet, but their deposit
    slot is the first-month charge: in live mode it resolves to the
    live link when one is configured, else "not_configured" — never
    a test link (no test link exists for monthly packages).
    Not configured: every slot is "not_configured" (Stripe shown
    unavailable). Packages with no Stripe price at all keep None,
    except the monthly deposit slot in live mode (see above)."""
    mode = stripe_mode()
    result = {}
    for kind, field in (("full", "full_link"), ("deposit", "deposit_link"),
                        ("balance", "balance_link")):
        if pkg.get(field) is None and pkg.get("price_id") is None:
            if (pkg.get("billing") == "monthly" and kind == "deposit"
                    and mode == "live"):
                result[kind] = _live_links_from_env().get(
                    pkg["id"], {}).get(kind, NOT_CONFIGURED)
            else:
                result[kind] = None
            continue
        if mode == "test":
            result[kind] = pkg.get(field)
        elif mode == "live":
            result[kind] = _live_links_from_env().get(pkg["id"], {}).get(kind, NOT_CONFIGURED)
        else:
            result[kind] = NOT_CONFIGURED
    return result


def package_with_resolved_links(pkg):
    """A copy of a package dict with its payment links resolved for
    the current Stripe mode (what the public catalog and
    /api/stripe/links serve)."""
    view = {k: v for k, v in pkg.items()}
    view.update({k + "_link": v for k, v in resolved_package_links(pkg).items()})
    return view

# Artist tier discounts (Talent Agent Plus tiers -> JGA orders).
# Discount applies to the package price; the 35% deposit is then 35%
# of the discounted price. For a monthly package the discount
# applies to the regular monthly price first, and the first month is
# half of the discounted price. Codes are entered by the client at
# order time; the code used is recorded on the order.
TIER_DISCOUNTS = {
    "starter": {"pct": 30, "code": "ARTIST30"},
    "pro": {"pct": 40, "code": "ARTIST40"},
    "full-label": {"pct": 50, "code": "ARTIST50"},
}
DISCOUNT_CODES = {d["code"]: (tier, d["pct"])
                  for tier, d in TIER_DISCOUNTS.items()}

# 11VT reference rates (owner reference only — this store's ledger
# uses the Brick 1 10-bucket allocation, not 11VT; see
# supabase_store.py. Do not edit without John's say-so.)
ELEVEN_VT_RATES = {
    "V1": 15, "V2": 7.5, "V3": 3.5, "V4": 5, "V5": 2, "V6": 15,
    "V7": 12, "V8": 20, "V9": 10, "V10": 8, "V11": 2,
}

# Stripe test-mode catalog (acct_1UY8LtRyup299Dc0, livemode false).
# Full-payment and 35%-deposit payment links, copied verbatim from
# the account. Balance links are 65% of the package price.
PACKAGES = [
    {"id": "quick", "name": "Quick Creative Help", "price_cents": 7500,
     "billing": "one-time", "revisions": 2,
     "blurb": "One quick design job: a poster, menu refresh, social graphic, "
              "business card, or price list.",
     "price_id": "price_1UYMKhRyup299Dc0UUonmxx7",
     "product_id": "prod_VZVLBHaNiwOmd3",
     "full_link": "https://buy.stripe.com/test_aFa3cxgJN2285H586SdAk04",
     "deposit_price_id": "price_1UYO5yRyup299Dc0szI9Fghn",
     "deposit_link": "https://buy.stripe.com/test_fZu9AV2SX7msb1pcn8dAk0n",
     "balance_link": "https://buy.stripe.com/test_6oUbJ3515gX26L9af0dAk0d"},
    {"id": "logo", "name": "Logo Launch", "price_cents": 35000,
     "billing": "one-time", "revisions": 2,
     "blurb": "Logo package: concepts, revisions, and the full file set "
              "(print + web + social).",
     "price_id": "price_1UYMKjRyup299Dc0JpT37nMc",
     "product_id": "prod_VZVLJR1obeilpe",
     "full_link": "https://buy.stripe.com/test_8x28wReBF8qwb1p9aWdAk05",
     "deposit_price_id": "price_1UYO60Ryup299Dc0g3oMDd1C",
     "deposit_link": "https://buy.stripe.com/test_4gMfZjgJN0Y40mL0EqdAk0o",
     "balance_link": "https://buy.stripe.com/test_00w3cx659ayEedBgDodAk0e"},
    {"id": "brand", "name": "Business Brand", "price_cents": 75000,
     "billing": "one-time", "revisions": 3,
     "blurb": "Logo + colors + fonts + business card & letterhead + social kit.",
     "price_id": "price_1UYMKkRyup299Dc0yNCJ1ahG",
     "product_id": "prod_VZVLqc8fngrXjE",
     "full_link": "https://buy.stripe.com/test_28EfZj9hl4ag3yX5YKdAk06",
     "deposit_price_id": "price_1UYO61Ryup299Dc0q0PfvRXy",
     "deposit_link": "https://buy.stripe.com/test_bJeeVfeBF6ioc5tdrcdAk0p",
     "balance_link": "https://buy.stripe.com/test_5kQ4gBeBFeOUd9xevgdAk0f"},
    {"id": "launch", "name": "Brand & Social Launch", "price_cents": 125000,
     "billing": "one-time", "revisions": 3,
     "blurb": "Full brand plus social launch kit — the complete JGA package.",
     "price_id": "price_1UYMKmRyup299Dc0yfBJhBTC",
     "product_id": "prod_VZVLgrteHt1UXW",
     "full_link": "https://buy.stripe.com/test_bJe9AV659ayE8Th5YKdAk07",
     "deposit_price_id": "price_1UYO62Ryup299Dc05aVZKlA8",
     "deposit_link": "https://buy.stripe.com/test_6oU9AV8dh36c5H586SdAk0q",
     "balance_link": "https://buy.stripe.com/test_fZucN7bpt4ag4D10EqdAk0g"},
    {"id": "social", "name": "Social Design", "price_cents": 29900,
     "first_month_cents": 14950,
     "billing": "monthly", "revisions": None,
     "blurb": "Social design every month: posts, stories, and campaign "
              "graphics, done for you.",
     "price_id": None, "product_id": None,
     "full_link": None, "deposit_price_id": None,
     "deposit_link": None, "balance_link": None,
     "stripe_note": "No Stripe price yet — order in-app; the owner bills "
                    "this subscription from the Stripe Dashboard."},
    {"id": "design-subscription", "name": "Design Subscription",
     "price_cents": 49900, "first_month_cents": 24950,
     "billing": "monthly", "revisions": None,
     "blurb": "Ongoing design subscription: a standing design service for "
              "your business, month to month.",
     "price_id": None, "product_id": None,
     "full_link": None, "deposit_price_id": None,
     "deposit_link": None, "balance_link": None,
     "stripe_note": "No Stripe price yet — order in-app; the owner bills "
                    "this subscription from the Stripe Dashboard."},
]

# 12 orderable services across the five families from the portfolio.
SERVICES = [
    {"id": "logo-design", "family": "Brand identity",
     "name": "Logo design", "from_cents": 35000,
     "blurb": "A logo that gives a business a face."},
    {"id": "brand-identity", "family": "Brand identity",
     "name": "Brand identity", "from_cents": 75000,
     "blurb": "Logo, colors, fonts, and the full identity system."},
    {"id": "brand-guidelines", "family": "Brand identity",
     "name": "Brand guidelines", "from_cents": 35000,
     "blurb": "The rules that keep a brand recognizable everywhere."},
    {"id": "business-cards", "family": "Print + business essentials",
     "name": "Business cards", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "flyers", "family": "Promotion + events",
     "name": "Flyers", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "posters", "family": "Promotion + events",
     "name": "Posters", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "event-tickets", "family": "Promotion + events",
     "name": "Event tickets", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "social-graphics", "family": "Social + digital",
     "name": "Social media graphics", "from_cents": 7500,
     "blurb": "Posts, stories, and profile graphics."},
    {"id": "digital-ads", "family": "Social + digital",
     "name": "Digital ad creative", "from_cents": 7500,
     "blurb": "Ad creatives sized for the platforms you run on."},
    {"id": "brochures-menus", "family": "Print + business essentials",
     "name": "Brochures & menus", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "banners-signage", "family": "Promotion + events",
     "name": "Banners & signage", "from_cents": None,
     "blurb": "Printed by Vistaprint — priced from the Vistaprint quote.",
     "print": True},
    {"id": "custom-creative", "family": "Custom creative",
     "name": "Custom creative", "from_cents": None,
     "blurb": "Anything else creative — quoted up front, before work starts."},
]

PRINT_PRODUCTS = [
    {"id": "print-business-cards", "name": "Business cards"},
    {"id": "print-flyers", "name": "Flyers"},
    {"id": "print-posters", "name": "Posters"},
    {"id": "print-event-tickets", "name": "Event tickets"},
    {"id": "print-postcards", "name": "Postcards"},
    {"id": "print-brochures", "name": "Brochures"},
]

ORDER_STATES = ["REQUESTED", "IN_DESIGN", "PROOF_SENT", "PROOF_APPROVED",
                "DELIVERED", "CANCELLED"]


class JGAError(Exception):
    pass


def _hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 salt.encode(), 100000).hex()
    return salt + ":" + digest


def _check_password(password, stored):
    try:
        salt, digest = stored.split(":")
    except ValueError:
        return False
    return secrets.compare_digest(
        hashlib.pbkdf2_hmac("sha256", password.encode(),
                            salt.encode(), 100000).hex(), digest)


def _money(cents):
    return cents  # all amounts are integer cents, never floats


def deposit_cents(price_cents):
    """35% of the price, rounded half-up to the cent."""
    return (price_cents * 35 + 50) // 100


def first_month_cents(pkg):
    """First-month price of a monthly package: half the regular
    monthly price, rounded half-up to the cent. The package dicts
    carry the same value as "first_month_cents" for the catalog;
    this helper computes it from any (possibly discounted) monthly
    price at order time. Not a deposit — it is the first month's
    charge, paid in full to start."""
    price = pkg["price_cents"] if isinstance(pkg, dict) else pkg
    return (price + 1) // 2


def vistaprint_quote(vistaprint_cost_cents, delivery_cents):
    """final = (Vistaprint cost x 1.20 + delivery at cost) x 1.05.

    Delivery is never marked up. Every line of the breakdown is
    returned so the client sees the whole price.
    """
    if not isinstance(vistaprint_cost_cents, int) or not isinstance(delivery_cents, int):
        raise JGAError("Vistaprint cost and delivery must be whole cents")
    if vistaprint_cost_cents < 0 or delivery_cents < 0:
        raise JGAError("Vistaprint cost and delivery cannot be negative")
    product_cents = (vistaprint_cost_cents * 120 + 50) // 100  # +20%
    subtotal_cents = product_cents + delivery_cents
    markup_cents = (subtotal_cents * 5 + 50) // 100            # +5% final
    total_cents = subtotal_cents + markup_cents
    return {
        "vistaprint_cost_cents": vistaprint_cost_cents,
        "product_cents": product_cents,
        "product_markup_pct": 20,
        "delivery_cents": delivery_cents,
        "delivery_markup_pct": 0,
        "subtotal_cents": subtotal_cents,
        "final_markup_cents": markup_cents,
        "final_markup_pct": 5,
        "total_cents": total_cents,
    }


class JGAStore:
    def __init__(self):
        self.owner_hash = None
        self.sessions = {}   # token -> (kind, principal, expires)
        self.clients = {}    # client_id -> dict
        self.clients_by_email = {}
        self.orders = {}     # order_id -> dict
        self._next_client = 1
        self._next_order = 1
        # BCT state chains (milestone 2): order_id -> hash of the order's
        # last certified state. The chain head is the root of trust for
        # transition verification. Rejections are recorded, never silent.
        # (In-memory only in v1, like the orders themselves.)
        self._bct_chain_head: dict[str, str] = {}
        self._bct_rejections: list[dict] = []

    # -- auth ---------------------------------------------------------
    def create_owner(self, password):
        if self.owner_hash is not None:
            raise JGAError("owner already set up")
        if not password or len(password) < 8:
            raise JGAError("owner password must be 8+ characters")
        self.owner_hash = _hash_password(password)

    def login_owner(self, password):
        if self.owner_hash is None:
            raise JGAError("owner not set up yet")
        if not _check_password(password, self.owner_hash):
            raise JGAError("wrong owner password")
        tok = secrets.token_hex(32)
        self.sessions[tok] = ("owner", "owner", time.time() + 24 * 3600)
        return tok

    def create_client(self, name, email, password):
        if not name or not email or "@" not in email:
            raise JGAError("a name and a real email are required")
        email = email.strip().lower()
        if email in self.clients_by_email:
            raise JGAError("an account with that email already exists")
        if not password or len(password) < 8:
            raise JGAError("client password must be 8+ characters")
        cid = "client-%04d" % self._next_client
        self._next_client += 1
        self.clients[cid] = {"client_id": cid, "name": name.strip(),
                             "email": email, "password_hash": _hash_password(password)}
        self.clients_by_email[email] = cid
        return {"client_id": cid, "name": name.strip(), "email": email}

    def login_client(self, email, password):
        cid = self.clients_by_email.get((email or "").strip().lower())
        if cid is None:
            raise JGAError("no account with that email")
        if not _check_password(password, self.clients[cid]["password_hash"]):
            raise JGAError("wrong password")
        tok = secrets.token_hex(32)
        self.sessions[tok] = ("client", cid, time.time() + 24 * 3600)
        return tok, cid

    def logout(self, token):
        self.sessions.pop(token, None)

    def _principal(self, token):
        sess = self.sessions.get(token or "")
        if not sess:
            raise JGAError("sign in first")
        kind, principal, expires = sess
        if time.time() > expires:
            self.sessions.pop(token, None)
            raise JGAError("session expired — sign in again")
        return kind, principal

    def _require_owner(self, token):
        kind, principal = self._principal(token)
        if kind != "owner":
            raise JGAError("owner only")
        return principal

    def _require_client(self, token):
        kind, principal = self._principal(token)
        if kind != "client":
            raise JGAError("client sign-in required")
        return principal

    # -- public catalog ------------------------------------------------
    def public_catalog(self):
        mode = stripe_mode()
        if mode == "live":
            notice = ("Stripe is LIVE — real payments on the live "
                      "Jaysgraphicarts account. Pay only through the "
                      "links shown here.")
            account = "Jaysgraphicarts"
        elif mode == "test":
            notice = ("Stripe is in TEST MODE. No real money moves.")
            account = "Jays graphic arts sandbox"
        else:
            notice = ("Stripe is not configured yet — payment links "
                      "are unavailable until the owner sets the Stripe "
                      "keys. You can still place an order; the owner "
                      "will send a payment link.")
            account = None
        return {
            "business": BUSINESS,
            "services": SERVICES,
            "packages": [package_with_resolved_links(p) for p in PACKAGES],
            "print_products": PRINT_PRODUCTS,
            "process": ["Discover", "Direction", "Design", "Revise", "Deliver"],
            "design_directions": ["Street Bold", "Quiet Premium",
                                  "Community Warmth", "Digital Rhythm"],
            "terms": BUSINESS["terms"],
            "artist_discounts": {
                tier: {"pct": d["pct"], "code": d["code"]}
                for tier, d in TIER_DISCOUNTS.items()},
            "stripe": {
                "mode": mode,
                "notice": notice,
                "account": account,
            },
            "vistaprint": {
                "formula": "final = (Vistaprint cost x 1.20 + delivery at "
                           "cost) x 1.05",
                "note": "Delivery is charged at Vistaprint's actual shipping "
                        "cost and is never marked up.",
            },
            "data_notice": "In-memory v1: restarting the server clears all "
                           "orders and sessions. The free Render instance "
                           "sleeps after inactivity.",
        }

    def stripe_links(self):
        mode = stripe_mode()
        if mode == "live":
            notice = ("Live mode — live payment links only. A link "
                      "shown as \"not_configured\" has no live link "
                      "set up yet; no test link is ever served here.")
        elif mode == "test":
            notice = "Test mode — no real money moves."
        else:
            notice = ("Stripe is not configured — no payment links "
                      "available until the owner sets the Stripe keys.")
        return {"mode": mode,
                "notice": notice,
                "packages": [package_with_resolved_links(p)
                             for p in PACKAGES]}

    # -- orders ---------------------------------------------------------
    def create_order(self, token, package_id=None, service_id=None,
                     brief="", print_product_id=None,
                     vistaprint_cost_cents=None, delivery_cents=None,
                     discount_code=None):
        cid = self._require_client(token)
        if not (brief or "").strip() and not package_id and not service_id:
            raise JGAError("tell us what you need — a package, a service, or a brief")
        order = {"client_id": cid, "brief": (brief or "").strip(),
                 "created_at": int(time.time()),
                 "state": "REQUESTED", "proof": "none",
                 "deposit_paid": False, "balance_paid": False,
                 "paid_in_full": False, "payments": [],
                 "vistaprint": None, "clean_files_released": False,
                 "discount_code": None, "discount_pct": 0,
                 "full_price_cents": None}
        if discount_code:
            code = (discount_code or "").strip().upper()
            if code not in DISCOUNT_CODES:
                raise JGAError("unknown discount code")
            order["discount_code"] = code
            order["discount_pct"] = DISCOUNT_CODES[code][1]
        if package_id:
            pkg = next((p for p in PACKAGES if p["id"] == package_id), None)
            if pkg is None:
                raise JGAError("unknown package")
            # Monthly packages ARE ordered in-app (see the module
            # docstring, the package stripe_note, and the storefront):
            # first month half off, paid in full to start — that
            # first-month charge IS the deposit, and the balance is
            # 0. The owner bills the recurring subscription from the
            # Stripe Dashboard. A discount code applies to the regular
            # monthly price first; the first month is half of the
            # discounted price, and full_price_cents records the
            # pre-discount regular monthly price.
            if pkg.get("billing") == "monthly":
                regular = pkg["price_cents"]
                if order["discount_pct"]:
                    regular = (regular * (100 - order["discount_pct"])
                               // 100)
                order.update({"kind": "package", "package_id": pkg["id"],
                              "title": pkg["name"], "billing": "monthly",
                              "price_cents": first_month_cents(regular)})
                # full_price_cents is the pre-discount regular monthly
                # price, with or without a discount code.
                order["full_price_cents"] = pkg["price_cents"]
            else:
                price = pkg["price_cents"]
                if order["discount_pct"]:
                    order["full_price_cents"] = price
                    price = price * (100 - order["discount_pct"]) // 100
                order.update({"kind": "package", "package_id": pkg["id"],
                              "title": pkg["name"], "billing": "one-time",
                              "price_cents": price})
        elif print_product_id:
            prod = next((p for p in PRINT_PRODUCTS if p["id"] == print_product_id), None)
            if prod is None:
                raise JGAError("unknown print product")
            if vistaprint_cost_cents is not None or delivery_cents is not None:
                raise JGAError("print costs are owner-controlled; place the order first and wait for the owner quote")
            order.update({"kind": "print", "print_product_id": prod["id"],
                          "title": prod["name"] + " (Vistaprint print)",
                          "price_cents": None, "deposit_cents": None,
                          "balance_cents": None, "vistaprint": None,
                          "quote_pending": True})
        elif service_id:
            svc = next((s for s in SERVICES if s["id"] == service_id), None)
            if svc is None:
                raise JGAError("unknown service")
            price = svc.get("from_cents")
            if price is None:
                # No price to order against: a bare service order
                # cannot be priced, so say what to do instead.
                # Print services go through the Print product flow
                # (owner sets the Vistaprint quote); custom creative
                # has no order path — the owner quotes it directly.
                if svc.get("print"):
                    raise JGAError(
                        "this service is printed by Vistaprint and priced "
                        "from the Vistaprint quote — choose it under "
                        "'Print product' in the order form and place the "
                        "order; the owner will send your price before "
                        "work starts")
                raise JGAError(
                    "custom creative is quoted up front — call "
                    "(779) 381-3167 or email jgaos2026@gmail.com with "
                    "your brief and the owner will quote it")
            if order["discount_pct"]:
                order["full_price_cents"] = price
                price = price * (100 - order["discount_pct"]) // 100
            order.update({"kind": "service", "service_id": svc["id"],
                          "title": svc["name"], "price_cents": price})
        else:
            raise JGAError("pick a package, a service, or a print product")
        if order.get("price_cents") is not None:
            if order.get("billing") == "monthly":
                # First month half off, paid in full to start: the
                # deposit IS the first-month charge, balance is 0.
                order["deposit_cents"] = order["price_cents"]
                order["balance_cents"] = 0
            else:
                order["deposit_cents"] = deposit_cents(order["price_cents"])
                order["balance_cents"] = (order["price_cents"]
                                          - order["deposit_cents"])
        oid = "order-%04d" % self._next_order
        self._next_order += 1
        order["order_id"] = oid
        self.orders[oid] = order
        return self._order_view(order, cid)

    def set_print_quote(self, token, order_id, vistaprint_cost_cents, delivery_cents):
        """Set the final print price from an owner-entered supplier quote.

        The 35% deposit is computed from the owner-set price; an
        artist discount code on the order (if any) applies to the
        quoted price first, and the pre-discount total is recorded
        as full_price_cents."""
        self._require_owner(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if order.get("kind") != "print":
            raise JGAError("only print orders accept a Vistaprint quote")
        if not order.get("quote_pending"):
            raise JGAError("print quote has already been set")
        quote = vistaprint_quote(vistaprint_cost_cents, delivery_cents)
        order["vistaprint"] = quote
        total = quote["total_cents"]
        if order.get("discount_pct"):
            order["full_price_cents"] = total
            total = total * (100 - order["discount_pct"]) // 100
        order["price_cents"] = total
        order["deposit_cents"] = deposit_cents(total)
        order["balance_cents"] = total - order["deposit_cents"]
        order["quote_pending"] = False
        order["quote_set_at"] = int(time.time())
        return self._order_view(order)

    def expected_payment_amount(self, token, order_id, kind):
        self._require_owner(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if order.get("price_cents") is None:
            raise JGAError("payment cannot be accepted before the order is priced")
        if kind not in ("deposit", "balance", "full"):
            raise JGAError("payment kind must be deposit, balance or full")
        return {"deposit": order["deposit_cents"],
                "balance": order["balance_cents"],
                "full": order["price_cents"]}[kind]

    def _order_view(self, order, viewer_client_id=None):
        view = {k: v for k, v in order.items()}
        return view

    def list_orders(self, token):
        kind, principal = self._principal(token)
        if kind == "owner":
            return [self._order_view(o) for o in self.orders.values()]
        return [self._order_view(o) for o in self.orders.values()
                if o["client_id"] == principal]

    def get_order(self, token, order_id):
        kind, principal = self._principal(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if kind == "client" and order["client_id"] != principal:
            raise JGAError("that order is not yours")
        return self._order_view(order)

    def bct_status(self, token):
        """Owner-only Prove-it panel data: for every order, the
        recorded chain head, the hash the current state SHOULD have,
        and whether they match — plus every recorded BCT rejection.
        A mismatch means the chain head does not anchor the order's
        current state (tampered head, stale head, or a transition
        that bypassed the gate) and must be investigated, never
        ignored. Heads are hashes, never secrets."""
        self._require_owner(token)
        orders = []
        for oid, order in self.orders.items():
            expected = bct_verify.state_hash(
                {"order_id": oid, "state": order["state"]})
            head = self._bct_chain_head.get(oid)
            orders.append({
                "order_id": oid,
                "state": order["state"],
                "proof": order["proof"],
                "chain_head": head,
                "expected_state_hash": expected,
                "verified": head == expected,
                "has_chain": head is not None,
            })
        return {"orders": orders,
                "rejections": list(self._bct_rejections),
                "note": "Verified means the recorded chain head equals "
                        "the hash of the order's current state. An "
                        "order with no chain yet (no state change since "
                        "it was placed) has has_chain false and is not "
                        "a failure — its first transition certifies it."}

    def _bct_certify_order_transition(self, order, to_state):
        """BCT gate (milestone 2): an order state change is certified only
        when the transition is chained to the order's recorded state hash
        and actually changes state — the fixed BctVerifier layer-5 rules
        (see bct_verify.py). The order's chain head is passed as the
        anchoring registry (finding 15), so a forged, stale, or
        branching parent is rejected; genesis is allowed only for an
        order with no head yet. Trust root: the prior is ALWAYS read
        from this dict, never from a caller — a caller cannot inject a
        parent. The dict itself is the anchor: if it (or the snapshot
        file it persists to) is tampered with, this layer cannot tell —
        cross-checking a restored head against the evidence ledger is
        now available as `bct_verify.verify_head_against_ledger`
        (round 3: mechanism only — the app does not yet record heads
        as evidence entries or call it on startup; see its docstring
        for what enabling it takes). Returns the new state hash and advances the
        chain head. Raises JGAError and records the rejection on any
        failure: the transition must not proceed."""
        prior = self._bct_chain_head.get(order["order_id"], bct_verify.GENESIS)
        new_state = {"order_id": order["order_id"], "state": to_state}
        declared = bct_verify.state_hash(new_state)
        transition = bct_verify.compute_transition_hash(declared, prior)
        ok, reason = bct_verify.verify_transition(
            prior, new_state, declared, transition,
            identity=order["order_id"], registry=self._bct_chain_head,
            allow_genesis=True)
        if not ok:
            self._bct_rejections.append({
                "order_id": order["order_id"], "from_state": order["state"],
                "to_state": to_state, "reason": reason})
            raise JGAError(
                "BCT verification failed for order %s: %s" % (order["order_id"], reason))
        self._bct_chain_head[order["order_id"]] = declared
        return declared

    def approve_proof(self, token, order_id):
        cid = self._require_client(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if order["client_id"] != cid:
            raise JGAError("that order is not yours")
        if order["proof"] != "sent":
            raise JGAError("there is no proof waiting for your approval yet")
        self._bct_certify_order_transition(order, "PROOF_APPROVED")
        order["proof"] = "approved"
        order["state"] = "PROOF_APPROVED"
        return self._order_view(order)

    def set_order_state(self, token, order_id, state):
        self._require_owner(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if state not in ORDER_STATES:
            raise JGAError("unknown order state")
        cur = order["state"]
        allowed = {
            "REQUESTED": ["IN_DESIGN", "CANCELLED"],
            "IN_DESIGN": ["PROOF_SENT", "CANCELLED"],
            "PROOF_SENT": ["CANCELLED"],  # client approves the proof
            "PROOF_APPROVED": ["DELIVERED", "IN_DESIGN", "CANCELLED"],
            "DELIVERED": [],
            "CANCELLED": [],
        }
        if state not in allowed.get(cur, []):
            raise JGAError("cannot move an order from %s to %s" % (cur, state))
        if order.get("price_cents") is None:
            raise JGAError("print order cannot advance until the owner sets its Vistaprint quote")
        if state == "DELIVERED":
            if order["proof"] != "approved":
                raise JGAError("clean files release only after the client "
                               "approves the proof")
            if not order["paid_in_full"]:
                raise JGAError("clean files release only after final payment "
                               "is cleared")
        # Certify first. No business flags may mutate if BCT rejects.
        self._bct_certify_order_transition(order, state)
        if state == "PROOF_SENT":
            order["proof"] = "sent"
        if state == "DELIVERED":
            order["clean_files_released"] = True
        order["state"] = state
        return self._order_view(order)

    def record_payment(self, token, order_id, stripe_object_id,
                       amount_cents, kind, verified_payment=None):
        """Record a CLEARED Stripe payment. Receipt-only: the app moves
        no bank funds. The payment MUST have been retrieved and verified
        directly with Stripe first (verified_payment, from
        server.verify_stripe_payment): a succeeded USD PaymentIntent,
        pi_ only, bound to this order by metadata[order_id], with
        amount_received equal to what is owed for that kind, and its
        livemode must match the configured Stripe key — a live key
        accepts live payments only, a test key test payments only, and
        with no key configured nothing is recorded at all. A
        PaymentIntent already recorded on any order is refused
        (cross-order replay). A balance cannot be recorded before the
        deposit; a full payment cannot be combined with a prior
        deposit or balance. The mode is stored on the payment record."""
        self._require_owner(token)
        order = self.orders.get(order_id)
        if order is None:
            raise JGAError("no such order")
        if order.get("price_cents") is None:
            raise JGAError("payment cannot be accepted before the order is priced")
        if not isinstance(verified_payment, dict):
            raise JGAError("payment must be retrieved and verified directly with Stripe")
        metadata = verified_payment.get("metadata")
        mode = stripe_mode()
        if mode == NOT_CONFIGURED:
            raise JGAError("Stripe is not configured — set "
                           "STRIPE_SECRET_KEY before recording payments")
        payment_mode = "live" if verified_payment.get("livemode") else "test"
        if payment_mode != mode:
            raise JGAError("that payment is a %s-mode payment but Stripe "
                           "is configured in %s mode — refusing to record "
                           "it" % (payment_mode, mode))
        if (verified_payment.get("id") != stripe_object_id
                or verified_payment.get("status") != "succeeded"
                or verified_payment.get("currency") != "usd"
                or not isinstance(metadata, dict)
                or metadata.get("order_id") != order_id):
            raise JGAError("Stripe payment verification failed or PaymentIntent is not bound to this order")
        if not isinstance(stripe_object_id, str) or not re.fullmatch(r"pi_[A-Za-z0-9]+", stripe_object_id):
            raise JGAError("only Stripe PaymentIntent IDs are accepted")
        if kind not in ("deposit", "balance", "full"):
            raise JGAError("payment kind must be deposit, balance or full")
        expected = {"deposit": order["deposit_cents"],
                    "balance": order["balance_cents"],
                    "full": order["price_cents"]}[kind]
        if int(amount_cents) != expected or verified_payment.get("amount_received") != expected:
            raise JGAError("verified Stripe amount does not equal the %s amount of %d cents"
                           % (kind, expected))
        if any(p.get("stripe_object_id") == stripe_object_id
               for existing_order in self.orders.values()
               for p in existing_order["payments"]):
            raise JGAError("Stripe object id already recorded; cross-order replay rejected")
        if kind == "deposit" and order["deposit_paid"]:
            raise JGAError("deposit already recorded")
        if kind == "balance":
            if not order["deposit_paid"]:
                raise JGAError("balance cannot be recorded before the deposit")
            if order["balance_paid"]:
                raise JGAError("balance already recorded")
        if kind == "full":
            if order["payments"]:
                raise JGAError("full payment cannot be combined with a prior deposit or balance")
            if order["paid_in_full"]:
                raise JGAError("full payment already recorded")
        order["payments"].append({"stripe_object_id": stripe_object_id,
                                  "amount_cents": int(amount_cents),
                                  "kind": kind,
                                  "stripe_mode": payment_mode})
        if kind in ("deposit", "full"):
            order["deposit_paid"] = True
        if kind in ("balance", "full"):
            order["balance_paid"] = True
        # A zero balance is already settled: a monthly order's
        # first-month (deposit) payment pays it in full. Project
        # orders still need the balance recorded before this is True.
        order["paid_in_full"] = order["deposit_paid"] and (
            order["balance_paid"] or order["balance_cents"] == 0)
        return self._order_view(order)
