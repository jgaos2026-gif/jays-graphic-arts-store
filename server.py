"""Jay's Graphic Arts — Render app, v1.

A real, runnable storefront (not a mockup): a stdlib-only Python
HTTP server wrapping the jga.py engine, plus a phone-first PWA
frontend in frontend/. Open http://127.0.0.1:8080/ after starting it.

    python3 server.py [--port 8080] [--host 127.0.0.1]

Auth: owner setup once (8+ character password), then owner/client
login with passwords (PBKDF2 hashes, session tokens, 24h TTL).
Every mutating call needs a Bearer token. Clients can act only for
themselves; the owner can act for any order.

Money rules, unchanged from the business:
- Project packages: 35% to start, balance before final clean files.
  Monthly packages: first month half off, then the regular monthly
  price — the first-month charge is paid in full to start, no
  balance. Proof approval before anything is final. Clean files
  release ONLY after final payment is cleared AND the client
  approves the proof.
- Vistaprint print pricing: final = (Vistaprint cost x 1.20 +
  delivery at cost) x 1.05. Delivery is never marked up.
- Stripe mode follows the environment (see jga.stripe_mode): live
  when STRIPE_SECRET_KEY starts with sk_live_ or rk_live_, test
  when it starts with sk_test_ or rk_test_, not_configured when
  unset. /api/health reports
  the mode only — never any key value. Live payment links come
  from STRIPE_LIVE_LINKS (JSON); a live package with no live link
  reports "not_configured" for that link, never a test link.
- Owner login is NOT on any public page. The owner console lives
  only at the unguessable path OWNER_PATH below — no link to it
  from /, /frontend/*, or any API response. It still needs the
  owner password; the path is obscurity on top of auth, not a
  replacement for it.
- Social Design ($299/mo) and Design Subscription ($499/mo) have no
  Stripe price yet: they are ordered in-app and billed by the owner
  from the Stripe Dashboard.

Limits, stated so they cannot drift:
- v1 is SINGLE-PROCESS and IN-MEMORY by default. Restarting the server
  clears all clients, orders, and sessions. A public multi-user release
  needs a real database with transactions first.
- Supabase mode: when SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are set
  in the environment, the server uses the Supabase project as its durable
  store (supabase_store.py, stdlib PostgREST, service-role key held by
  the server only). Intake, quotes, payments, QA, VERA decisions, state
  advances, exceptions, and evidence go through the brick1
  security-definer functions; the 10-bucket brick1 allocation is the
  Brick 1 allocation, NOT the Talent Agent Plus 11VT. If Supabase is
  unset or unreachable at startup, the server runs in-memory exactly as
  before and says so on /api/health ("store": "in-memory"). The runtime
  engine still holds live state in memory in v1 — the adapter is the
  durable-store client, not a full engine-to-Postgres migration (that is
  verified against the live database, not claimed here).
- This is NOT an APK/AAB and NOT on the Play Store. It is the
  working app a Play Store wrapper (Capacitor/Android Studio)
  would package.
- Tokens are stored in the browser's localStorage in v1. A packaged
  phone app must move them to platform secure storage.
"""
import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from jga import (JGAStore, JGAError, vistaprint_quote, VERSION,  # noqa: E402
                 stripe_mode, stripe_status, ELEVEN_VT_RATES, TIER_DISCOUNTS,
                 BUSINESS)  # noqa: E402
from supabase_store import SupabaseStore, SupabaseError  # noqa: E402
import outbox as outbox_mod  # noqa: E402
from ava_braid import AvaBraid, AVA_FINGERPRINT  # noqa: E402
from ava_authority import (AvaAuthority, ALLOWED as AVA_ALLOWED,  # noqa: E402
                           REFUSED as AVA_REFUSED)  # noqa: E402
from ava_sms import AvaSms, twilio_configured  # noqa: E402
from ava_chat import AvaChat  # noqa: E402

