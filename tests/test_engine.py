"""Synthetic nights covering ordering, idempotency, ledger, features and validation.

Rules are injected into the compiler cache by text, so no LLM is needed.
"""
import asyncio
import json
import uuid

import httpx

from app import compiler
from app.evaluator import leaf
from app.facts import MISSING
from app.main import app

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")


def ts(minute, hour=22):
    hour += minute // 60
    minute %= 60
    return f"2026-12-10T{hour:02d}:{minute:02d}:00+06:00"


def rule(rid, text, when, decision="HOLD", reason="ACCOUNT_TAKEOVER", freeze=False, stop=False,
         priority=10, enabled=True):
    compiler._cache[compiler._h(text)] = {
        "when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop}
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


def ruleset(*rules, default=("APPROVE", "NONE")):
    return {"version": "T", "default": {"decision": default[0], "reason": default[1]},
            "rules": list(rules)}


class Night:
    def __init__(self, client, rules, accounts=None, cap=5, gap_ms=300):
        self.c = client
        self.sid = "T-" + uuid.uuid4().hex[:8]
        self.rules = rules
        self.accounts = accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                     {"account_id": "A-2", "customer_id": "C-2", "balance": 1000}]
        self.cap, self.gap_ms = cap, gap_ms

    def ev(self, seq, typ, minute, **kw):
        e = {"session_id": self.sid, "seq": seq, "type": typ, "ts": ts(minute),
             "received_at": ts(minute)}
        e.update(kw)
        return e

    def start(self):
        return self.ev(1, "SESSION_START", 0, config={
            "night_start": ts(0), "night_end": ts(0, 4), "hold_capacity_per_hour": self.cap,
            "gap_timeout_ms": self.gap_ms, "accounts": self.accounts, "rules": self.rules})

    def transfer(self, seq, minute, amount, cp="X-9", rail="NPSB", first_seen=None, cust=CUST,
                 acct="A-1", memo=None, device="D-1"):
        return self.ev(seq, "TRANSFER", minute, customer=cust, account_id=acct, amount=amount,
                       rail=rail, device_id=device, geo="Dhaka", memo=memo,
                       counterparty={"account_id": cp, "bank": "B", "name": "N",
                                     "first_seen": first_seen})

    def login(self, seq, minute, success=False, device="D-1", cust=CUST):
        return self.ev(seq, "LOGIN", minute, customer=cust, device_id=device, geo="Dhaka",
                       success=success)

    async def send(self, e):
        r = await self.c.post("/decide", json=e)
        return r.status_code, r.json()


def run(coro):
    async def wrap():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=10) as c:
            return await coro(c)
    return asyncio.run(wrap())


ALWAYS_HOLD = rule("R-H", "always hold text", {"all": []})


# ---------------- ordering & idempotency ----------------
def test_out_of_order_wave_and_duplicates():
    async def body(c):
        n = Night(c, ruleset())
        assert (await n.send(n.start()))[0] == 200
        e2, e3 = n.login(2, 1), n.transfer(3, 2, 500)
        r3, r2 = await asyncio.gather(n.send(e3), n.send(e2))
        assert r2[1]["decision"] == "ACK" and r3[1]["decision"] == "APPROVE"
        assert r3[1]["balance_after"] == 99500
        assert await n.send(e3) == r3                    # duplicate replays
        bad = dict(e3, amount=600)
        assert await n.send(bad) == (409, {"error": "PAYLOAD_MISMATCH"})
    run(body)


def test_gap_timeout_gives_up_then_stale():
    async def body(c):
        n = Night(c, ruleset(), gap_ms=200)
        await n.send(n.start())
        s, b = await n.send(n.transfer(3, 2, 100))      # seq 2 never arrives
        assert s == 200 and b["balance_after"] == 99900
        assert await n.send(n.login(2, 1)) == (409, {"error": "STALE_SEQ"})
    run(body)


def test_duplicate_while_pending_gets_same_answer():
    async def body(c):
        n = Night(c, ruleset(), gap_ms=2000)
        await n.send(n.start())
        e3 = n.transfer(3, 2, 100)
        t1 = asyncio.create_task(n.send(e3))
        t2 = asyncio.create_task(n.send(e3))
        await asyncio.sleep(0.05)
        await n.send(n.login(2, 1))
        assert (await t1) == (await t2)
    run(body)


