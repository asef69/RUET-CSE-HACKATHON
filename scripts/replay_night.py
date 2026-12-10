"""Replay a night file against a running service (or in-process) and diff answers.

Usage:
  python scripts/replay_night.py problem_set/Night_Watch_Night_0.json            # in-process
  python scripts/replay_night.py problem_set/Night_Watch_Night_0.json https://...  # remote
"""
import asyncio
import json
import os
import sys
import uuid

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _groups(deliveries):
    """Consecutive deliveries of the same ooo block are sent together."""
    groups, cur, cur_key = [], [], None
    for d in deliveries:
        key = (d.get("wave"), d.get("block")) if d.get("wave") == "ooo" else None
        if key is None or key != cur_key:
            if cur:
                groups.append(cur)
            cur = []
        cur.append(d)
        cur_key = key
    if cur:
        groups.append(cur)
    return groups


def _diff(expected, got):
    out = []
    for k, v in expected.items():
        if k == "explanation":
            continue
        if got.get(k) != v:
            out.append(f"{k}: expected {v!r} got {got.get(k)!r}")
    return out


async def replay(path, client, fresh_session=True):
    night = json.load(open(path, encoding="utf-8"))
    sid = f"replay-{uuid.uuid4().hex[:8]}" if fresh_session else None
    fails = total = 0

    async def send(d, delay):
        await asyncio.sleep(delay)
        ev = dict(d["event"])
        if sid:
            ev["session_id"] = sid
        r = await client.post("/decide", json=ev)
        return d, r

    ooo_waves = [w for w in night.get("waves", []) if w.get("kind") == "ooo"]
    for group in _groups(night["deliveries"]):
        block = group[0].get("block")
        if group[0].get("wave") == "ooo" and isinstance(block, int) and block < len(ooo_waves):
            order = ooo_waves[block].get("order") or []
            rank = {s: i for i, s in enumerate(order)}
            group = sorted(group, key=lambda d: rank.get(d["event"].get("seq"), len(rank)))
        results = await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(group)))
        for d, r in results:
            total += 1
            problems = []
            if r.status_code != d["status"]:
                problems.append(f"status: expected {d['status']} got {r.status_code}")
            problems += _diff(d["body"], r.json())
            seq = d["event"].get("seq")
            if problems:
                fails += 1
                print(f"FAIL seq {seq}: " + "; ".join(problems))
            else:
                print(f"ok   seq {seq}")
    print(f"\n{total - fails}/{total} deliveries match")
    return fails


async def main():
    path = sys.argv[1]
    if len(sys.argv) > 2:
        async with httpx.AsyncClient(base_url=sys.argv[2], timeout=10) as c:
            fails = await replay(path, c)
    else:
        from app.main import app
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=10) as c:
            fails = await replay(path, c)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    asyncio.run(main())
