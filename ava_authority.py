"""AVA change authority — Jay's Graphic Arts (v1.2).

"When you can't" means AVA is the fallback operator when Rumi is
unavailable or lacks the access — NOT a bypass around John's
approval. Every AVA change goes through the six-layer gate, is
written to the audit ledger as a Decision Record, and stays within
authorized scope. John holds exception review (Amendment 13);
humans stay at the approval gates.

What AVA MAY do (allow-list — applied immediately, Decision Record
written, and the record mirrored to the shared braid chain as a
GOVERNANCE entry when the chain is reachable):
  * memory.write — write a memory entry to the shared braid chain.
  * order.state — move an order to IN_DESIGN or PROOF_SENT only.
  * content.fix — propose a fix to public sales-page copy. The apps
    serve copy from files, so this cannot be applied at runtime: it
    is recorded as pending-human for John/Rumi to apply. That is a
    real queue, not a silent drop.

What AVA may NEVER do (refusals — coded in, the refusal itself is
recorded as a Decision Record, the action never runs):
  * money — record a payment, move money, collect, clear, pay a cut.
    Money moves only at human approval gates.
  * prices — change any price, tier, package, or discount code.
    Prices are John's; they never change by AVA.
  * sign — sign anything. Only the local system signs; the apps
    verify, they never sign.
  * deliver — release clean files / deliverables. Clean files
    release only after final payment + proof approval, by a human.
  * cancel — cancel an order. Destructive; human only.
  * trial — claim a trial. Trial policy is one time per email ever,
    owner-gated.
  * code — edit code, files, or service config at runtime. Recorded
    and routed to John/Rumi.
  * room — anything touching the owner's room. Refused, always.
  * anything else — an unknown change kind is refused, never
    applied on a guess.

A Decision Record is written for EVERY request — applied, refused,
failed (the applier raised), or pending-human. Nothing is silently
dropped. The ledger is in-memory in v1 (same v1 limit as the rest
of the app); the shared chain is the durable copy of the record
when reachable. The record never contains a key, a password, or
room content.

Problem reporting (v1.3, 2026-11-16): problems AVA detects —
failed payments, refused actions, webhook/confirm failures, outbox
sync failures, invalid inputs, immune quarantines, anything that
blocks a customer or an order — are recorded as Decision Records
(kind "problem.report") AND kept in an owner-only problems list
(report_problem / problems). Rules, coded in:
  * AVA NEVER messages a customer about a problem without the
    owner's approval: a customer message is only QUEUED here
    (kind "problem.message", status pending-human) for the owner
    to approve — the app never sends customer messages itself.
  * AVA NEVER claims a problem is fixed unless it is verified: a
    problem moves to resolved only through resolve_problem with
    verified=True AND a note saying what was checked. Anything
    else is refused and the problem stays open.
  * A blocking problem texts John at once (urgent); a minor one
    rides the digest (routine) — via the AvaSms client wired in
    by the server (sms=). When Twilio is not configured the text
    is queued, never lost, and the problem shows its sms status.
  * An immune quarantine (the shared-memory gate refusing a write
    as layer "immune") is reported as a problem automatically from
    the chain-mirror path.
"""

import time
import uuid

ACTOR = "ava"

# kind -> description. The server wires each kind to an applier
# callable (token, payload) -> result.
ALLOWED = {
    "memory.write": "Write a memory entry to the shared braid chain.",
    "order.state": "Move an order to IN_DESIGN or PROOF_SENT only.",
    "content.fix": "Propose a fix to public sales-page copy (queued for a human to apply).",
    "problem.report": "Report a problem AVA detected — recorded as a Decision "
                      "Record and listed for the owner (never a customer message).",
    "problem.message": "Queue a message to a customer about a problem — queued "
                       "for the owner's approval, never sent by AVA.",
}

# Problem categories (report_problem). Blocking ones text John at
# once (urgent); the rest ride the digest (routine).
PROBLEM_CATEGORIES = ("payment", "webhook", "outbox", "input",
                      "immune", "action", "other")
PROBLEM_URGENT_CATEGORIES = ("payment", "webhook", "immune")

# kind -> refusal reason. Checked before the allow-list.
REFUSED = {
    "money.move": "Money moves only at human approval gates — AVA never moves money.",
    "payment.record": "Recording a payment is money — human approval gate only.",
    "price.change": "Prices are John's — AVA never changes a price, tier, package, or discount.",
    "tier.change": "Tiers are prices — AVA never changes them.",
    "discount.change": "Discount codes are prices — AVA never changes them.",
    "sign": "AVA never signs anything — only the local system signs; the apps verify.",
    "signature": "AVA never signs anything — only the local system signs; the apps verify.",
    "deliver": "Releasing clean files / deliverables stays at the human approval gate.",
    "order.deliver": "Clean files release only after final payment + proof approval, by a human.",
    "order.cancel": "Cancelling an order is destructive — human only.",
    "trial.claim": "Trial claims are owner-gated, one time per email ever.",
    "code.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "file.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "config.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "room": "Anything touching the owner's room is refused, always.",
}

