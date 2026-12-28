# Jay's Graphic Arts — Render app, v1.2

A real, runnable storefront, not a mockup. Python stdlib only — no pip installs.
Same pattern as the Talent Agent Plus render package: free plan, Python 3,
`python3 server.py --host 0.0.0.0 --port $PORT`, health check `/`.

## Run it

```bash
python3 server.py --port 8080
# open http://127.0.0.1:8080/
```

First run: configure `JGA_OWNER_SETUP_TOKEN` in the Render environment
with a high-entropy one-time bootstrap secret. Enter it with an owner
password (8+ characters) on the owner console (see "Owner console"
below), then sign in as owner. Owner bootstrap is disabled if the
token is absent. Clients create their own account on the Account tab.
The app starts empty — no demo clients or orders.

## Stripe — live mode (v1.1)

Mode follows the environment, read at request time — no restart needed
after a key change, no key value ever in any response:

- `STRIPE_SECRET_KEY` starting with `sk_live_` → **live** (real money).
  `sk_test_` → **test**. Unset → **not_configured**: Stripe is shown
  unavailable, no payment links are served, and no payment can be
  recorded. `/api/health` reports the mode string only.
- Live payment links come from **`STRIPE_LIVE_LINKS`** — one JSON object,
  package id → full / deposit / balance live `buy.stripe.com` links.
  Create each link in the Stripe Dashboard (live mode) first. A live
  package with no live link shows that link as `"not_configured"` —
  **a test link is never served while in live mode**. Test-mode links
  are the hardcoded sandbox links, unchanged.
- `record_payment` verifies server-side: the owner records a cleared
  payment by PaymentIntent id; the server retrieves that PaymentIntent
  from Stripe and verifies it is succeeded, USD, the exact expected
  amount, bound to the order by `metadata[order_id]`, and in the mode
  matching the configured key (live key = live payments only, test
  key = test only). A PaymentIntent already recorded on any order is
  refused (cross-order replay). With no key configured nothing is
  recorded.
- `STRIPE_PUBLISHABLE_KEY` is read too; health reports whether it is
  set and whether its mode matches the secret key.
- Social Design and Design Subscription have NO Stripe price yet —
  they are ordered in-app and billed by the owner from the Stripe
  Dashboard (invoice / payment link). The app says so plainly
  wherever they appear.

## Owner console (v1.1) — hidden route, no public link

There is NO owner login on any public page. The owner console lives
only at the unguessable path **`/jga-owner-7f3k9q2x`** — no link to it
from `/`, any public page, or any API response, and
`/frontend/owner.html` returns 404 by filename. The path is obscurity
on top of auth, not a replacement: the owner password still gates
everything, and first-time setup also needs the `JGA_OWNER_SETUP_TOKEN`
bootstrap secret. It has order management, cleared-payment recording
(verified server-side against Stripe), the BCT Prove-it panel
(`/api/owner/bct`: per-order chain head vs. expected state hash),
and the 11VT reference rates (`/api/owner/eleven-vt`).

## Offline resilience (v1.1) + offline outbox (v1.2)

`frontend/sw.js`: app shell cache-first, public catalog
stale-while-revalidate, everything else network-only (no POST, order,
auth, or owner data is ever cached). Public pages load after a first
visit when the network is down; the owner console shows its last
saved orders, clearly marked STALE with a timestamp, and never
pretends they are fresh. Limits: a first-ever visit with no
connection cannot load; cached catalog can be stale until the
background refresh lands; nothing takes payments offline.

**Outbox (v1.2) — everything still works with no data, not just the
public pages.** When an action cannot reach the server it is queued
in the browser (localStorage) with an idempotency key, shown as
PENDING with a count + list on both the public and owner sides, and
replayed automatically to `POST /api/outbox/sync` when connectivity
returns (`online` event + next load). Queued: place an order, create
a client account, approve a proof, owner order-state changes. A
payment attempt offline queues as PENDING — never claimed as paid —
and `payment.record` is never auto-retried: an unknown key goes to
owner review. The server keeps a replay cache keyed by (token,
outbox kind, key), shared by direct POSTs carrying an
`Idempotency-Key` header and by the sync endpoint, so a lost
response can never double-apply an order or a payment. `GET
/api/outbox/policy` states the honest boundary: a first-ever visit
with zero network cannot load at all; payments/Stripe can never
complete offline; anything needing live Supabase/Stripe confirmation
is queued, not completed. Core public flows render from cache; owner
pages render last-known data marked STALE with a timestamp.

