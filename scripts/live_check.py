"""Test a deployed Night Watch service.

    python scripts/live_check.py https://night-watch-juej.onrender.com

Every scenario runs twice, with fresh session ids: against a local in-process copy that
compiles rules with the built-in parser only (the oracle), and against the live URL.
A scenario passes when the spec checks hold on the live answers AND every live answer is
identical to the local one. Latency of every live request is recorded (limit: 8 s).
"""
import asyncio
import os
import sys
import time

os.environ["NW_PROVIDERS"] = "none"  # the local oracle compiles with the parser only
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402

from tests.test_engine import CUST, CUST2, Night  # noqa: E402
from app.main import app  # noqa: E402

LIMIT_S = 8.0
R_HOLD_ALL = "If the amount is 1 Taka or more, hold it for the analysts with no fraud reason and keep checking the rest."
R_FREEZE = ("If the amount is 5000 Taka or more, decline it as an account takeover, freeze the account, "
            "and don't check any further rules.")
R_DEV_FAIL = ("If the same device had 3 or more failed logins in the 30 minutes before this event, "
              "decline it as an account takeover and keep checking the rest.")
R_FRAUD_PAYEE = ("If the payee has been confirmed as a fraudster by the bank's analysts, decline it as "
                 "mule activity, freeze the account, and don't check any further rules.")
R_ELDER = ("If the customer is aged 60 or more and it's a transfer to a payee they have never paid before, "
           "hold it for the analysts as a social engineering scam, and keep checking the rest.")
R_GIBBERISH = "Wibble the frobnicator whenever the moon is blorp, then maybe do something."


def rs(*rules, default=("APPROVE", "NONE")):
    return {"version": "LIVE", "default": {"decision": default[0], "reason": default[1]},
            "rules": [{"id": rid, "priority": p, "enabled": True, "text": t} for rid, p, t in rules]}


class Timed:
    """httpx client wrapper that records the latency of every request."""
    def __init__(self, c):
        self.c, self.lat = c, []

    async def post(self, *a, **k):
        t = time.perf_counter()
        r = await self.c.post(*a, **k)
        self.lat.append(time.perf_counter() - t)
        return r


class Run:
    def __init__(self, c):
        self.c, self.log, self.problems = c, [], []

    def rec(self, label, res):
        self.log.append((label, res))
        return res

    def expect(self, ok, msg):
        if not ok:
            self.problems.append(msg)


