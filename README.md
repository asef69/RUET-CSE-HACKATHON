# Night Watch: real-time fraud rule engine

This is the RUET CSE Fest 2K27 AI Hackathon, Mission 01. The service exposes `GET /health` and `POST /decide`.

## Architecture
- **app/main.py**: the HTTP layer. It parses JSON, runs stateless validation (400s), checks sessions and accounts, then hands each event to the session.
- **app/session.py**: one object per night.
  - *Sequencer*: a reorder buffer of asyncio Futures, a gap timer that gives up a missing seq after `gap_timeout_ms` (it never fires while an event is being processed), duplicate replay, `PAYLOAD_MISMATCH`, and `STALE_SEQ`.
  - *Pipeline* (Problem Statement §10.2): money in, frozen, funds, rules, hold capacity, freeze, apply.
  - *Ledger*: balances, holds, analyst verdicts, internal credits, confirmed-fraud payees.
- **app/facts.py** and **app/keywords.py**: the keyword table as data. Features are computed on demand from the append-only history, indexed by account, customer, card, device and payee, so a rule added mid-night sees the whole night.
- **app/evaluator.py**: strict-typed operators. A missing value makes every operator false except `is_missing`.
- **app/compiler.py**: turns English rules into ASTs with an LLM (any OpenAI-compatible gateway such as PUKU, or the Anthropic API) using tool output, a deterministic verifier (keywords, operators, every number and quoted string accounted for), retries with feedback, a process-wide cache, and a fallback model. Compilation is limited by the request's own 8 s deadline.
- **app/parser.py**: a deterministic fallback compiler for the Rule Language §1.7 conventions. It is used when the LLM is unreachable, slow, or misconfigured. It returns nothing rather than guess. The service answers 422 only if both the LLM and the parser fail.

The service runs one worker on asyncio, so the code between two `await` points is atomic. Ledger updates never race.

## Configure
Copy `.env.example` to `.env` (gitignored) and fill it in, or set the same variables in the host's environment (those win over the file):

| Variable | Meaning |
|---|---|
| `NW_LLM_PROVIDER` | `openai` for any OpenAI-compatible `/chat/completions` gateway (PUKU), `anthropic` for the Anthropic API |
| `NW_LLM_API_KEY` | the gateway key (never commit it) |
| `NW_LLM_BASE_URL` | the gateway base URL, ending in `/v1` |
| `NW_MODELS` | `primary,fallback` model names exactly as the gateway lists them |
| `NW_COMPILE_BUDGET_S` | maximum seconds for compiling one ruleset (default 6.5) |
| `NW_REQUEST_BUDGET_S` | every answer is ready this many seconds after the request arrives (default 7.0) |

The service logs `CONFIG:` warnings at startup if any of these still holds a placeholder.

## Run
```
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
```

## Test
```
pytest -q tests
NW_LLM_API_KEY= python scripts/replay_night.py problem_set/Night_Watch_Night_0.json   # parser only, no LLM
NW_RULE_FIXTURES=tests/fixtures/night0_rules.json python scripts/replay_night.py problem_set/Night_Watch_Night_0.json
python scripts/replay_night.py problem_set/Night_Watch_Night_0.json https://your-service   # live, uses the LLM
```

## Deploy
Use an always-on host (Railway, Fly.io or a VPS) with `--workers 1`. State lives in memory, so a host that sleeps or restarts loses the nights in progress. Set the `NW_*` variables above in the host's environment (the Docker image does not copy `.env`), and keep an uptime monitor on `/health` for the whole 48 h window.

## Combining several matched rules (design choice)
The organizers leave this to each implementation. Night Watch uses the following, all in `combine()` in `app/session.py`:
- **Decision:** the most severe matched decision wins (DECLINE > HOLD > APPROVE). Step 6 of §10.2 ("any matched DECLINE rule has freeze") assumes the decision comes from the whole set of matched rules, and this way `stop` protects a rule's outcome from later, more severe rules.
- **reason_codes:** every matched rule's reason, in evaluation order (the same order as `matched_rules`), without duplicates.
- **NONE** means "nothing to report", so it is dropped when a fraud reason is present. It stays as `["NONE"]` only when every matched reason is NONE.
- **No match:** the ruleset's default decision and reason.
