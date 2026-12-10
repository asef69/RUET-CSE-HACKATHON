# Prompt for Claude Code: build the Night Watch service

> Run this from the folder that contains `problem_set/` (both PDFs plus `Night_Watch_Night_0.json`).

---

You are building **Night Watch** for the RUET CSE Fest 2K27 AI Hackathon (Mission 01). It is a deployed HTTPS fraud rule engine. The specification is in `problem_set/Night_Watch_Problem_Statement.pdf` and `problem_set/Night_Watch_Rule_Language.pdf`. **Read both PDFs in full before you write code.** Where this prompt and the PDFs disagree, the PDFs win. Every check is graded field by field against one deterministic correct answer. Do not add fraud logic of your own.

## Goal
Score 100/100: Facts 18, Rule engine 14, Concurrency 12, Out-of-order 12, Taka 12, Ledger 10, Idempotency 9, Validation 7, Isolation 6.

## Stack and layout
- Python 3.11+, FastAPI, Uvicorn, **one worker**, asyncio, all state in memory. Start with `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`.
- Modules: `app/main.py` (routes), `app/validate.py`, `app/sequencer.py`, `app/session.py`, `app/pipeline.py`, `app/facts.py`, `app/evaluator.py`, `app/compiler/` (`cache.py`, `parser.py`, `llm.py`, `verify.py`, `keywords.py`), `tests/`, `scripts/replay_night.py`, plus a `Dockerfile`, `requirements.txt`, `.env.example` (`ANTHROPIC_API_KEY`) and a `README.md`.
- Integers are Python ints, never floats. In validation and in operators, check `type(x) is int` and `type(x) is bool`, because `bool` is a subclass of `int`.
- Time: parse `YYYY-MM-DDTHH:MM:SS+06:00` strictly (whole seconds, exact `+06:00` offset). Dhaka is fixed UTC+6. Hour = local hour. "Days ago" = Dhaka calendar date difference. Minutes = `floor((t − t_prev).total_seconds() / 60)`.

