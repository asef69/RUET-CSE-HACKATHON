"""Night Watch HTTP service: GET /health and POST /decide."""
import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import Session
from .validate import MONEY, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

app = FastAPI(title="Night Watch")
SESSIONS = {}


def reply(status, body):
    return JSONResponse(status_code=status, content=body)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return reply(400, {"error": "MALFORMED_JSON"})
    code = validate(ev)
    if code:
        return reply(400, {"error": code})

    sid = ev["session_id"]
    session = SESSIONS.get(sid)
    if session is None:
        if ev["type"] != "SESSION_START":
            return reply(400, {"error": "UNKNOWN_SESSION"})
        session = Session(sid, ev)
        SESSIONS[sid] = session

    if ev["type"] in MONEY:
        if ev["account_id"] not in session.accounts:
            return reply(400, {"error": "UNKNOWN_ACCOUNT"})
        if (ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL"
                and ev["counterparty"]["account_id"] not in session.accounts):
            return reply(400, {"error": "UNKNOWN_ACCOUNT"})

    # Duplicate identity: same session_id, seq and payload; received_at may differ
    # (organizer clarification), so it is left out of the comparison.
    canon = json.dumps({k: v for k, v in ev.items() if k != "received_at"},
                       sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    status, body = await session.handle(ev, canon)
    return reply(status, body)
