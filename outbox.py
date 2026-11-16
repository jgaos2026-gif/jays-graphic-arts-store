"""Offline action outbox — Jay's Graphic Arts (v1.2).

The rule John set 2026-11-16: EVERYTHING must still work when he has
no more mobile data — not just the public pages. This module is the
server-side half of that promise, and the browser half lives in
frontend/outbox.js (same rules, same kind names, same boundary).

How it works
------------
* The browser queues an action it could not send (localStorage) with a
  client-generated idempotency key, shows it as PENDING, and replays
  the queue to POST /api/outbox/sync when connectivity returns
  (``online`` event + next load). Nothing is ever silently dropped:
  a sync result is ``synced``, ``failed`` (kept in the queue, error
  shown, retryable) or ``needs-review`` (kept in the queue for the
  owner to decide — never auto-retried).
* The server keeps a replay cache keyed by (token, idempotency key).
  Replaying a key returns the original result with
  ``idempotent_replay: true`` and applies NOTHING twice. The same
  protection covers direct POSTs that carry an ``Idempotency-Key``
  header (orders, client signup, payment recording).
* Money is special. A payment attempt made offline is queued as
  PENDING — never claimed as paid. ``payment.record`` is NEVER
  auto-retried by the sync endpoint: if its key is in the replay
  cache the original result is returned (the payment was already
  recorded once); if the key is unknown the item goes to
  ``needs-review`` so the owner checks Stripe / the ledger first,
  because the payment may already exist under a different key.
  The same fail-closed rule already in record_payment (mode check,
  exact amount, one deposit / one balance / one full payment) still
  applies on every attempt.

Honest boundary — what genuinely cannot work offline
-----------------------------------------------------
* A hosted web app cannot load at all on a FIRST-EVER visit with zero
  network. The outbox only helps after a first visit populated the
  cache (service worker) and the queue (localStorage).
* Payments / Stripe can never complete offline. A payment attempt
  offline is queued as pending, never paid, and only becomes real
  when Stripe confirms it after reconnect.
* Anything needing live Supabase / Stripe confirmation is queued,
  not completed. Sign-in itself needs a connection the first time
  (there is no cached session to trust blindly).
* Queued data lives in this browser's localStorage (v1). Clearing
  browser data, or switching phones, loses the queue — the server
  never sees an action that was never synced. A packaged phone app
  must move tokens AND the queue to platform secure storage.

Standing rules preserved: project packages 35% deposit, balance
before final clean files; monthly packages first month half off,
then the regular monthly price (no free first month anywhere),
clean files only after final payment + proof approval, artist
tier discounts (Starter 30% / Pro 40% / Full Label 50%),
hidden owner route unchanged, owner's-room
secrecy (no owner data on the public side — the outbox list never
shows another client's actions).
"""

import time
import uuid

# The boundary, in one place, so the policy endpoint, the frontend
# and the README all say the same thing.
OFFLINE_BOUNDARY = (
    "A hosted web app cannot load at all on a first-ever visit with "
    "zero network. Payments/Stripe can never complete offline: a "
    "payment attempt offline is queued as pending, never claimed as "
    "paid. Anything needing live Supabase/Stripe confirmation is "
    "queued, not completed. A queued action is only real once the "
    "server confirms it after reconnect."
)

# kind -> {auto_retry, is_payment, label, review_reason}
# auto_retry True means the server may safely apply the action from
# the sync endpoint (the replay cache makes a second delivery a
# no-op). False means the sync endpoint flags it needs-review instead
# of applying it blindly.
KINDS = {
    "order.create": {
        "auto_retry": True, "is_payment": False,
        "label": "Place order",
        "note": "Replay-protected by idempotency key; a second delivery returns the original order."},
    "order.approve-proof": {
        "auto_retry": True, "is_payment": False,
        "label": "Approve proof",
        "note": "Replay-protected by idempotency key."},
    "order.state": {
        "auto_retry": True, "is_payment": False,
        "label": "Change order state (owner)",
        "note": "Replay-protected by idempotency key. A state change that no longer applies (order already moved on) fails loudly instead of being forced."},
    "client.signup": {
        "auto_retry": True, "is_payment": False,
        "label": "Create client account",
        "note": "Replay-protected by idempotency key. The queued item holds the chosen password until it syncs, then it is dropped from the queue."},
    "payment.record": {
        "auto_retry": False, "is_payment": True,
        "label": "Record a cleared Stripe payment (owner)",
        "note": "PENDING — never paid until Stripe/the ledger confirms it. Never auto-retried: an unknown key goes to owner review, because the payment may already be recorded.",
        "review_reason": "A payment must never be auto-retried. Check Stripe and the order's payment list first — this payment may already be recorded."},
}


def new_idempotency_key():
    """A fresh client-generated key (uuid4 hex). One key per action."""
    return uuid.uuid4().hex


def classify(kind):
    """Sync policy for a kind. Unknown kinds are never auto-retried."""
    k = KINDS.get(kind)
    if k is None:
        return {"auto_retry": False, "is_payment": False,
                "label": kind or "unknown action",
                "note": "Unknown action kind — flagged for owner review, never auto-applied.",
                "review_reason": "Unknown action kind %r — the owner must decide what it is before it is applied." % (kind,)}
    return dict(k)


def is_payment_kind(kind):
    return bool(classify(kind).get("is_payment"))


def stale_mark(data, cached_at=None):
    """Wrap last-known data so no UI can show it as fresh.

    Returns {"stale": True, "cached_at": <ISO timestamp>, "data": ...}.
    Callers must render the STALE label and the timestamp."""
    return {"stale": True,
            "cached_at": cached_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "data": data}


class Outbox:
    """Server-side mirror of the browser queue (in-memory, v1).

    The browser owns the durable queue (localStorage); this class is
    what the sync endpoint uses to decide, per item, whether to
    apply, replay, fail, or flag for review — and what the tests
    exercise. One entry per idempotency key: enqueueing the same key
    twice returns the original entry and creates nothing new."""

    def __init__(self):
        self._items = {}

    def enqueue(self, item):
        key = (item or {}).get("idempotency_key") or new_idempotency_key()
        if key in self._items:
            return self._items[key], False
        entry = {"idempotency_key": key,
                 "kind": (item or {}).get("kind", ""),
                 "path": (item or {}).get("path", ""),
                 "body": (item or {}).get("body") or {},
                 "status": "pending",
                 "attempts": 0,
                 "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "last_error": None,
                 "result": None}
        self._items[key] = entry
        return entry, True

    def pending(self):
        # Outstanding = still owed an outcome: pending, failed, and
        # needs-review items are all kept visible, never dropped.
        return [i for i in self._items.values()
                if i["status"] in ("pending", "failed", "needs-review")]

    def get(self, key):
        return self._items.get(key)

    def mark_synced(self, key, result=None):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "synced"
        item["result"] = result
        return item

    def mark_failed(self, key, error):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "failed"
        item["attempts"] += 1
        item["last_error"] = str(error)
        return item

    def mark_needs_review(self, key, reason):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "needs-review"
        item["attempts"] += 1
        item["last_error"] = str(reason)
        return item

    def public_list(self):
        """Queue as the UI shows it: status and labels only. Bodies
        are never listed (a signup body holds a password) — the UI
        shows kind + status + error, never the payload."""
        return [{"idempotency_key": i["idempotency_key"][:12] + "…",
                 "kind": i["kind"],
                 "label": classify(i["kind"])["label"],
                 "status": i["status"],
                 "created_at": i["created_at"],
                 "last_error": i["last_error"]}
                for i in self._items.values()]