## API
- `GET /health` → 200 `{"status":"ok"}`.
- `POST /decide` → one event in, one JSON answer out, always within 8 s (this includes waiting for missing seqs and compiling rules).
- Non-money events (LOGIN, SIM_SWAP, DEVICE_CHANGE, PASSWORD_RESET, BENEFICIARY_ADD, ANALYST_VERDICT, RULES_UPDATE, SESSION_START, SESSION_END) → exactly `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
- Errors → status plus `{"error":"CODE"}`. Both the status and the code are graded.

## Validation (400; changes no state, is not stored, does not use up the seq)
Codes: `MALFORMED_JSON` (body is not JSON, or not an object), `MISSING_FIELD` (a required field is absent or null), `INVALID_FIELD` (wrong type or impossible value: amount not a positive int, unknown rail/entry_mode/segment/age_band/verdict, malformed timestamp or `first_seen` date, seq not a positive int, and so on), `UNKNOWN_TYPE`, `UNKNOWN_SESSION` (no SESSION_START for this session_id yet), `UNKNOWN_ACCOUNT` (a money event's account_id, or an INTERNAL transfer's counterparty.account_id, is not in config.accounts).
- Required fields per type: Problem Statement §7.3–7.7. `memo` is optional (absent or null is fine). The `counterparty.first_seen` key is required but its value may be null. Ignore unknown extra fields.
- Each invalid test event has exactly one problem. Use this order: MALFORMED_JSON → MISSING_FIELD → UNKNOWN_TYPE → INVALID_FIELD → UNKNOWN_SESSION → UNKNOWN_ACCOUNT.
- Ruleset contents from the grader are always well-formed. Don't validate rule texts.

## Sequencer (one per session)
State: `next_seq=1`, `processed{seq: (canon_payload, status, body)}`, `given_up:set`, `pending{seq: (canon_payload, event, Future)}`, `in_flight:bool`, `gap_timer`.
`canon_payload` = `json.dumps(event, sort_keys=True, separators=(',',':'))`. This is type-aware: `1`, `true` and `"1"` all differ.
1. seq is in `processed`: same canon → return the stored (status, body) exactly, including a 422, even if the rules have changed since. Different canon → 409 `PAYLOAD_MISMATCH`.
2. seq is in `pending`: same canon → await the same Future. Different canon → 409 `PAYLOAD_MISMATCH`.
3. seq is in `given_up`, or seq < next_seq → 409 `STALE_SEQ`.
4. Otherwise add it to `pending` and call `drain()`. If `next_seq` is still missing and nothing is in flight, arm the gap timer (`config.gap_timeout_ms`) if it isn't already armed. Then await the Future.
5. `drain()`: while `next_seq in pending`, pop it, set `in_flight`, process it (awaiting compilation if needed), store the answer in `processed`, resolve the Future, `next_seq += 1`. Cancel the timer whenever `next_seq` becomes available. **The timer must never fire while an event is in flight.** Re-arm it after the drain if `pending` is not empty.
6. When the timer fires: put `range(next_seq, min(pending))` into `given_up`, set `next_seq = min(pending)`, then call `drain()`.
7. SESSION_START creates the session and is processed immediately as seq 1. The grader waits for its ACK.
8. A crash inside processing must still resolve the Future. Log the exception and return the safest valid answer; never leave a request hanging.
Different sessions never block each other.

## Session state
`accounts{id: available_balance}`, `frozen:set`, `holds{seq: {account, amount, internal_to|None, open}}`, `hold_used{(date, hour): n}`, `fraud_payees:set`, `ruleset` (compiled), `history:list` of processed valid events in seq order, plus indexes by account_id, customer.id, card_id, device_id, and counterparty.account_id.
Add every valid processed event, whatever its decision, to the history **after** its own facts are computed. Give-ups, 400s and duplicates are never added.

## Decision pipeline (Problem Statement §10.2; the first step that produces a response ends it, except that steps 5–7 always follow step 4)
1. Money in (SALARY_CREDIT, REMITTANCE_IN): credit (even into a frozen account) → APPROVE `["NONE"]`, `matched_rules []`, `actions []`, `balance_after`. No rules, no facts.
2. account_id is frozen → DECLINE `["ACCOUNT_FROZEN"]`.
3. Available balance < amount → DECLINE `["INSUFFICIENT_FUNDS"]`. (Steps 2 and 3: `matched_rules []`, `actions []`, `balance_after` = current balance, no facts.)
4. Rule engine: take the enabled rules sorted by `(priority, id)` (code-point order). Evaluate each; append matching ids to `matched_rules`; break when a matching rule has stop=true. No match → `[default.decision]`, `reason_codes [default.reason]`. With matches: decision = most severe (DECLINE > HOLD > APPROVE); reason_codes = matched reasons in evaluation order, without duplicates. *(This combining rule is an assumption. Keep it in one function, `combine()`, and check it against the PDFs again.)*
5. Final decision is HOLD and `hold_used[(dhaka_date, dhaka_hour of ts)] >= hold_capacity_per_hour` → APPROVE `["HOLD_CAPACITY_EXCEEDED"]`; `matched_rules` stays the same. A final HOLD uses one unit; capacity never comes back.
6. Final decision is DECLINE and a matched DECLINE rule has freeze=true → `actions=[{"type":"FREEZE","account_id":...}]` and the account is frozen for the rest of the night.
7. APPROVE debits the amount (an INTERNAL transfer credits the receiving A- account immediately). HOLD reserves it (the available balance drops; open a hold). DECLINE does nothing. Set `balance_after` and store the answer.
- `facts` (for events that reach step 4): every built-in fact and `f.*` feature that an enabled rule reads anywhere in its tree, **including branches that short-circuit**. Night 0 reports `f.out_count_10m` even though it didn't decide the result. Missing → null. Never `event.*`. Omit names that aren't in the table.
- `explanation`: for example `"HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: k=v, ..."`.

**ANALYST_VERDICT:** always ACK. If `ref_seq` has an open HOLD: FRAUD → release the reserve back to the sender; LEGIT → capture it (credit the internal receiver, if any). Close the hold. FRAUD on any processed TRANSFER (whatever its decision) → add its counterparty.account_id to `fraud_payees`. Every other case has no effect.

## Evaluator (Rule Language §1.3–1.4)
- `all` of an empty list = true; `any` of an empty list = false; `not` flips.
- Every operator except `is_missing` is false when the fact is missing, null, or the wrong type. That includes `neq` and `not_in`.
- `eq`/`neq`: same JSON type, exact strings. `gt/gte/lt/lte`: both sides are ints (not bools). `in`/`not_in`: an element of a different type never equals the fact; an empty list gives in=false and not_in=true. `contains_any`: the fact must be a string; apply NFC + lower-case to both sides and test for a substring; an empty list is false; an empty-string element matches any present string. `is_missing`: missing or null.
- `event.<dotted.path>`: absent or null = missing; `""` is present; no array indexing.

## Facts and features
Implement **every** row of the keyword table (Rule Language §2) exactly. Copy each definition: the event types counted, the shared key, the filter, an **inclusive** window `[t−W, t]` on ts, whether the current event counts ("also counts if it qualifies" vs "does not count"), and the empty value (0 vs missing). Put this in a data-driven spec table in `facts.py`, one entry per keyword, including every `{N}` window listed (failed_logins 20/30/45/60, out_count 10/15/20/25/30, out_sum 15/30/60/90). Any other window is undefined, so it reads as missing.
- If the current event has no value for the key → missing. A past event with no value at the key never counts. "Distinct" counts treat values of different types as different.
- Built-ins: `account.balance` (available balance just before the event; money-out only), `txn.hour`, `txn.amount_pct_of_monthly_avg` = `amount*100 // max(1, avg_monthly_out)` (money-out only), `txn.geo_is_home` (money-out events that carry a geo), `counterparty.is_new` / `first_seen_days` / `confirmed_fraud` / `mins_since_beneficiary_add` (TRANSFER only; the last uses the latest earlier BENEFICIARY_ADD by the same customer with beneficiary.account_id == counterparty.account_id).
- Facts are computed only for events that reach step 4.