# ------------------------------------------------------------------ scenarios
async def s_validation(R):
    n = Night(R.c, rs())
    R.expect((await n.send(n.start()))[0] == 200, "SESSION_START not 200")
    r = await R.c.post("/decide", content=b"{not json")
    R.rec("malformed", (r.status_code, r.json()))
    R.expect((r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"}), "MALFORMED_JSON")
    e = n.transfer(2, 1, 100)
    for ev, code in [({k: v for k, v in e.items() if k != "amount"}, "MISSING_FIELD"),
                     (dict(e, amount=-5), "INVALID_FIELD"), (dict(e, amount=True), "INVALID_FIELD"),
                     (dict(e, rail="SWIFT"), "INVALID_FIELD"), (dict(e, ts="2026-12-10 23:00:00"), "INVALID_FIELD"),
                     (dict(e, type="PIZZA"), "UNKNOWN_TYPE"), (dict(e, session_id="nope-x"), "UNKNOWN_SESSION"),
                     (dict(e, account_id="A-404"), "UNKNOWN_ACCOUNT")]:
        res = R.rec(code, await n.send(ev))
        R.expect(res == (400, {"error": code}), f"{code}: got {res}")
    res = R.rec("seq 2 after 400s", await n.send(e))
    R.expect(res[0] == 200 and res[1].get("balance_after") == 99900, "a 400 consumed the seq")


async def s_ordering(R):
    n = Night(R.c, rs())
    await n.send(n.start())
    e2, e3 = n.login(2, 1), n.transfer(3, 2, 500)
    r3, r2 = await asyncio.gather(n.send(e3), n.send(e2))
    R.rec("seq3 early", r3), R.rec("seq2 late", r2)
    R.expect(r2[1].get("decision") == "ACK" and r3[1].get("balance_after") == 99500, "out-of-order wave")
    R.expect(R.rec("duplicate", await n.send(e3)) == r3, "duplicate did not replay the first answer")
    dup2 = dict(e3, received_at="2026-12-10T23:59:00+06:00")
    R.expect(R.rec("dup new received_at", await n.send(dup2)) == r3, "duplicate with new received_at")
    res = R.rec("mismatch", await n.send(dict(e3, amount=600)))
    R.expect(res == (409, {"error": "PAYLOAD_MISMATCH"}), f"PAYLOAD_MISMATCH: {res}")


async def s_gap(R):
    n = Night(R.c, rs(), gap_ms=300)
    await n.send(n.start())
    res = R.rec("seq3 waits for gap", await n.send(n.transfer(3, 2, 100)))
    R.expect(res[0] == 200 and res[1].get("balance_after") == 99900, "gap timeout did not release seq 3")
    res = R.rec("late seq2", await n.send(n.login(2, 1)))
    R.expect(res == (409, {"error": "STALE_SEQ"}), f"STALE_SEQ: {res}")


async def s_pending_dup(R):
    n = Night(R.c, rs(), gap_ms=3000)
    await n.send(n.start())
    e3 = n.transfer(3, 2, 100)
    t1, t2 = asyncio.create_task(n.send(e3)), asyncio.create_task(n.send(e3))
    await asyncio.sleep(0.3)
    R.rec("seq2", await n.send(n.login(2, 1)))
    a, b = await t1, await t2
    R.rec("dup a", a), R.rec("dup b", b)
    R.expect(a == b and a[0] == 200, "duplicates while pending differ")


async def s_rush(R):
    n = Night(R.c, rs(), gap_ms=1500)  # the spec's gap; 300 ms is shorter than internet jitter
    await n.send(n.start())
    evs = [n.transfer(i, 1 + i // 10, 10000) for i in range(2, 32)]
    res = await asyncio.gather(*(n.send(e) for e in reversed(evs)))
    for e, r in zip(reversed(evs), res):
        R.rec(f"rush seq{e['seq']}", r)
    approved = sum(1 for _, b in res if b.get("decision") == "APPROVE")
    R.expect(approved == 10, f"30-request burst: {approved} approved, want exactly 10")
    R.expect(min(b.get("balance_after", -1) for _, b in res) == 0, "balance went wrong under burst")


async def s_holds(R):
    n = Night(R.c, rs(("R-H", 10, R_HOLD_ALL)), cap=2)
    R.expect(R.rec("start", await n.send(n.start()))[0] == 200, "HOLD rule did not compile")
    h1 = R.rec("hold1", await n.send(n.transfer(2, 1, 1000, cp="A-2", rail="INTERNAL")))[1]
    h2 = R.rec("hold2", await n.send(n.transfer(3, 2, 2000)))[1]
    h3 = R.rec("over capacity", await n.send(n.transfer(4, 3, 3000)))[1]
    R.expect(h1.get("decision") == "HOLD" and h2.get("decision") == "HOLD", "holds")
    R.expect(h3.get("reason_codes") == ["HOLD_CAPACITY_EXCEEDED"], f"capacity: {h3}")
    R.rec("legit", await n.send(n.ev(5, "ANALYST_VERDICT", 4, ref_seq=2, verdict="LEGIT")))
    R.rec("fraud", await n.send(n.ev(6, "ANALYST_VERDICT", 5, ref_seq=3, verdict="FRAUD")))
    b = R.rec("credit A-2", await n.send(n.ev(7, "SALARY_CREDIT", 7, customer=CUST2, account_id="A-2",
                                               amount=1, source="S")))[1]
    R.expect(b.get("balance_after") == 2001, f"LEGIT internal credit: {b}")


async def s_freeze(R):
    n = Night(R.c, rs(("R-F", 10, R_FREEZE)))
    R.expect(R.rec("start", await n.send(n.start()))[0] == 200, "FREEZE rule did not compile")
    b = R.rec("big", await n.send(n.transfer(2, 1, 6000)))[1]
    R.expect(b.get("decision") == "DECLINE" and b.get("actions") == [{"type": "FREEZE", "account_id": "A-1"}],
             f"freeze: {b}")
    b = R.rec("after freeze", await n.send(n.transfer(3, 2, 10)))[1]
    R.expect(b.get("reason_codes") == ["ACCOUNT_FROZEN"], f"frozen account: {b}")
    b = R.rec("money in", await n.send(n.ev(4, "REMITTANCE_IN", 3, customer=CUST, account_id="A-1",
                                             amount=50, source_country="AE")))[1]
    R.expect(b.get("decision") == "APPROVE" and b.get("balance_after") == 100050, f"credit to frozen: {b}")


async def s_rules_update(R):
    n = Night(R.c, rs())
    await n.send(n.start())
    for i, m in enumerate((0, 5, 10), start=2):
        R.rec(f"failed login {m}", await n.send(n.login(i, m)))
    res = R.rec("rules update", await n.send(n.ev(5, "RULES_UPDATE", 12, rules=rs(("R-D", 10, R_DEV_FAIL)))))
    R.expect(res[0] == 200, f"RULES_UPDATE: {res}")
    b = R.rec("t+15", await n.send(n.transfer(6, 15, 100)))[1]
    R.expect(b.get("decision") == "DECLINE" and b.get("facts") == {"f.dev_fail_30m": 3}, f"history feature: {b}")
    b = R.rec("t+41", await n.send(n.transfer(7, 41, 100)))[1]
    R.expect(b.get("decision") == "APPROVE", f"window expiry: {b}")


async def s_combine(R):
    elder = dict(CUST, age_band="60+")
    n = Night(R.c, rs(("R-SES", 5, R_ELDER), ("R-MUL", 7, R_FRAUD_PAYEE)))
    R.expect(R.rec("start", await n.send(n.start()))[0] == 200, "rules did not compile")
    b = R.rec("new payee elder", await n.send(n.transfer(2, 1, 100, cp="X-BAD", cust=elder)))[1]
    R.expect(b.get("decision") == "HOLD" and b.get("reason_codes") == ["SOCIAL_ENGINEERING_SCAM"], f"elder: {b}")
    R.rec("fraud verdict", await n.send(n.ev(3, "ANALYST_VERDICT", 2, ref_seq=2, verdict="FRAUD")))
    b = R.rec("to fraud payee", await n.send(n.transfer(4, 3, 100, cp="X-BAD", cust=elder)))[1]
    R.expect(b.get("decision") == "DECLINE" and b.get("matched_rules") == ["R-MUL"] or
             b.get("matched_rules") == ["R-SES", "R-MUL"], f"combine: {b}")
    R.expect(b.get("actions") == [{"type": "FREEZE", "account_id": "A-1"}], f"freeze from DECLINE rule: {b}")


async def s_compile_fail(R):
    n = Night(R.c, rs(("R-Z", 1, R_GIBBERISH), default=("HOLD", "NONE")))
    res = R.rec("gibberish rule", await n.send(n.start()))
    R.expect(res == (422, {"error": "COMPILATION_FAILED"}), f"422: {res}")
    b = R.rec("night continues", await n.send(n.transfer(2, 1, 100)))[1]
    R.expect(b.get("decision") == "HOLD" and b.get("matched_rules") == [], f"default after 422: {b}")


async def s_parallel_nights(R):
    nights = [Night(R.c, rs(("R-F", 10, R_FREEZE))) for _ in range(8)]
    await asyncio.gather(*(n.send(n.start()) for n in nights))
    for k in range(4):
        res = await asyncio.gather(*(n.send(n.transfer(2 + k, 1 + k, 1000 * (i + 1))) for i, n in enumerate(nights)))
        for i, r in enumerate(res):
            R.rec(f"night{i} ev{k}", r)
    R.expect(all(n for n in nights), "")


SCENARIOS = [("validation codes", s_validation), ("out of order + duplicates", s_ordering),
             ("gap timeout + STALE_SEQ", s_gap), ("duplicate while pending", s_pending_dup),
             ("30-request burst, no overdraft", s_rush), ("holds, verdicts, capacity", s_holds),
             ("decline + freeze", s_freeze), ("RULES_UPDATE sees history", s_rules_update),
             ("several rules match", s_combine), ("uncompilable rule -> 422", s_compile_fail),
             ("8 nights in parallel", s_parallel_nights)]


async def run_on(client, fn):
    R = Run(client)
    try:
        await fn(R)
    except Exception as e:  # a crash is a failed scenario, not a crashed run
        R.problems.append(f"crashed: {type(e).__name__}: {e}")
    return R


async def main(url):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
                                 timeout=30) as lc, httpx.AsyncClient(base_url=url, timeout=30) as rc:
        t = time.perf_counter()
        h = await rc.get("/health")
        print(f"{'GET /health':34s} {'PASS' if h.json() == {'status': 'ok'} else 'FAIL'}  "
              f"({h.status_code} in {time.perf_counter() - t:.2f}s)")
        live_timer = Timed(rc)
        failed = 0
        for name, fn in SCENARIOS:
            before = len(live_timer.lat)
            local = await run_on(Timed(lc), fn)
            live = await run_on(live_timer, fn)
            lat = live_timer.lat[before:]
            diffs = [f"{a[0]}: local {a[1]} != live {b[1]}" for a, b in zip(local.log, live.log) if a[1] != b[1]]
            problems = [p for p in live.problems if p] + diffs
            if local.problems:
                problems.append(f"local oracle disagrees with the spec checks: {local.problems}")
            slow = [x for x in lat if x > LIMIT_S]
            if slow:
                problems.append(f"{len(slow)} live request(s) over {LIMIT_S:.0f}s")
            failed += bool(problems)
            print(f"{name:34s} {'FAIL' if problems else 'PASS'}  "
                  f"({len(lat)} requests, max {max(lat, default=0):.2f}s)")
            for p in problems[:6]:
                print("      -", str(p)[:300])
        lat = sorted(live_timer.lat)
        print(f"\n{len(SCENARIOS) - failed}/{len(SCENARIOS)} scenarios pass; {len(lat)} live requests, "
              f"median {lat[len(lat) // 2]:.2f}s, p95 {lat[int(len(lat) * .95)]:.2f}s, max {lat[-1]:.2f}s")
        return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main(sys.argv[1].rstrip("/"))) else 0)