## What it does, with the real rules (v1.2)

Storefront (public, no sign-in): services, packages, print products,
process, terms. Ordering: package, service, or Vistaprint print order
with the client's brief. Order flow: REQUESTED → IN_DESIGN → PROOF_SENT
→ client approves → PROOF_APPROVED → DELIVERED. Clean files release
only after final payment is cleared AND the client approves the proof.
Owner BCT: the Prove-it panel (`/api/owner/bct`) plus the verdict
endpoint (`GET /api/owner/bct/verify`, owner-only) — every chain head
recomputed from the live order states, an ALL VERIFIED / INVESTIGATE
verdict, and the Supabase evidence-chain result when a durable store
is live. BCT proof lives only on the owner's side, never on the
public side.

Packages: Quick Creative Help $75, Logo Launch $350, Business Brand $750,
Brand & Social Launch $1,250, Social Design $299/mo, Design Subscription
$499/mo. Terms: project packages 35% to start, balance before final clean
files; monthly packages first month half off ($149.50 Social Design,
$249.50 Design Subscription), then the regular monthly price.

Vistaprint print pricing: final = (Vistaprint cost × 1.20 + delivery at
cost) × 1.05, full breakdown shown on every print order. Delivery is
never marked up. Example the tests check: $50.00 + $8.00 delivery →
$60.00 + $8.00 = $68.00 × 1.05 = $71.40.

Artist tier discounts (Talent Agent Plus tiers, by code at order time):
Starter 30% off (ARTIST30), Pro 40% off (ARTIST40), Full Label 50% off
(ARTIST50). The discount applies to package/service prices; the 35%
deposit is then 35% of the discounted price. For monthly packages the
discount applies to the regular monthly price first, then the first
month is half of the discounted price. No free first month anywhere —
the first month is half off instead. 11VT rates (V1 15%, V2 7.5%, V3 3.5%, V4 5%, V5 2%,
V6 15%, V7 12%, V8 20%, V9 10%, V10 8%, V11 2%) are the owner's
reference rates; this store's own ledger uses the Brick 1 10-bucket
allocation, not 11VT.

Brief by prompt or upload: a client types a brief and/or attaches a
file. The file itself is NOT stored by the app in v1 — its name is
recorded on the order and the client is told to send the original to
the owner with the order number. Real file upload/storage is still
to be decided (see Limits).

Privacy: a signed-in client sees only their own orders. The owner sees
all orders. Signed-out visitors see only the public catalog. There is no owner's
room in this store.

## AVA universal braid (v1.2) — shared memory + governed changes

This app's AVA instance connects to the ONE shared AVA memory (Nov 5
unification): one identity `ava`, one hash-chained memory every
instance reads and writes, she lives in the Stitch.
`supabase/migrations/001_ava_unified.sql` is the migration for the
shared `ava` schema in the jga-apps Supabase project — **applied
live** (001 on 2026-11-05; 002+003 on 2026-11-16 ~06:00 and
verified, chain checks on append and recall, 5 entries, verify ok;
004 adding the `ava-sovereign` writer applied ~06:45). The live
chain holds 5 entries as of the 2026-11-16 morning check — re-check
live before quoting a count.
`ava_braid.py` is the client: canonical hash (one formula, Python and
SQL identical), six-layer gate on every write, Supabase-first then
verbatim local mirror, sync that stops on divergence instead of
repairing it. `ava_authority.py` is AVA's governed change power.