# Offline outbox (v1.2): replay cache keyed by (token, outbox kind, key).
# Replaying a key returns the original result and applies nothing
# twice. In-memory in v1 (restart clears it — the same v1 limit as
# orders themselves); the browser queue is the durable copy.
REPLAY_CACHE = {}
OUTBOX = outbox_mod.Outbox()

# Owner console path — the ONLY route that serves the owner login.
# Unguessable on purpose; never linked from any public page. Recorded
# in the project plan (John's own document) and the README. Changing
# it means updating both. Auth (owner password) still gates everything.
OWNER_PATH = "/jga-owner-7f3k9q2x"

# Largest JSON request body accepted (bytes). Every API body is a
# small JSON object; anything larger, a negative length, or a
# non-numeric Content-Length is refused before any bytes are read,
# so one request cannot hold a worker reading forever or fill memory.
MAX_BODY_BYTES = 1024 * 1024


class BodyError(Exception):
    """Malformed or oversized request body: (status, message)."""

APP = JGAStore()


def verify_stripe_payment(payment_intent_id, expected_amount_cents, order_id):
    """Retrieve the PaymentIntent from Stripe; never trust a client-supplied ID.

    Mode follows STRIPE_SECRET_KEY: a live key verifies live
    PaymentIntents only, a test key test PaymentIntents only — a
    mode mismatch is refused, never recorded."""
    if not isinstance(payment_intent_id, str) or not re.fullmatch(r"pi_[A-Za-z0-9]+", payment_intent_id):
        raise JGAError("only a Stripe PaymentIntent ID (pi_) is accepted")
    secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if secret.startswith(("sk_live_", "rk_live_")):
        expected_livemode = True
    elif secret.startswith(("sk_test_", "rk_test_")):
        expected_livemode = False
    else:
        raise JGAError("Stripe verification is unavailable; configure STRIPE_SECRET_KEY")
    request = urllib.request.Request(
        "https://api.stripe.com/v1/payment_intents/" + payment_intent_id,
        headers={"Authorization": "Bearer " + secret},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payment = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise JGAError("Stripe could not verify that PaymentIntent") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise JGAError("Stripe verification request failed") from exc
    if payment.get("id") != payment_intent_id:
        raise JGAError("Stripe returned a different PaymentIntent")
    if payment.get("status") != "succeeded":
        raise JGAError("Stripe PaymentIntent is not succeeded")
    if payment.get("amount_received") != expected_amount_cents:
        raise JGAError("Stripe amount received does not match the order amount")
    if payment.get("currency") != "usd":
        raise JGAError("Stripe PaymentIntent currency must be USD")
    metadata = payment.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("order_id") != order_id:
        raise JGAError("Stripe PaymentIntent metadata must bind it to this order")
    if payment.get("livemode") is not expected_livemode:
        raise JGAError("Stripe PaymentIntent mode does not match the configured Stripe mode")
    return payment

# Durable store (Supabase) if configured and reachable at startup;
# otherwise the existing in-memory store, exactly as before.
# Never crashes, never logs a key — see supabase_store.py.
STORE = SupabaseStore.from_env()
STORE_MODE = "supabase" if STORE.initialize() else "in-memory"

# AVA shared-memory braid (v1.2, Pass 3): one identity `ava`, one
# hash-chained memory every AVA instance reads and writes. BRAID
# connects to the shared `ava` chain in the jga-apps Supabase
# project (migration supabase/migrations/001_ava_unified.sql must be
# applied in the dashboard first). initialize() is best-effort and
# never raises; in this workspace there is no service-role key, so
# the state is "blocked" until John's env/key step. See ava_braid.py
# for the honest state machine (blocked / pending / connected).
# AUTHORITY is AVA's governed change power: she is the fallback
# operator when Rumi is unavailable or lacks the access — NOT a
# bypass around John's approval. Every request is a Decision Record;
# money, prices, signing, and deliverable releases are refused in
# code (ava_authority.py). The owner credential is the
# authorization: these endpoints are owner-only.
BRAID = AvaBraid.from_env()
BRAID.initialize()
# AVA's texts to John (ava_sms.py): urgent problems text at once,
# routine items ride one combined digest. Until John's Twilio
# unblock (Cloudflare checkbox + paid upgrade), sends queue
# gracefully — twilio_configured() is False and nothing crashes.
SMS = AvaSms()
AUTHORITY = AvaAuthority(
    braid=BRAID,
    sms=SMS,
    appliers={"order.state": lambda tok, p: APP.set_order_state(
        tok, p["order_id"], p["state"])})


def _ava_chat_facts():
    """Public facts for AVA chat — built from the app's own catalog
    at call time, never hardcoded prices, so the answers can never
    drift from what the storefront shows."""
    cat = APP.public_catalog()
    offerings = []
    for p in cat["packages"]:
        if p.get("billing") == "monthly":
            fm = p.get("first_month_cents")
            if fm is None:
                fm = p["price_cents"] // 2
            price = "$%d/month, $%.2f first month (half off)" % (
                p["price_cents"] // 100, fm / 100.0)
        else:
            price = "from $%d" % (p["price_cents"] // 100)
        offerings.append("%s — %s. %s"
                         % (p["name"], price, p.get("blurb") or ""))
    names = {"starter": "Starter", "pro": "Pro", "full-label": "Full Label"}
    discounts = ", ".join(
        "%s %d%% off (code %s)" % (names.get(t, t), d["pct"], d["code"])
        for t, d in cat["artist_discounts"].items())
    # First-month half-off facts are built from the catalog at call
    # time, never hardcoded prices, so they can never drift from
    # what the storefront shows.
    def _dollars(cents):
        return "$%.2f" % (cents / 100.0) if cents % 100 else "$%d" % (cents // 100)
    monthly = [p for p in cat["packages"] if p.get("billing") == "monthly"]
    first_month_bits = "; ".join(
        "%s %s first month, then %s/month"
        % (p["name"],
           _dollars(p.get("first_month_cents")
                    if p.get("first_month_cents") is not None
                    else p["price_cents"] // 2),
           _dollars(p["price_cents"]))
        for p in monthly)
    return {
        "app": "Jay's Graphic Arts",
        "contact": "Email %s or call %s (%s)."
                   % (BUSINESS["email"], BUSINESS["phone"],
                      BUSINESS["city"]),
        "owner": ("Jay's Graphic Arts LLC, run by John Arenz in "
                  "Peoria, Illinois."),
        "offerings_title": "packages",
        "offerings": offerings,
        "flow": ("Pick a package below, send your brief (upload a file "
                 "or write a prompt), pay to start through Stripe — "
                 "project packages pay the 35% deposit, monthly "
                 "packages pay the first month half off — approve the "
                 "marked proof, then pay the balance (project packages "
                 "only). Clean files are yours only after final "
                 "payment and proof approval. How it works: "
                 "Discover → Direction → Design → Revise → Deliver."),
        "own_order": ("To check your own order, sign in on the My "
                      "Orders tab above — orders are private to your "
                      "account. If something looks wrong, Email %s or "
                      "call %s." % (BUSINESS["email"], BUSINESS["phone"])),
        "proof": ("Every order is sealed into a hash-chained evidence "
                  "ledger — the owner can replay it to prove nothing "
                  "was changed. The braid idea behind it (braided "
                  "computational topology) is not proven yet — that is "
                  "stated plainly. What you can check today is the "
                  "ledger, the test suite, and the live Stripe "
                  "checkout."),
        "first_month": ("First month half off on monthly packages: %s. "
                        "Project packages keep the 35%% deposit to start, "
                        "with the balance before final clean files. No "
                        "first month free — the first month is half off."
                        % first_month_bits),
        "discounts": ("Artists on a paid Talent Agent Plus plan get "
                      "design discounts: %s. Use the code when you "
                      "order." % discounts),
        "pay": ("Pay through the Stripe links on the order page — "
                "project packages: 35% deposit to start, the 65% "
                "balance before final clean files; monthly packages: "
                "first month half off, then the regular monthly price. "
                + cat["stripe"]["notice"]),
        "extra": ("Print pricing is honest: %s. Delivery is charged "
                  "at Vistaprint's actual shipping cost and is never "
                  "marked up. Example: $50.00 cost + $8.00 delivery "
                  "→ $71.40." % cat["vistaprint"]["formula"]),
        "extra_keywords": ("print", "vistaprint", "flyer"),
    }


def _ava_chat_answer(message):
    """POST /api/ava/chat — public, no sign-in. AVA answers from the
    public facts; action demands are refused + recorded as Decision
    Records by the authority. Raises ValueError for an empty or
    overlong message (the handler turns it into a 400)."""
    return AvaChat(AUTHORITY, BRAID, _ava_chat_facts()).answer(message)


def _parse_cents(value, name):
    """Forgiving whole-cents parser for money fields: accepts an
    int, or a string with whitespace / "$" / commas stripped
    ("1,000", "$1,000"). A decimal is refused with a plain-words
    error — this field is cents, $1 = 100 cents, so $50 is 5000,
    never 50.00. Anything else is refused with what to type."""
    if isinstance(value, bool):
        raise JGAError("%s must be a whole number of cents "
                       "($1 = 100 cents, so $50 is 5000)" % name)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != int(value):
            raise JGAError("%s must be a whole number of cents "
                           "($1 = 100 cents, so $50 is 5000)" % name)
        return int(value)
    text = str(value or "").strip().replace("$", "").replace(",", "").strip()
    if not re.fullmatch(r"-?\d+", text or ""):
        raise JGAError("%s must be a whole number of cents "
                       "($1 = 100 cents, so $50 is 5000) — got %r"
                       % (name, value))
    return int(text)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass  # keep the console clean; errors go in the JSON body

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            self._send(404, {"error": "not found"})
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not raw_len.isdigit():
            # Negative or non-numeric: rfile.read(-1) would block
            # until the client closes the connection.
            self.close_connection = True
            raise BodyError(400, "invalid Content-Length")
        n = int(raw_len)
        if n > MAX_BODY_BYTES:
            self.close_connection = True
            raise BodyError(413, "request body too large")
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except Exception:
            return {}

    def _token(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:]
        return ""

    # -- offline outbox: idempotency replay -------------------------
    def _idem_key(self):
        return (self.headers.get("Idempotency-Key") or "").strip() or None

    def _replay_get(self, scope, token, key):
        if not key:
            return None
        hit = REPLAY_CACHE.get((token, scope, key))
        if hit is None:
            return None
        out = dict(hit)
        out["idempotent_replay"] = True
        return out

    def _replay_put(self, scope, token, key, result):
        if key and isinstance(result, dict):
            REPLAY_CACHE[(token, scope, key)] = dict(result)

    def _apply_sync_item(self, tok, kind, b):
        """Apply one queued outbox item. Only allowlisted kinds reach
        here (the caller checks classify(kind) first); money kinds
        never reach here at all — they go to needs-review."""
        if kind == "order.create":
            return APP.create_order(
                tok, package_id=b.get("package_id"),
                service_id=b.get("service_id"),
                brief=b.get("brief", ""),
                print_product_id=b.get("print_product_id"),
                vistaprint_cost_cents=b.get("vistaprint_cost_cents"),
                delivery_cents=b.get("delivery_cents"),
                discount_code=b.get("discount_code"))
        if kind == "order.approve-proof":
            return APP.approve_proof(tok, b["order_id"])
        if kind == "order.state":
            return APP.set_order_state(tok, b["order_id"], b["state"])
        if kind == "client.signup":
            return APP.create_client(b["name"], b["email"], b["password"])
        raise JGAError("unknown outbox kind %r" % (kind,))

    def _outbox_sync(self, tok, body):
        """POST /api/outbox/sync — replay the browser's queued actions
        after reconnect. Per-item result: synced / failed (kept in the
        queue, error shown) / needs-review (kept for the owner, never
        auto-applied). Nothing is silently dropped. The public kind
        (client.signup) needs no session — that endpoint is public
        already; every other kind needs a valid session for that item,
        or the item fails with 'sign in again'."""
        results = []
        for item in (body.get("items") or []):
            if not isinstance(item, dict):
                continue
            key = (item.get("idempotency_key") or "").strip()
            kind = item.get("kind") or ""
            policy = outbox_mod.classify(kind)
            base = {"idempotency_key": key, "kind": kind,
                    "label": policy["label"]}
            cached = self._replay_get(kind, tok, key) if key else None
            if cached is not None:
                base.update({"status": "synced", "idempotent_replay": True,
                             "result": cached})
                results.append(base)
                continue
            if not policy["auto_retry"]:
                base.update({"status": "needs-review",
                             "reason": policy.get("review_reason")
                             or policy.get("note", "")})
                results.append(base)
                continue
            if kind != "client.signup":
                try:
                    APP._principal(tok)
                except Exception as e:
                    base.update({"status": "failed",
                                 "error": "sign in again to send this: " + str(e)})
                    AUTHORITY.report_problem(
                        "outbox", kind,
                        "An offline %s needs a fresh sign-in before it can "
                        "be sent — it is still waiting in the queue"
                        % (policy["label"],),
                        detail=str(e))
                    results.append(base)
                    continue
            try:
                result = self._apply_sync_item(tok, kind, item.get("body") or {})
            except Exception as e:
                base.update({"status": "failed", "error": str(e)})
                AUTHORITY.report_problem(
                    "outbox", kind,
                    "An offline %s could not be sent — it is still "
                    "waiting in the queue" % (policy["label"],),
                    detail=str(e))
                results.append(base)
                continue
            self._replay_put(kind, tok, key, result)
            base.update({"status": "synced", "result": result})
            results.append(base)
        return {"ok": True, "results": results,
                "boundary": outbox_mod.OFFLINE_BOUNDARY}

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/":
                return self._send_file(os.path.join(HERE, "frontend", "index.html"), "text/html")
            if path == OWNER_PATH:
                return self._send_file(os.path.join(HERE, "frontend", "owner.html"), "text/html")
            if path.startswith("/frontend/"):
                name = os.path.basename(path)
                if not name:
                    return self._send(404, {"error": "not found"})
                # The owner console is served ONLY at OWNER_PATH above.
                # Its HTML must not be reachable by filename guess.
                if name == "owner.html":
                    return self._send(404, {"error": "unknown route"})
                ctype = {"html": "text/html", "js": "text/javascript",
                         "css": "text/css", "json": "application/json",
                         "svg": "image/svg+xml"}.get(name.rsplit(".", 1)[-1], "text/plain")
                return self._send_file(os.path.join(HERE, "frontend", name), ctype)
            if path == "/api/health":
                status = stripe_status()
                return self._send(200, {"ok": True, "product": "Jay's Graphic Arts",
                                        "version": VERSION,
                                        "banking_execution": "NONE_LEDGER_RECEIPT_ONLY",
                                        "stripe_mode": status["mode"],
                                        "stripe_configured": status["configured"],
                                        "stripe_publishable_configured": status["publishable_configured"],
                                        "stripe_publishable_key_mode_matches": status["publishable_key_mode_matches"],
                                        "store": STORE_MODE, "supabase_configured": STORE.configured,
                                        "ava_braid": BRAID.status()["state"],
                                        "ava_identity": AVA_FINGERPRINT})
            if path == "/api/outbox/policy":
                return self._send(200, {"ok": True,
                                        "boundary": outbox_mod.OFFLINE_BOUNDARY,
                                        "kinds": {k: {"auto_retry": v["auto_retry"],
                                                      "is_payment": v["is_payment"],
                                                      "label": v["label"],
                                                      "note": v["note"]}
                                                  for k, v in outbox_mod.KINDS.items()}})
            if path == "/api/ava/status":
                # Owner-only: braid state + identity + the change
                # scope AVA is allowed to act in (and what she may
                # never do). The fingerprint is public by design;
                # nothing here carries a key or room content.
                APP._require_owner(self._token())
                return self._send(200, {"ok": True,
                                        "braid": BRAID.status(),
                                        "allowed": AVA_ALLOWED,
                                        "refused": AVA_REFUSED,
                                        "decisions_recorded": len(AUTHORITY.decisions()),
                                        "problems_open": len(
                                            [p for p in AUTHORITY.problems()
                                             if p["status"] == "open"]),
                                        "sms_pending": len(SMS.list_pending()),
                                        "twilio_configured": twilio_configured()})
            if path == "/api/ava/decisions":
                # Owner-only audit ledger: every AVA change request,
                # applied / refused / failed / pending-human.
                APP._require_owner(self._token())
                return self._send(200, {"ok": True,
                                        "decisions": AUTHORITY.decisions()})
            if path == "/api/owner/problems":
                # Owner-only problems list: every problem AVA
                # detected, when it happened, and its status — plus
                # the texts to John (held for the digest, sent, or
                # queued because Twilio is not configured yet).
                # A non-owner gets the same refusal as any other
                # owner-only route: nothing about problems leaks.
                APP._require_owner(self._token())
                return self._send(200, {"ok": True,
                                        "problems": AUTHORITY.problems(),
                                        "sms_pending": SMS.list_pending(),
                                        "sms_notifications": AUTHORITY.notifications(),
                                        "twilio_configured": twilio_configured()})
            if path == "/api/owner/bct":
                return self._send(200, APP.bct_status(self._token()))
            if path == "/api/owner/bct/verify":
                # Owner-only verdict: recompute every chain head from
                # the live order states (never trust a stored head on
                # its own), count rejections, and — when Supabase is
                # live — re-verify the durable evidence chain too.
                # all_verified is True only when every chained order
                # verifies and there are no rejections; an order with
                # no chain yet is "unchained", not a failure.
                status = APP.bct_status(self._token())
                orders = status["orders"]
                chained = [o for o in orders if o["has_chain"]]
                evidence = None
                if STORE.enabled:
                    try:
                        evidence = STORE.verify_evidence_chain()
                    except SupabaseError:
                        evidence = False
                return self._send(200, {
                    "ok": True, "store": STORE_MODE,
                    "all_verified": (all(o["verified"] for o in chained)
                                     and not status["rejections"]),
                    "orders_checked": len(orders),
                    "chained": len(chained),
                    "unchained": len(orders) - len(chained),
                    "unverified": [o["order_id"] for o in chained
                                   if not o["verified"]],
                    "rejections": status["rejections"],
                    "evidence_chain_valid": evidence,
                    "note": ("Evidence ledger: " +
                             ("chain valid" if evidence is True else
                              "CHAIN INVALID — investigate" if evidence is False else
                              "in-memory, nothing to verify"))})
            if path == "/api/owner/eleven-vt":
                APP._require_owner(self._token())
                return self._send(200, {
                    "rates": ELEVEN_VT_RATES,
                    "tier_discounts": {t: {"pct": d["pct"], "code": d["code"]}
                                       for t, d in TIER_DISCOUNTS.items()},
                    "note": "11VT rates are the owner's reference rates. "
                            "This store's own durable ledger uses the "
                            "Brick 1 10-bucket allocation "
                            "(supabase_store.py), not 11VT — the two "
                            "are never mixed."})
            if path == "/api/store/verify":
                APP._require_owner(self._token())
                if STORE.enabled:
                    try:
                        valid = STORE.verify_evidence_chain()
                    except SupabaseError as e:
                        raise JGAError("Supabase verify failed: " + str(e))
                    return self._send(200, {"ok": True, "store": STORE_MODE,
                                            "evidence_chain_valid": valid})
                return self._send(200, {"ok": True, "store": STORE_MODE,
                                        "evidence_chain_valid": None,
                                        "note": "Supabase is not configured — running in-memory; nothing to verify"})
            if path == "/api/public":
                return self._send(200, APP.public_catalog())
            if path == "/api/stripe/links":
                return self._send(200, APP.stripe_links())
            if path == "/api/orders":
                return self._send(200, APP.list_orders(self._token()))
            if path.startswith("/api/orders/"):
                oid = path.split("/")[3]
                return self._send(200, APP.get_order(self._token(), oid))
            return self._send(404, {"error": "unknown route"})
        except JGAError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": type(e).__name__ + ": " + str(e)})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._body()
        except BodyError as e:
            return self._send(e.args[0], {"error": e.args[1]})
        tok = self._token()
        try:
            if path == "/api/outbox/sync":
                return self._send(200, self._outbox_sync(tok, body))
            if path == "/api/ava/changes":
                # Owner-only: AVA's governed change requests. AVA
                # authenticates as owner (she holds the owner
                # credential as fallback operator). The authority
                # module decides applied / refused / failed /
                # pending-human and records every request; this
                # handler never applies anything on its own.
                APP._require_owner(tok)
                payload = dict(body.get("payload") or {})
                payload.setdefault("order_id", body.get("target"))
                rec = AUTHORITY.request_change(
                    body.get("kind"), body.get("target"), payload, token=tok)
                if rec.get("status") == "failed":
                    # An AVA change that FAILED (not refused — refused
                    # is governance working) blocks work: it is a
                    # problem for the owner, listed + texted.
                    AUTHORITY.report_problem(
                        "action", body.get("kind") or "",
                        "AVA could not carry out %r: %s"
                        % (body.get("kind"), rec.get("reason") or ""),
                        detail="target: %s" % (body.get("target") or "",))
                return self._send(200, {"ok": True, "decision": rec})
            if path == "/api/ava/chat":
                # Public: no sign-in. AVA answers questions from the
                # public catalog; action demands are refused + recorded
                # as Decision Records. Never leaks owner-only data.
                try:
                    return self._send(200, _ava_chat_answer(
                        body.get("message")))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/owner/digest/send":
                # Owner-only: send the held routine texts to John as
                # ONE combined text now. Nothing pending -> says so.
                APP._require_owner(tok)
                return self._send(200, {"ok": True, **SMS.send_digest()})
            if path.startswith("/api/owner/problems/") and path.endswith("/resolve"):
                # Owner-only: mark a problem fixed — ONLY on a
                # verified check (verified=true + what was checked).
                # Anything else is refused and the problem stays open.
                APP._require_owner(tok)
                pid = path.split("/")[4]
                rec = AUTHORITY.resolve_problem(
                    pid, bool(body.get("verified")),
                    body.get("verification") or body.get("note"))
                if rec["status"] in ("refused", "failed"):
                    return self._send(400, {"error": rec["reason"],
                                            "decision": rec})
                return self._send(200, {"ok": True, "decision": rec})
            if path.startswith("/api/owner/problems/") and path.endswith("/approve-message"):
                # Owner-only: approve a customer message AVA queued
                # about a problem. The app never sends it — the
                # owner sends it through their own channel.
                APP._require_owner(tok)
                pid = path.split("/")[4]
                rec = AUTHORITY.approve_customer_message(pid)
                if rec["status"] == "failed":
                    return self._send(400, {"error": rec["reason"],
                                            "decision": rec})
                return self._send(200, {"ok": True, "decision": rec})
            if path == "/api/setup-owner":
                bootstrap = os.environ.get("JGA_OWNER_SETUP_TOKEN", "")
                supplied = body.get("setup_token", "")
                if not bootstrap:
                    return self._send(503, {"error": "owner bootstrap is disabled; configure JGA_OWNER_SETUP_TOKEN"})
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied, bootstrap):
                    return self._send(403, {"error": "invalid owner bootstrap credential"})
                APP.create_owner(body["password"])
                return self._send(200, {"ok": True})
            if path == "/api/login-owner":
                return self._send(200, {"token": APP.login_owner(body["password"]),
                                        "principal": "owner"})
            if path == "/api/logout":
                APP.logout(tok)
                return self._send(200, {"ok": True})
            if path == "/api/clients":
                key = self._idem_key()
                hit = self._replay_get("client.signup", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                try:
                    # Trim stray spaces; emails are case-insensitive.
                    result = APP.create_client((body["name"] or "").strip(),
                                               (body["email"] or "").strip(),
                                               body["password"])
                except JGAError as e:
                    if "already exists" in str(e):
                        raise JGAError(str(e) + " — sign in below instead "
                                       "of creating a second account")
                    raise
                self._replay_put("client.signup", tok, key, result)
                return self._send(200, result)
            if path == "/api/login-client":
                token, cid = APP.login_client((body["email"] or "").strip(), body["password"])
                return self._send(200, {"token": token, "principal": cid})
            if path == "/api/vistaprint/quote":
                return self._send(200, vistaprint_quote(
                    _parse_cents(body["vistaprint_cost_cents"], "Vistaprint cost"),
                    _parse_cents(body["delivery_cents"], "delivery")))
            if path == "/api/orders":
                key = self._idem_key()
                hit = self._replay_get("order.create", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                try:
                    result = APP.create_order(
                        tok, package_id=body.get("package_id"),
                        service_id=body.get("service_id"),
                        brief=body.get("brief", ""),
                        print_product_id=body.get("print_product_id"),
                        discount_code=(body.get("discount_code") or "").strip() or None)
                except JGAError as e:
                    if "unknown discount code" in str(e):
                        raise JGAError(str(e) + " — check the code and try "
                                       "again, or leave it blank for full price")
                    raise
                self._replay_put("order.create", tok, key, result)
                return self._send(200, result)
            if path.startswith("/api/orders/") and path.endswith("/vistaprint-quote"):
                oid = path.split("/")[3]
                return self._send(200, APP.set_print_quote(
                    tok, oid, _parse_cents(body["vistaprint_cost_cents"], "Vistaprint cost"),
                    _parse_cents(body["delivery_cents"], "delivery")))
            if path.startswith("/api/orders/") and path.endswith("/approve-proof"):
                oid = path.split("/")[3]
                return self._send(200, APP.approve_proof(tok, oid))
            if path.startswith("/api/orders/") and path.endswith("/state"):
                oid = path.split("/")[3]
                return self._send(200, APP.set_order_state(tok, oid, body["state"]))
            if path.startswith("/api/orders/") and path.endswith("/record-payment"):
                oid = path.split("/")[3]
                # Only the owner records payments, and only for an
                # order that exists. Check both BEFORE the problem
                # reporter below: an anonymous or client caller, or a
                # made-up order id, is refused plainly and never
                # becomes an urgent "payment problem" (which texts
                # John at once and is kept forever).
                APP._require_owner(tok)
                if oid not in APP.orders:
                    raise JGAError("no such order")
                key = self._idem_key()
                hit = self._replay_get("payment.record", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                try:
                    expected = APP.expected_payment_amount(tok, oid, body["kind"])
                    verified = verify_stripe_payment(body["stripe_object_id"], expected, oid)
                    result = APP.record_payment(
                        tok, oid, body["stripe_object_id"],
                        _parse_cents(body["amount_cents"], "amount"), body["kind"],
                        verified_payment=verified)
                except Exception as e:
                    # A payment that cannot be recorded blocks the
                    # order: it is a problem for the owner, listed
                    # + texted — not just an error the clicker saw.
                    AUTHORITY.report_problem(
                        "payment", oid,
                        "A payment for order %s could not be recorded — "
                        "the order is still waiting on it" % (oid,),
                        detail=str(e))
                    raise
                self._replay_put("payment.record", tok, key, result)
                return self._send(200, result)
            return self._send(404, {"error": "unknown route"})
        except (JGAError, KeyError, ValueError, TypeError) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": type(e).__name__ + ": " + str(e)})


def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    a = p.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Jay's Graphic Arts v{VERSION} running at http://{a.host}:{a.port}/  (Ctrl-C stops it)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
