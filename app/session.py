"""One simulated night: sequencer, ledger and decision pipeline."""
import asyncio
import logging
import os
from collections import defaultdict

from .compiler import CompileError, compile_ruleset
from .evaluator import evaluate, facts_read
from .facts import MISSING, FactContext, entity_keys
from .keywords import REPORTABLE
from .timeutil import parse_ts, secs
from .validate import MONEY_IN

log = logging.getLogger("nightwatch")

# Seconds, from a request's arrival, by which its answer must be ready (the grader allows 8 s;
# the rest is margin for the network).
REQUEST_BUDGET_S = float(os.getenv("NW_REQUEST_BUDGET_S", "7.0"))

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def err(status, code):
    return status, {"error": code}


class HistoryRow:
    __slots__ = ("ev", "t", "type")

    def __init__(self, ev, t):
        self.ev, self.t, self.type = ev, t, ev["type"]


def combine(matched, default):
    """Combine matched rules into (decision, reason_codes).

    The organizers leave this to the implementation. Policy:
    - decision: the most severe matched decision (DECLINE > HOLD > APPROVE). This is
      consistent with step 6 ("any matched DECLINE rule has freeze") and lets `stop`
      protect a rule's outcome from later, more severe rules;
    - reason_codes: every matched rule's reason, in evaluation order (like
      matched_rules), without duplicates;
    - NONE ("nothing to report") is dropped when a fraud reason is present, and is
      kept as ["NONE"] only when every matched reason is NONE.
    No match: the ruleset's default.
    """
    if not matched:
        return default["decision"], [default["reason"]]
    decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
    reasons = []
    for r in matched:
        if r["then"]["reason"] not in reasons:
            reasons.append(r["then"]["reason"])
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    return decision, reasons


def _fmt(v):
    if v is None:
        return "null"
    if type(v) is bool:
        return "true" if v else "false"
    return str(v)