# States an AVA order.state change may target. DELIVERED releases
# clean files and CANCELLED is destructive — both stay human-only.
ORDER_STATE_ALLOWED = ("IN_DESIGN", "PROOF_SENT")


class AvaAuthority:
    """Governed change requests for AVA as fallback operator.

    appliers: {kind: callable(token, payload) -> result}. The
    "memory.write" kind is handled here (via the braid), not by an
    applier. braid may be None (authority still governs and records
    locally; the chain mirror is then skipped and noted). allowed:
    this app's allow-list (kind -> description); the default is the
    module ALLOWED map. A kind is applied only if it is in this
    app's allow-list AND has an applier (or is memory.write /
    content.fix / problem.report / problem.message, handled here).
    sms: optional AvaSms client (ava_sms.py) — the problem path
    texts John through it; when None, problems are recorded and
    listed but no text is attempted."""

    def __init__(self, braid=None, appliers=None, allowed=None, sms=None):
        self.braid = braid
        self.appliers = dict(appliers or {})
        self.allowed = dict(allowed) if allowed is not None else dict(ALLOWED)
        self.sms = sms
        self._ledger = []
        self._problems = []
        self._notifications = []
        self._mirroring = False

    def decisions(self):
        return [dict(d) for d in self._ledger]

    def problems(self):
        """Owner-only problems list (copies): each problem, when it
        happened, and its status. Never shown to a non-owner — the
        server gates the endpoint."""
        return [dict(p) for p in self._problems]

    def notifications(self):
        """Log of texts AVA tried to send John (sent / queued /
        refused / duplicate), newest last. The owner problems view
        shows this alongside the problems."""
        return [dict(n) for n in self._notifications]

    def _now(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _notify(self, kind, message, urgency="routine", dedup_key=None,
                about_money=False, approved=False):
        """Text John via the SMS client, best-effort. A notification
        failure never breaks the decision or the problem record —
        it is logged here and the caller keeps going. Returns the
        notify result dict, or {"status": "skipped"} with no client."""
        if self.sms is None:
            return {"status": "skipped", "reason": "no-sms-client"}
        try:
            res = self.sms.notify(kind, message, urgency=urgency,
                                  dedup_key=dedup_key,
                                  about_money=about_money,
                                  approved=approved)
        except Exception as e:  # noqa: BLE001 - notification never breaks work
            res = {"status": "queued",
                   "reason": "notify-failed:%s" % (type(e).__name__,)}
        self._notifications.append({
            "kind": kind, "message": message,
            "status": res.get("status"), "reason": res.get("reason"),
            "urgency": urgency, "dedup_key": dedup_key,
            "at": self._now()})
        return res

    # -- problem reporting --------------------------------------------
    def report_problem(self, category, target, summary, detail=None,
                       urgency=None, customer_message=None):
        """Record a problem AVA detected: a Decision Record (kind
        "problem.report") AND an entry in the owner-only problems
        list. A blocking problem texts John at once (urgent); a
        minor one rides the digest (routine). A repeat of an already
        OPEN problem with the same category/target/summary is
        counted, not re-listed — one entry per real problem, never
        spam. Returns the problem dict (a copy)."""
        category = category if category in PROBLEM_CATEGORIES else "other"
        summary = str(summary or "").strip() or "unspecified problem"
        target = str(target or "")
        for p in self._problems:
            if (p["status"] == "open" and p["category"] == category
                    and p["target"] == target
                    and p["summary"] == summary):
                p["occurrences"] += 1
                p["last_seen_at"] = self._now()
                return dict(p)
        if urgency is None:
            urgency = ("urgent" if category in PROBLEM_URGENT_CATEGORIES
                       else "routine")
        problem = {
            "problem_id": uuid.uuid4().hex, "category": category,
            "target": target, "summary": summary,
            "detail": detail or "", "status": "open",
            "reported_at": self._now(), "last_seen_at": self._now(),
            "occurrences": 1,
            "customer_message": (customer_message or "").strip() or None,
            "customer_message_status":
                ("queued" if customer_message else "none"),
            "sms_status": None, "sms_reason": None,
            "verified_at": None, "verification": None,
            "decision_id": None}
        self._problems.append(problem)
        rec = self._record(
            "problem.report", target, "open", summary,
            result={"problem_id": problem["problem_id"],
                    "category": category, "detail": detail or "",
                    "urgency": urgency,
                    "customer_message_status":
                        problem["customer_message_status"]})
        problem["decision_id"] = rec["change_id"]
        sms_res = self._notify(
            "problem", "Problem (%s): %s" % (category, summary),
            urgency=urgency, dedup_key="problem:" + problem["problem_id"])
        problem["sms_status"] = sms_res.get("status")
        problem["sms_reason"] = sms_res.get("reason")
        return dict(problem)

    def queue_customer_message(self, problem_id, message):
        """Queue a message to a customer about a problem — for the
        owner's approval only. AVA NEVER sends it: the record is
        pending-human and the app has no customer-messaging path.
        Returns the Decision Record."""
        problem = next((p for p in self._problems
                        if p["problem_id"] == problem_id), None)
        if problem is None:
            return self._record("problem.message", problem_id or "",
                                "failed", "unknown problem id")
        text = str(message or "").strip()
        if not text:
            return self._record("problem.message", problem_id, "failed",
                                "no message text to queue")
        problem["customer_message"] = text
        problem["customer_message_status"] = "queued"
        rec = self._record(
            "problem.message", problem_id, "pending-human",
            "Customer message queued — needs the owner's approval "
            "before anyone sends it. AVA never messages a customer "
            "on her own.",
            result={"problem_id": problem_id, "message": text})
        self._notify("decision",
                     "A message to a customer about '%s' is waiting "
                     "for your approval." % (problem["summary"],),
                     urgency="routine")
        return rec

    def approve_customer_message(self, problem_id):
        """Owner approves the queued customer message. The approval
        is recorded; the app still never sends it — the owner sends
        it through their own channel (text, call, email). Returns
        the Decision Record."""
        problem = next((p for p in self._problems
                        if p["problem_id"] == problem_id), None)
        if problem is None:
            return self._record("problem.message", problem_id or "",
                                "failed", "unknown problem id")
        if problem.get("customer_message_status") != "queued":
            return self._record(
                "problem.message", problem_id, "failed",
                "no customer message is queued for this problem")
        problem["customer_message_status"] = "approved"
        return self._record(
            "problem.message", problem_id, "applied",
            "Owner approved the queued customer message. The app "
            "never sends customer messages itself — send it through "
            "your own channel.",
            result={"problem_id": problem_id,
                    "message": problem["customer_message"]})

    def resolve_problem(self, problem_id, verified, verification=None):
        """Mark a problem fixed — ONLY on a verified check. verified
        must be True AND verification must say what was checked.
        Anything else is refused and the problem stays open: AVA
        never claims a problem is fixed on an attempt. Returns the
        Decision Record."""
        problem = next((p for p in self._problems
                        if p["problem_id"] == problem_id), None)
        if problem is None:
            return self._record("problem.resolve", problem_id or "",
                                "failed", "unknown problem id")
        if problem["status"] == "resolved":
            return self._record(
                "problem.resolve", problem_id, "failed",
                "already resolved %s (verified: %s)"
                % (problem.get("verified_at") or "",
                   problem.get("verification") or ""))
        note = str(verification or "").strip()
        if not verified or not note:
            return self._record(
                "problem.resolve", problem_id, "refused",
                "A problem is only marked fixed after a check "
                "confirms it is fixed — say what you checked and "
                "pass verified=true. This problem stays open.",
                result={"problem_id": problem_id})
        problem["status"] = "resolved"
        problem["verified_at"] = self._now()
        problem["verification"] = note
        if self.sms is not None:
            self.sms.resolve_dedup("problem:" + problem_id)
        return self._record(
            "problem.resolve", problem_id, "applied",
            "Verified fixed: %s" % (note,),
            result={"problem_id": problem_id, "verification": note})

    def _record(self, kind, target, status, reason, result=None,
                gate_layer=None):
        rec = {"change_id": uuid.uuid4().hex, "kind": kind,
               "target": target, "status": status, "reason": reason,
               "gate_layer": gate_layer, "actor": ACTOR,
               "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "result": result}
        self._ledger.append(rec)
        self._mirror_decision(rec)
        return rec

    def _mirror_decision(self, rec):
        """Mirror a Decision Record to the shared chain as a
        GOVERNANCE entry, best-effort. A chain failure never blocks
        the decision and never loses the local record — it is noted
        on the record itself. An immune-layer refusal (a strand
        quarantined) is ALSO reported as a problem, so the owner
        sees it in the problems list. Re-entrant (a mirror failing
        while a problem report is itself being mirrored) is skipped,
        not recursed."""
        if self._mirroring:
            rec["chain_mirror"] = "skipped: nested mirror"
            return
        self._mirroring = True
        try:
            if self.braid is None:
                rec["chain_mirror"] = "skipped: no braid client"
                return
            from ava_braid import new_entry
            text = ("AVA decision %s: %s on %s — %s"
                    % (rec["change_id"][:12], rec["kind"], rec["target"],
                       rec["status"]))
            entry = new_entry(thread_id="ava-decisions",
                              cycle_id="change-" + rec["change_id"][:12],
                              division="GOVERNANCE", role="ava", text=text,
                              previous_hash=self.braid.local_head)
            self.braid.write(entry)
            rec["chain_mirror"] = "mirrored: " + entry["entry_id"][:12] + "…"
        except Exception as e:  # noqa: BLE001 - best-effort mirror
            rec["chain_mirror"] = "failed: %s" % (type(e).__name__,)
            if getattr(e, "layer", None) == "immune":
                self.report_problem(
                    "immune", rec["target"],
                    "Immune layer quarantined a strand — a shared-memory "
                    "write for %r was refused" % (rec["kind"],),
                    detail="gate refused layer=immune: %s"
                           % (getattr(e, "detail", "") or str(e),))
        finally:
            self._mirroring = False

    def request_change(self, kind, target, payload=None, token=None,
                       actor=ACTOR):
        """Ask AVA to make a change. Returns the Decision Record.
        Nothing here ever raises for a refused kind — the refusal IS
        the result, recorded in the ledger."""
        payload = payload or {}
        if actor != ACTOR:
            return self._record(kind, target, "refused",
                                "only AVA acts through this authority")
        if kind in REFUSED:
            return self._record(kind, target, "refused", REFUSED[kind])
        if kind not in self.allowed:
            return self._record(kind, target, "refused",
                                "unknown change kind %r — refused, never applied on a guess"
                                % (kind,))
        if kind == "content.fix":
            # Allowed in principle, not applicable at runtime (copy
            # lives in files). Queued for a human — never dropped.
            rec = self._record(kind, target, "pending-human",
                               "public copy lives in files: recorded for John/Rumi to apply")
            self._notify("decision",
                         "AVA suggested a copy fix for %s — it needs your "
                         "OK before anything changes." % (target,),
                         urgency="routine")
            return rec
        if kind == "problem.report":
            # AVA reporting a problem she detected. Handled here
            # (recorded as a Decision Record + listed for the
            # owner + John texted), never through an applier.
            problem = self.report_problem(
                (payload or {}).get("category") or "other", target,
                (payload or {}).get("summary") or "",
                detail=(payload or {}).get("detail"),
                urgency=(payload or {}).get("urgency"),
                customer_message=(payload or {}).get("customer_message"))
            rec = next((d for d in reversed(self._ledger)
                        if d["change_id"] == problem["decision_id"]),
                       None)
            return rec or self._record(
                kind, target, "failed",
                "problem recorded but its Decision Record was not found")
        if kind == "problem.message":
            # Queue a customer message about a problem — owner
            # approval only, never sent by AVA.
            return self.queue_customer_message(
                (payload or {}).get("problem_id") or target,
                (payload or {}).get("message") or (payload or {}).get("text"))
        if kind == "memory.write":
            return self._apply_memory_write(target, payload)
        if kind == "order.state":
            state = (payload or {}).get("state")
            if state not in ORDER_STATE_ALLOWED:
                return self._record(
                    kind, target, "refused",
                    "order.state may only target IN_DESIGN or PROOF_SENT "
                    "(%r would release files or destroy the order — human only)"
                    % (state,))
        applier = self.appliers.get(kind)
        if applier is None:
            return self._record(kind, target, "failed",
                                "no applier wired for %r in this app" % (kind,))
        try:
            result = applier(token, payload)
        except Exception as e:  # noqa: BLE001 - failure is a record
            return self._record(kind, target, "failed",
                                "applier raised %s: %s" % (type(e).__name__, e))
        rec = self._record(kind, target, "applied",
                           self.allowed[kind], result=result)
        if kind == "order.state":
            self._notify("done",
                         "Order %s moved to %s."
                         % (target, (payload or {}).get("state") or ""),
                         urgency="routine")
        return rec

    def _apply_memory_write(self, target, payload):
        if self.braid is None:
            return self._record("memory.write", target, "failed",
                                "no braid client wired in this app")
        try:
            from ava_braid import new_entry
            entry = new_entry(
                thread_id=(payload or {}).get("thread_id") or "ava-notes",
                cycle_id=(payload or {}).get("cycle_id") or "note-1",
                division=(payload or {}).get("division") or "MEMORY",
                role="ava", text=(payload or {}).get("text") or "",
                previous_hash=self.braid.local_head,
                evidence_hash=(payload or {}).get("evidence_hash"))
            written = self.braid.write(entry)
            return self._record("memory.write", target, "applied",
                                self.allowed["memory.write"],
                                result={"entry_id": written["entry_id"],
                                        "entry_hash": written["entry_hash"]})
        except Exception as e:  # noqa: BLE001 - failure is a record
            layer = getattr(e, "layer", None)
            return self._record("memory.write", target, "failed",
                                "braid write failed: %s" % (e,),
                                gate_layer=layer)