**Connection state — honest:** `GET /api/health` reports
`"ava_braid": "blocked" | "pending" | "connected"` and the public
identity fingerprint. In this workspace the state is **blocked** —
no service-role key here. On Render the env is present and the live
state is **connected** — both apps report the same identity
fingerprint (`104d8a7c…9500`). A live write→recall across apps is
still pending — it needs the owner password (John's step); it is
NOT claimed here.

**What AVA may do (owner-only endpoints, `GET /api/ava/status`,
`POST /api/ava/changes`, `GET /api/ava/decisions`):** `memory.write`
(write to the shared chain), `order.state` (IN_DESIGN or PROOF_SENT
only), `content.fix` (recorded as pending-human — copy lives in
files, AVA never rewrites them at runtime). Every request becomes a
Decision Record (applied / refused / failed / pending-human),
mirrored to the shared chain as a GOVERNANCE entry when reachable.

**What AVA may NEVER do — coded refusals, the refusal itself
recorded:** move money, record a payment, change any price/tier/
discount, sign anything, release clean files / deliverables, cancel
an order, edit code/files/config at runtime, or touch
the owner's room. "When you can't" means AVA is the fallback
operator when Rumi is unavailable or lacks the access — NOT a
bypass around John's approval.

## Tests

```bash
~/workspace/venv-pytest/bin/pytest -q
```

233 tests, all passing on 2026-12-17 (Linux, Python 3.12; run with HTTP(S)_PROXY unset — the server tests talk to 127.0.0.1). The earlier "235" count did not match the suite: the unchanged suite has 228 tests, plus 5 hardening regression tests. Covers: health + public catalog,
the real Stripe links verbatim, the Vistaprint $50/$8 = $71.40 example,
the full order journey (order → design → proof → approve → deposit →
balance → deliver), negatives (unauthenticated order refused, second
client cannot see the first client's orders, deliver before proof
approval refused, deliver before full payment refused, wrong-amount
payment refused, payment without a Stripe id refused), a print order
priced by the Vistaprint formula, plus the v1.1 live-mode suite
(`tests/test_stripe_live.py`): health mode detection per env,
link selection per mode (live-missing → `"not_configured"`, never a
test link in live mode), the record_payment accept/reject matrix,
discount codes, the BCT Prove-it panel, and the hidden owner route
(public page carries no owner link; `owner.html` 404s by filename),
plus the v1.2 suites (`tests/test_outbox.py`: queue while offline,
sync on reconnect, no double-apply, stale marking, payment-attempt
offline is pending-not-paid; `tests/test_upgrade.py`: canonical
package prices, 35% deposit, discounts, Stripe mode follows the
environment, Supabase unconfigured fallback, the BCT verdict
endpoint incl. tampered-head detection, public page prices with no
owner route or BCT content), plus the v1.2 braid suite
(`tests/test_ava_braid.py`: canonical hash byte-for-byte against
hand-written JSON, six-layer gate refusals per layer, write→recall
through a fake shared chain, duplicate refusal, sync stopping on
divergence, connection states, authority allow-list and every
refusal kind, owner-only `/api/ava/*` endpoints, AVA order.state
applied end-to-end).

Security regression tests (`tests/test_hardening_2026_12_17.py`, all 5 fail on 3c510b2 and pass after the fix): a client's order brief containing markup is escaped in the owner console (rendered with the real `orderCard()` in node), an anonymous or client `record-payment` call creates no owner problem, negative / non-numeric / oversized `Content-Length` is refused with 400/413 before reading, and `GET /frontend/` is a 404 instead of a 500 with a filesystem path.

## Limits — read before a real client uses it

- Single-process, in-memory v1. Restarting the server clears all
  clients, orders, and sessions. A public multi-user release needs a
  real database with transactions first.
- Tokens live in browser localStorage in v1. A packaged phone app
  must move them to platform secure storage.
- This is NOT an APK/AAB and is NOT on the Play Store. The Play Store
  step is packaging this web app (Capacitor/Android Studio) plus
  John's Google Play developer account.
- Stripe mode follows `STRIPE_SECRET_KEY` in the environment (live
  for `sk_live_`, test for `sk_test_`, not configured when unset) —
  see the "Stripe — live mode" section above. No real charge has
  cleared end-to-end yet: that is proven only by a real payment
  after deploy, not by these tests. Do not call the app
  "live-proven" until then.
- No live Vistaprint API order is placed by the app: the owner enters
  the Vistaprint cost and delivery from the Vistaprint quote, the app
  prices it, and fulfillment runs through Vistaprint.
- Brief file uploads are filename-only in v1 (see above) — no file
  storage, no virus/size handling. Real upload/storage needs John's
  decision (Supabase Storage vs. email-to-owner vs. something else).
- The public pages use typographic "sample" presentation, not real
  portfolio photos — no portfolio images exist in this repo. John
  supplying real work photos is still open.
- Nothing in this package links out to any app-builder service.
- Not tested: login rate limiting / lockout (there is none), account-enumeration-safe login errors (errors differ for unknown email vs wrong password), and behavior under real concurrent load.