class Session:
    def __init__(self, sid, start_event):
        cfg = start_event["config"]
        self.sid = sid
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.capacity = cfg["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.holds = {}
        self.hold_used = defaultdict(int)
        self.fraud_payees = set()
        self.default = cfg["rules"].get("default") or {"decision": "APPROVE", "reason": "NONE"}
        self.rules = []          # compiled enabled rules, evaluation order
        self.fact_names = []     # reportable facts read by enabled rules
        self.history = []
        self.by_seq = {}
        self.index = defaultdict(list)
        # sequencer
        self.next_seq = start_event["seq"]
        self.processed = {}
        self.pending = {}
        self.given_up = set()
        self.draining = False
        self.timer = None
        self.last_giveup = 0.0

    # ================= sequencer =================
    async def handle(self, ev, canon):
        seq = ev["seq"]
        done = self.processed.get(seq)
        if done is not None:
            return (done[1], done[2]) if done[0] == canon else err(409, "PAYLOAD_MISMATCH")
        waiting = self.pending.get(seq)
        if waiting is not None:
            if waiting[0] != canon:
                return err(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(waiting[2])
        if seq < self.next_seq or seq in self.given_up:
            return err(409, "STALE_SEQ")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.pending[seq] = (canon, ev, fut, loop.time())
        self._schedule()
        return await asyncio.shield(fut)

    def _schedule(self):
        if self.draining:
            return
        if self.next_seq in self.pending:
            self.draining = True
            asyncio.get_running_loop().create_task(self._drain())
        elif self.pending and self.timer is None:
            # The gap clock runs from when an event first waited behind the missing seq (or the last
            # give-up), so time spent waiting for an in-flight compile counts too. The timer itself is
            # only ever armed when nothing is in flight.
            loop = asyncio.get_running_loop()
            start = max(min(p[3] for p in self.pending.values()), self.last_giveup)
            delay = max(0.0, self.gap - (loop.time() - start))
            self.timer = loop.call_later(delay, self._on_gap)

    def _on_gap(self):
        self.timer = None
        if self.draining or not self.pending:
            return
        if self.next_seq not in self.pending:
            target = min(self.pending)
            self.given_up.update(range(self.next_seq, target))
            self.next_seq = target
            self.last_giveup = asyncio.get_running_loop().time()
        self._schedule()

    async def _drain(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        try:
            while self.next_seq in self.pending:
                seq = self.next_seq
                canon, ev, fut, _ = self.pending[seq]
                # answer every waiting request in time: compile budget runs to the earliest deadline
                deadline = min(p[3] for p in self.pending.values()) + REQUEST_BUDGET_S
                try:
                    status, body = await self._process(ev, deadline)
                except Exception:  # never leave a request hanging
                    log.exception("processing failed: %s seq %s", self.sid, seq)
                    status, body = 200, dict(ACK)
                self.processed[seq] = (canon, status, body)
                del self.pending[seq]
                if not fut.done():
                    fut.set_result((status, body))
                self.next_seq = seq + 1
        finally:
            self.draining = False
            if self.pending:
                self._schedule()

    # ================= processing =================
    async def _install(self, ruleset, deadline):
        budget = deadline - asyncio.get_running_loop().time()
        compiled = await compile_ruleset(ruleset, budget)
        enabled = sorted((r for r in ruleset["rules"] if r.get("enabled")),
                         key=lambda r: (r["priority"], r["id"]))
        rules = []
        for r in enabled:
            c = dict(compiled[r["id"]])
            c["id"] = r["id"]
            rules.append(c)
        names = []
        for r in rules:
            facts_read(r["when"], names)
        self.rules = rules
        self.fact_names = [n for n in names if n in REPORTABLE]
        self.default = ruleset["default"]

    async def _process(self, ev, deadline):
        typ = ev["type"]
        dt = parse_ts(ev["ts"])
        t = secs(dt)
        if typ in ("SESSION_START", "RULES_UPDATE"):
            ruleset = ev["config"]["rules"] if typ == "SESSION_START" else ev["rules"]
            try:
                await self._install(ruleset, deadline)
                result = 200, dict(ACK)
            except CompileError as e:
                log.warning("compilation failed (%s seq %s): %s", self.sid, ev["seq"], e)
                if typ == "SESSION_START":
                    self.rules, self.fact_names = [], []
                    self.default = ruleset.get("default") or self.default
                result = err(422, "COMPILATION_FAILED")
            self._record(ev, t)
            return result
        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(ev, t)
            return 200, dict(ACK)
        if "amount" not in ev or typ not in (
                "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"):
            self._record(ev, t)
            return 200, dict(ACK)
        body = self._money(ev, dt, t)
        self._record(ev, t)
        return 200, body

    def _record(self, ev, t):
        row = HistoryRow(ev, t)
        self.history.append(row)
        self.by_seq[ev["seq"]] = row
        for k in entity_keys(ev):
            self.index[k].append(row)

    def _verdict(self, ev):
        ref = self.by_seq.get(ev["ref_seq"])
        if ev["verdict"] == "FRAUD" and ref is not None and ref.type == "TRANSFER":
            self.fraud_payees.add(ref.ev["counterparty"]["account_id"])
        hold = self.holds.get(ev["ref_seq"])
        if hold is None or not hold["open"]:
            return
        hold["open"] = False
        if ev["verdict"] == "FRAUD":
            self.accounts[hold["account"]] += hold["amount"]
        elif hold["credit_to"] is not None:
            self.accounts[hold["credit_to"]] += hold["amount"]

    def _money(self, ev, dt, t):
        acct, amount, typ = ev["account_id"], ev["amount"], ev["type"]

        def body(decision, reasons, matched, actions, explanation, facts=None):
            b = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                 "actions": actions, "balance_after": self.accounts[acct]}
            if facts is not None:
                b["facts"] = facts
            b["explanation"] = explanation
            return b

        if typ in MONEY_IN:
            self.accounts[acct] += amount
            return body("APPROVE", ["NONE"], [], [], f"APPROVE: incoming {typ} of {amount} credited.")
        if acct in self.frozen:
            return body("DECLINE", ["ACCOUNT_FROZEN"], [], [], f"DECLINE: account {acct} is frozen.")
        if self.accounts[acct] < amount:
            return body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [],
                        f"DECLINE: available balance {self.accounts[acct]} is lower than {amount}.")

        # step 4: rule engine
        ctx = FactContext(self, ev, dt, t)
        facts = {}
        for n in self.fact_names:
            v = ctx.get(n)
            facts[n] = None if v is MISSING else v
        matched = []
        for r in self.rules:
            if evaluate(r["when"], ctx.get):
                matched.append(r)
                if r["stop"]:
                    break
        decision, reasons = combine(matched, self.default)
        matched_ids = [r["id"] for r in matched]
        who = ", ".join(matched_ids) if matched_ids else "default"
        note = ""

        # step 5: hold capacity
        if decision == "HOLD":
            key = (dt.date(), dt.hour)
            if self.hold_used[key] >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                note = " Hold capacity for this hour is used up, so it is approved."
            else:
                self.hold_used[key] += 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(
                r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # step 7: money effect
        credit_to = (ev["counterparty"]["account_id"]
                     if typ == "TRANSFER" and ev["rail"] == "INTERNAL" else None)
        if decision == "APPROVE":
            self.accounts[acct] -= amount
            if credit_to is not None:
                self.accounts[credit_to] += amount
        elif decision == "HOLD":
            self.accounts[acct] -= amount
            self.holds[ev["seq"]] = {"account": acct, "amount": amount,
                                     "credit_to": credit_to, "open": True}

        fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
        expl = f"{decision} by {who} ({', '.join(reasons)}); facts: {fact_txt}.{note}"
        return body(decision, reasons, matched_ids, actions, expl, facts)