# ---------------- concurrency & ledger ----------------
def test_rush_no_overdraft():
    async def body(c):
        n = Night(c, ruleset())
        await n.send(n.start())
        evs = [n.transfer(i, 1 + i // 10, 10000) for i in range(2, 32)]
        res = await asyncio.gather(*(n.send(e) for e in reversed(evs)))
        approved = sum(1 for _, b in res if b["decision"] == "APPROVE")
        assert approved == 10
        assert min(b["balance_after"] for _, b in res) == 0
    run(body)


def test_hold_verdicts_internal_and_capacity():
    async def body(c):
        n = Night(c, ruleset(ALWAYS_HOLD), cap=2)
        await n.send(n.start())
        _, h1 = await n.send(n.transfer(2, 1, 1000, cp="A-2", rail="INTERNAL"))
        assert h1["decision"] == "HOLD" and h1["balance_after"] == 99000
        _, h2 = await n.send(n.transfer(3, 2, 2000))
        assert h2["decision"] == "HOLD"
        _, h3 = await n.send(n.transfer(4, 3, 3000))     # capacity used up
        assert h3["decision"] == "APPROVE" and h3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert h3["matched_rules"] == ["R-H"] and h3["balance_after"] == 94000
        await n.send(n.ev(5, "ANALYST_VERDICT", 4, ref_seq=2, verdict="LEGIT"))
        await n.send(n.ev(6, "ANALYST_VERDICT", 5, ref_seq=3, verdict="FRAUD"))
        await n.send(n.ev(7, "ANALYST_VERDICT", 6, ref_seq=3, verdict="FRAUD"))  # repeat: no-op
        _, b = await n.send(n.ev(8, "SALARY_CREDIT", 7, customer=CUST2, account_id="A-2",
                                 amount=1, source="S"))
        assert b["balance_after"] == 1000 + 1000 + 1      # internal credit captured
        # next hour has fresh capacity
        _, h4 = await n.send(n.transfer(9, 61, 10))
        assert h4["decision"] == "HOLD"
        _, h5 = await n.send(n.transfer(10, 62, 10))
        assert h5["balance_after"] == 96000 - 20          # 94000 + 2000 released - 10 - 10
    run(body)


def test_freeze_and_credit_into_frozen():
    async def body(c):
        r = rule("R-F", "decline big freeze", {"fact": "event.amount", "op": "gte", "value": 5000},
                 decision="DECLINE", freeze=True, stop=True)
        n = Night(c, ruleset(r))
        await n.send(n.start())
        _, b = await n.send(n.transfer(2, 1, 6000))
        assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        _, b = await n.send(n.transfer(3, 2, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        _, b = await n.send(n.ev(4, "REMITTANCE_IN", 3, customer=CUST, account_id="A-1",
                                 amount=50, source_country="AE"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 100050
    run(body)


# ---------------- features & rules ----------------
def test_feature_sees_history_before_rules_update_and_windows():
    async def body(c):
        n = Night(c, ruleset())
        await n.send(n.start())
        await n.send(n.login(2, 0))                       # 23:00 failed
        await n.send(n.login(3, 15))                      # 23:15 failed
        r = rule("R-L", "failed logins 45", {"fact": "f.failed_logins_45m", "op": "gte", "value": 2})
        await n.send(n.ev(4, "RULES_UPDATE", 20, rules=ruleset(r)))
        _, b = await n.send(n.transfer(5, 45, 100))       # window [23:00, 23:45] inclusive
        assert b["facts"] == {"f.failed_logins_45m": 2} and b["decision"] == "HOLD"
        _, b = await n.send(n.transfer(6, 46, 100))
        assert b["facts"] == {"f.failed_logins_45m": 1} and b["decision"] == "APPROVE"
    run(body)


def test_facts_include_short_circuited_and_missing_null():
    async def body(c):
        r = rule("R-X", "x", {"any": [{"fact": "event.amount", "op": "gte", "value": 1},
                                      {"fact": "f.tr_max_60m", "op": "gt", "value": 5},
                                      {"fact": "unknown.risk", "op": "gt", "value": 5}]},
                 decision="APPROVE", reason="NONE")
        off = rule("R-OFF", "off", {"fact": "f.bills_20m", "op": "gte", "value": 0}, enabled=False)
        n = Night(c, ruleset(r, off))
        await n.send(n.start())
        _, b = await n.send(n.transfer(2, 1, 100))
        assert b["facts"] == {"f.tr_max_60m": None}
        _, b = await n.send(n.transfer(3, 2, 100))
        assert b["facts"] == {"f.tr_max_60m": 100}
    run(body)


def test_confirmed_fraud_payee_and_priority_order():
    async def body(c):
        a = rule("R-B", "b", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                 decision="DECLINE", reason="MULE_ACTIVITY", priority=5)
        z = rule("R-A", "a", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                 decision="HOLD", reason="MULE_ACTIVITY", priority=5)
        n = Night(c, ruleset(a, z))
        await n.send(n.start())
        await n.send(n.transfer(2, 1, 100, cp="X-BAD"))
        await n.send(n.ev(3, "ANALYST_VERDICT", 2, ref_seq=2, verdict="FRAUD"))
        _, b = await n.send(n.transfer(4, 3, 100, cp="X-BAD"))
        assert b["matched_rules"] == ["R-A", "R-B"] and b["decision"] == "DECLINE"
        assert b["reason_codes"] == ["MULE_ACTIVITY"]
    run(body)


def test_operator_strictness():
    assert leaf(True, "eq", 1) is False
    assert leaf(MISSING, "neq", 1) is False
    assert leaf(MISSING, "not_in", [1]) is False
    assert leaf("x", "not_in", []) is True
    assert leaf("Send TAKA now", "contains_any", ["taka"]) is True
    assert leaf("abc", "contains_any", [""]) is True
    assert leaf(5, "gt", True) is False
    assert leaf(None, "is_missing", None) is True


# ---------------- validation & isolation ----------------
def test_validation_codes():
    async def body(c):
        n = Night(c, ruleset())
        await n.send(n.start())
        r = await c.post("/decide", content=b"{not json")
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
        e = n.transfer(2, 1, 100)
        cases = [
            ({k: v for k, v in e.items() if k != "amount"}, "MISSING_FIELD"),
            (dict(e, amount=-5), "INVALID_FIELD"),
            (dict(e, amount=True), "INVALID_FIELD"),
            (dict(e, rail="SWIFT"), "INVALID_FIELD"),
            (dict(e, ts="2026-12-10 23:00:00"), "INVALID_FIELD"),
            (dict(e, type="PIZZA"), "UNKNOWN_TYPE"),
            (dict(e, session_id="nope"), "UNKNOWN_SESSION"),
            (dict(e, account_id="A-404"), "UNKNOWN_ACCOUNT"),
            (n.transfer(2, 1, 100, rail="INTERNAL", cp="A-404"), "UNKNOWN_ACCOUNT"),
        ]
        for ev, code in cases:
            assert await n.send(ev) == (400, {"error": code}), code
        # 400 did not consume seq 2
        s, b = await n.send(e)
        assert s == 200 and b["balance_after"] == 99900
    run(body)


def test_compile_failure_is_422_and_night_continues(monkeypatch):
    async def boom(text):
        raise compiler.CompileError("nope")
    monkeypatch.setattr(compiler, "compile_text", boom)

    async def body(c):
        n = Night(c, ruleset({"id": "R", "priority": 1, "enabled": True, "text": "zzz"},
                             default=("HOLD", "NONE")))
        s, b = await n.send(n.start())
        assert (s, b) == (422, {"error": "COMPILATION_FAILED"})
        assert await n.send(n.start()) == (422, {"error": "COMPILATION_FAILED"})
        _, b = await n.send(n.transfer(2, 1, 100))
        assert b["decision"] == "HOLD" and b["matched_rules"] == []
    run(body)


def test_sessions_isolated():
    async def body(c):
        n1, n2 = Night(c, ruleset()), Night(c, ruleset())
        await asyncio.gather(n1.send(n1.start()), n2.send(n2.start()))
        _, a = await n1.send(n1.transfer(2, 1, 5000))
        _, b = await n2.send(n2.transfer(2, 1, 7000))
        assert a["balance_after"] == 95000 and b["balance_after"] == 93000
    run(body)


def test_verifier_catches_wrong_literal():
    text = 'If the amount is 50000 or more and the memo contains any of these, ignoring case: "gift", hold it with no fraud reason and keep checking the rest.'
    good = {"when": {"all": [{"fact": "event.amount", "op": "gte", "value": 50000},
                             {"fact": "event.memo", "op": "contains_any", "value": ["gift"]}]},
            "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False}
    assert compiler.verify(good, text)[1:] == ([], [])
    bad = json.loads(json.dumps(good))
    bad["when"]["all"][0]["value"] = 5000
    assert compiler.verify(bad, text)[2]
    bad["when"]["all"][0]["fact"] = "f.risk_score"
    assert compiler.verify(bad, text)[1]


# ---------------- timing: compile budget, gap during compile, parser fallback ----------------
NIGHT0_HOLD = ("If the customer has failed to log in 2 or more times in the 45 minutes before this "
               "event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as "
               "an account takeover, and keep checking the rest.")


def test_slow_llm_falls_back_to_parser_within_deadline(monkeypatch):
    from app import session as session_mod

    async def slow(text):
        await asyncio.sleep(5)
    monkeypatch.setattr(compiler, "compile_text", slow)
    monkeypatch.setattr(compiler, "API_KEY", "test")
    monkeypatch.setattr(session_mod, "REQUEST_BUDGET_S", 0.6)
    compiler._cache.pop(compiler._h(NIGHT0_HOLD), None)

    async def body(c):
        n = Night(c, ruleset({"id": "R-ATO-03", "priority": 20, "enabled": True, "text": NIGHT0_HOLD}))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        assert await n.send(n.start()) == (200, {"decision": "ACK", "reason_codes": ["NONE"],
                                                 "matched_rules": [], "actions": []})
        assert loop.time() - t0 < 2.0
        _, b = await n.send(n.transfer(2, 1, 100))
        assert b["facts"] == {"f.failed_logins_45m": 0, "f.mins_since_sim_swap": None}
    run(body)


def test_gap_clock_counts_time_spent_behind_a_compile(monkeypatch):
    slow_text = "slow rule text"

    async def slow(text):
        await asyncio.sleep(1.0)
        return {"when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                "stop": False}
    monkeypatch.setattr(compiler, "compile_text", slow)
    monkeypatch.setattr(compiler, "API_KEY", "test")

    async def body(c):
        n = Night(c, ruleset(), gap_ms=800)
        await n.send(n.start())
        loop = asyncio.get_running_loop()
        upd = n.ev(2, "RULES_UPDATE", 1, rules=ruleset(
            {"id": "R-S", "priority": 1, "enabled": True, "text": slow_text}))
        t0 = loop.time()
        r2 = asyncio.create_task(n.send(upd))
        await asyncio.sleep(0.05)
        s, b = await n.send(n.transfer(4, 3, 100))      # seq 3 is lost
        waited = loop.time() - t0
        assert s == 200 and b["matched_rules"] == ["R-S"]
        assert waited < 1.0 + 0.8 - 0.2                  # did not wait a full fresh gap after the compile
        assert (await r2)[0] == 200
        assert await n.send(n.login(3, 2)) == (409, {"error": "STALE_SEQ"})
    run(body)


def test_number_at_sentence_end_is_seen_by_verifier():
    text = "If the hour a clock in Dhaka showed is less than 5. Decline it with no fraud reason and keep checking the rest."
    rule_ = {"when": {"fact": "txn.hour", "op": "lt", "value": 5},
             "then": {"decision": "DECLINE", "reason": "NONE", "freeze": False}, "stop": False}
    assert compiler.verify(rule_, text)[1:] == ([], [])


def test_env_file_loader(tmp_path, monkeypatch):
    from app import envfile
    p = tmp_path / ".env"
    p.write_text('# c\nNW_T_A=1   # note\nexport NW_T_B="x y"\nNW_T_C=keep\n', encoding="utf-8")
    monkeypatch.setenv("NW_T_C", "env-wins")
    monkeypatch.delenv("NW_T_A", raising=False)
    monkeypatch.delenv("NW_T_B", raising=False)
    envfile.load(str(p))
    import os
    assert (os.environ["NW_T_A"], os.environ["NW_T_B"], os.environ["NW_T_C"]) == ("1", "x y", "env-wins")


# ---------------- combining several matched rules (implementation policy, see combine()) ----------------
def test_combine_policy():
    from app.session import combine

    def m(rid, decision, reason):
        return {"id": rid, "then": {"decision": decision, "reason": reason, "freeze": False}}
    default = {"decision": "APPROVE", "reason": "NONE"}
    assert combine([], default) == ("APPROVE", ["NONE"])
    # strictest decision wins regardless of position; only its rules give reasons
    assert combine([m("a", "HOLD", "MULE_ACTIVITY"), m("b", "DECLINE", "CARD_TESTING"),
                    m("c", "APPROVE", "NONE")], default) == ("DECLINE", ["CARD_TESTING"])
    assert combine([m("a", "DECLINE", "CARD_TESTING"), m("b", "HOLD", "MULE_ACTIVITY"),
                    m("c", "DECLINE", "ACCOUNT_TAKEOVER")], default) == ("DECLINE", ["CARD_TESTING", "ACCOUNT_TAKEOVER"])
    # evaluation order, a repeated code listed once
    assert combine([m("a", "HOLD", "ACCOUNT_TAKEOVER"), m("b", "HOLD", "MULE_ACTIVITY"),
                    m("c", "HOLD", "ACCOUNT_TAKEOVER")], default) == ("HOLD", ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"])
    # a winning rule's NONE is a reason like any other; a losing rule's fraud reason is not reported
    assert combine([m("a", "DECLINE", "NONE"), m("b", "HOLD", "SOCIAL_ENGINEERING_SCAM")],
                   default) == ("DECLINE", ["NONE"])
    assert combine([m("a", "HOLD", "NONE"), m("b", "HOLD", "MULE_ACTIVITY")], default) == ("HOLD", ["NONE", "MULE_ACTIVITY"])


def test_combine_end_to_end_with_freeze_from_a_later_rule():
    async def body(c):
        hold = rule("R-1", "combo hold", {"fact": "event.amount", "op": "gte", "value": 100},
                    decision="HOLD", reason="NONE", priority=1)
        dec = rule("R-2", "combo decline", {"fact": "event.amount", "op": "gte", "value": 500},
                   decision="DECLINE", reason="MULE_ACTIVITY", freeze=True, priority=2)
        n = Night(c, ruleset(hold, dec))
        await n.send(n.start())
        _, b = await n.send(n.transfer(2, 1, 600))
        assert (b["decision"], b["reason_codes"], b["matched_rules"]) == ("DECLINE", ["MULE_ACTIVITY"], ["R-1", "R-2"])
        assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 100000
        _, b = await n.send(n.transfer(3, 2, 50))       # frozen now
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"]
    run(body)


def test_duplicate_with_different_received_at_replays_first_answer():
    async def body(c):
        n = Night(c, ruleset(), gap_ms=2000)
        start = n.start()
        first = await n.send(start)
        assert await n.send(dict(start, received_at=ts(9))) == first     # SESSION_START duplicate
        e2 = n.transfer(2, 1, 700)
        r2 = await n.send(e2)
        assert r2[1]["balance_after"] == 99300
        assert await n.send(dict(e2, received_at=ts(30))) == r2          # processed duplicate
        assert await n.send(dict(e2, amount=701)) == (409, {"error": "PAYLOAD_MISMATCH"})
        e4 = n.transfer(4, 3, 10)                                         # pending duplicate
        t1 = asyncio.create_task(n.send(e4))
        await asyncio.sleep(0.05)
        t2 = asyncio.create_task(n.send(dict(e4, received_at=ts(40))))
        await asyncio.sleep(0.05)
        await n.send(n.login(3, 2))
        assert (await t1) == (await t2) and (await t1)[1]["balance_after"] == 99290
    run(body)