## Rule compiler (SESSION_START.config.rules and RULES_UPDATE.rules)
Target AST: `{"id", "when": cond, "then": {"decision", "reason", "freeze"}, "stop"}`, where cond = `{"fact","op","value"} | {"all":[...]} | {"any":[...]} | {"not":c}`.
1. **Cache** by sha256 of the text (process-wide).
2. **LLM** (Anthropic SDK, model `claude-sonnet-5-5` with `claude-haiku-5-5` as a fallback for speed, temperature 0, JSON tool or structured output). Compile all uncached rules of a ruleset **in parallel**, with a total budget of about 6 s. The system prompt (use prompt caching) contains: the full keyword table with each plain-English meaning, all of §1.7 (the comparison words gte/lte/gt/lt, neq vs not_in, "it is not the case that", "is missing or null", lists, quoted strings kept exactly, plain-word enums such as "elderly" → `ELDERLY`, "aged 60 or more" → `"60+"`, "sent by RTGS" → `RTGS`, named types such as "the number 1" or "the string \"7000\"", empty lists and groups), the outcome words, and both Night-0 examples with their expected ASTs. Tell the model: anything the table doesn't define must become a fact named `unknown.<slug>` (it reads as missing). Never approximate it with a nearby keyword or a different window.
3. **Verifier** in `verify.py`: ops are in the allowed set; every fact is a table keyword, an `event.*` path from the table, or `unknown.*`; decision and reason are in their enums; freeze is true only on DECLINE; depth ≤ 5; every digit sequence in the text appears as an int value and every double-quoted string appears verbatim (no extra literals); stop is a bool. On failure, retry once with the errors, then switch model.
4. **Deterministic parser fallback** (`parser.py`) for the common convention patterns. Use it when the API is unreachable, and as a cross-check: if parser and LLM both produce an AST and they disagree, run the LLM once more and take the majority.
5. Return 422 `COMPILATION_FAILED` only if everything fails. After a failed SESSION_START, the night runs with no rules (only the default). After a failed RULES_UPDATE, the previous ruleset stays. The 422 is stored for duplicates and takes the seq's turn.
6. Compile disabled rules too, in the background (cached for later), but never evaluate them or report their facts.

## Tests (must pass before deploy)
- `scripts/replay_night.py <file> <base_url>`: send the deliveries of a night JSON in file order (send `ooo` waves concurrently, in the listed order, staggered ≤100 ms), then diff status and body field by field (ignore `explanation`).
- `Night_Watch_Night_0.json` must match 100%.
- Write pytest suites with synthetic nights for: duplicates (before, during and after processing; with rules changed in between), PAYLOAD_MISMATCH, a dropped seq → gap give-up → a late copy gets STALE_SEQ, a rush of 30 concurrent withdrawals on one account (no overdraft), holds + verdicts (FRAUD release, LEGIT capture, internal credit, a repeated verdict, a verdict on a non-hold), hold capacity across an hour boundary, freeze then a later decline plus a credit into the frozen account, every 400 code, a 422 path (mock the LLM), each feature with window-edge cases (exactly W minutes, current-event inclusion, missing keys), operator type strictness (bool vs int, neq on missing, `not` over missing), several concurrent sessions isolated from each other, and a RULES_UPDATE whose new feature counts events from before the update.
- Unit-test the compiler on 30+ paraphrases you write yourself, following §1.7.

## Deploy
Use an always-on host (Railway, Fly.io, or a small VPS; **not** a free tier that sleeps or restarts, because in-memory nights would be lost). Use HTTPS, put the API key in an environment variable, and add an uptime monitor hitting `/health` for the 48 h window. Push to GitHub with a README that explains the architecture.

Work in this order: validation + sequencer + ledger (all deterministic) → facts and evaluator with hand-written ASTs → compiler → replay harness → tests → deploy. Report what passes and what doesn't.
