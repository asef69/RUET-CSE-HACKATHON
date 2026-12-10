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
- **app/compiler.py**: turns English rules into ASTs. LLM providers are tried in order (PUKU, then Google Gemini); one that is unreachable, rejects the key, is rate-limited or errors is skipped for 30 s and the next one answers. Every answer goes through a deterministic verifier (known keywords and operators, every number and quoted string accounted for, outcome words matching the text) and is retried with the errors as feedback. Results are cached per process. Compilation is limited by the request's own 8 s deadline.
- **app/parser.py**: a deterministic fallback compiler for the Rule Language §1.7 conventions. It is used when the LLM is unreachable, slow, or misconfigured. It returns nothing rather than guess. The service answers 422 only if both the LLM and the parser fail.

The service runs one worker on asyncio, so the code between two `await` points is atomic. Ledger updates never race.

## Configure
Copy `.env.example` to `.env` (gitignored) and fill it in, or set the same variables in the host's environment (those win over the file):

| Variable | Meaning |
|---|---|
| `NW_PROVIDERS` | LLM providers in the order they are tried, e.g. `puku,gemini`; the built-in parser is always the last resort |
| `NW_PUKU_API_KEY` | PUKU agent SDK key (Anthropic Messages format at `https://agent.sdk.puku.sh`) |
| `NW_GEMINI_API_KEY` | Google AI Studio key (Gemini's OpenAI-compatible endpoint) |
| `NW_<NAME>_MODELS` | optional `primary,fallback` per provider; otherwise the best two are picked from the provider's model list |
| `NW_<NAME>_KIND`, `NW_<NAME>_BASE_URL` | optional overrides (`anthropic` or `openai` format, base URL); PUKU and Gemini have built-in defaults |
| `NW_LLM_DOWN_COOLDOWN_S` | how long a failing provider is skipped (default 30) |
| `NW_COMPILE_BUDGET_S` | maximum seconds for compiling one ruleset (default 6.5) |
| `NW_REQUEST_BUDGET_S` | every answer is ready this many seconds after the request arrives (default 7.0) |

Never commit keys: `.env` is gitignored and the Docker image does not copy it. The service logs `CONFIG:` warnings at startup for a missing key or a placeholder value.

## Run
```
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
```

## Test
```
pytest -q tests
NW_PROVIDERS=none python scripts/replay_night.py problem_set/Night_Watch_Night_0.json   # parser only, no LLM
NW_RULE_FIXTURES=tests/fixtures/night0_rules.json python scripts/replay_night.py problem_set/Night_Watch_Night_0.json
python scripts/replay_night.py problem_set/Night_Watch_Night_0.json https://night-watch-juej.onrender.com   # live service
```

## Deploy
Live at **https://night-watch-juej.onrender.com** (Render, Docker, one worker, Singapore).

- `render.yaml` is a Render Blueprint: it builds the `Dockerfile`, checks `/health`, and sets the non-secret variables. The two API keys are marked `sync: false`, so Render asks for them in its dashboard and they never enter git.
- State lives in memory, so the service must not sleep or restart during a night. On Render's free plan, `.github/workflows/keep-awake.yml` pings `/health` every 5 minutes for the 48-hour evaluation window.
- Pushes to `main` redeploy automatically, and a redeploy restarts the process and loses the nights in progress, so don't push during evaluation.

## Organizer clarifications
- **Several matched rules:** the strictest matched decision wins (DECLINE > HOLD > APPROVE). `reason_codes` holds the reasons of only the matched rules whose decision is that winning decision, in evaluation order (a repeated code is listed once). `matched_rules` still lists every matched rule. See `combine()` in `app/session.py`.
- **Duplicates:** a duplicate has the same session_id, seq and payload, but `received_at` may differ. It is left out of the payload comparison (`app/main.py`), so the duplicate gets the first answer and not `PAYLOAD_MISMATCH`.
