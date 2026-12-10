# Night Watch: Analysis, Architecture, and Comparison with Gemini

Sources: `problem_set/Night_Watch_Problem_Statement.pdf`, `problem_set/Night_Watch_Rule_Language.pdf`, `problem_set/Night_Watch_Night_0.json` (practice night P-03). The ready-to-paste build prompt is in [CLAUDE_BUILD_PROMPT.md](CLAUDE_BUILD_PROMPT.md).

---

## 1. Problem overview (how I'd explain it to a judge)

**In one line:** build a deployed HTTPS service that acts as Byte City Bank's real-time fraud rule engine. It replays simulated "nights" of banking events and must return the one correct, deterministic JSON answer for every event.

**What the grader does**
- Calls `GET /health` (waits up to 90 s for a 200 `{"status":"ok"}`), then streams many small nights to `POST /decide`. Several nights run at the same time.
- Each night has its own `session_id` and events `seq = 1..N`. `seq 1` is always `SESSION_START` (config, accounts with opening balances, hold capacity, gap timeout, opening ruleset). `seq N` is `SESSION_END`. The grader waits for the ACK of `SESSION_START` before it sends anything else.
- Event types: LOGIN, SIM_SWAP, DEVICE_CHANGE, PASSWORD_RESET, BENEFICIARY_ADD (non-money); TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY (money out); SALARY_CREDIT, REMITTANCE_IN (money in); ANALYST_VERDICT; RULES_UPDATE; SESSION_START/END.

**What the service must do for every event**
1. **Put it in order.** Delivery is messy. Events can arrive out of order (waves staggered by at most 100 ms), duplicated, invalid, or never. The service rebuilds `seq` order itself and waits at most `gap_timeout_ms` (1500 ms) for a missing seq before giving up that slot. A late copy of a given-up seq (it arrives 4 s or more later) gets `409 STALE_SEQ`. A duplicate gets exactly the first answer, even if the rules have changed since. The same seq with a different payload gets `409 PAYLOAD_MISMATCH`.
2. **Keep the books.** Track available balances, holds (reserved money), freezes (permanent for the night), internal transfers (credit the receiver), analyst verdicts (FRAUD releases a hold, LEGIT captures it), confirmed-fraud payees, and hourly analyst hold capacity on the Dhaka clock.
3. **Compile spoken rules.** Each rule's condition, outcome and stop flag arrive as one free-form English sentence. You map every phrase to a keyword in the published Keyword Table and rebuild an exact AST (`all / any / not` plus `fact op value` leaves). A `RULES_UPDATE` replaces the whole ruleset mid-night. New features must see the whole night's history, including events from before the update.
4. **Decide through a fixed pipeline:** money in → credit and APPROVE; frozen → DECLINE `ACCOUNT_FROZEN`; funds too low → DECLINE `INSUFFICIENT_FUNDS`; rule engine; hold capacity (an over-capacity HOLD becomes APPROVE `HOLD_CAPACITY_EXCEEDED`); freeze (a final DECLINE with a matched freeze rule); apply the money effect and store the answer.
5. **Answer with exact fields:** `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, `facts` (every built-in fact and feature that an *enabled* rule reads, with `null` when missing, and never `event.*`), and `explanation`. Non-money events always get `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
6. **Validate:** return 400 `MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE / UNKNOWN_SESSION / UNKNOWN_ACCOUNT`. An invalid event changes nothing and does not use up its seq. `422 COMPILATION_FAILED` is never the right answer, but it does take its seq's turn.

**Constraints that drive the design**
- 8 s per request, and that includes time spent waiting for a missing seq and time spent compiling rules. Rush hour can bring about 30 concurrent requests.
- The service must stay up through the 48 h evaluation window. A free tier is fine, but **state is in memory per night**, so the host must not sleep or restart in the middle of a night.
- Scoring (100 marks): Facts & features 18, Rule engine 14, Concurrency 12, Out-of-order 12, Consequences/Taka 12, Ledger 10, Idempotency 9, Validation 7, Isolation 6. Grading is "against your own night": after a mistake, each later answer is judged against what a correct service would say from your state. Enforcing the official rules exactly scores the full Taka mark. Adding your own fraud checks makes answers wrong.

**What Night 0 confirms**
- Seq 3 and 4 arrive as `[4, 3]` (an out-of-order wave). Both get ACK.
- At seq 6 (TRANSFER 15000, 23:20), ruleset R-2 is live. R-ATO-02 fails because 15000 < 50000 and `f.out_count_10m = 0`. R-ATO-03 matches: two failed logins at 22:40 and 23:03 fall in the inclusive window [22:35, 23:20], and the SIM swap was 15 min earlier. Result: HOLD, `balance_after` = 80000 − 15000 = 65000.
- **`facts` lists all four facts read by enabled rules**, including `f.out_count_10m`, which sits inside an `any` branch that never decided the outcome. So compute every referenced fact; don't stop early.

---

## 2. System architecture

```
                 GET /health        POST /decide
                      │                  │
┌─────────────────────▼──────────────────▼────────────────────────────┐
│ L1  HTTP layer (FastAPI + Uvicorn, ONE worker, asyncio)             │
│     raw body → JSON parse → Validator (pure, stateless checks)      │
│     → 400 errors returned here; nothing is stored                   │
└──────────────────────────────┬──────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ L2  Session registry  dict[session_id → Session]                    │
│     UNKNOWN_SESSION / UNKNOWN_ACCOUNT checks (need session config)  │
└──────────────────────────────┬──────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ L3  Sequencer (one per session)                                     │
│     processed{seq→(payload_canon, status, body)}  given_up{seq}     │
│     pending{seq→(payload, Future)}  next_seq  in_flight  gap timer  │
│     dedupe / mismatch / stale → reorder buffer → serial drain loop  │
└───────────────┬───────────────────────────────────┬─────────────────┘
                │ SESSION_START / RULES_UPDATE      │ every other event
                ▼                                   ▼
┌──────────────────────────────┐   ┌──────────────────────────────────┐
│ L4  Rule compiler            │   │ L5  Bank engine                  │
│  a) cache: hash(text)→AST    │   │  pipeline steps 1–7              │
│  b) deterministic parser     │   │  FactEngine (built-ins + f.*)    │
│     (Night-0 conventions)    │   │   over History + indexes         │
│  c) LLM (temp 0, JSON) with  │   │  Evaluator (strict typing)       │
│     the keyword table        │   │  Ledger: balances, holds, freezes│
│  d) AST verifier + retry     │   │  HoldCapacity[dhaka date,hour]   │
│  e) 422 only if all fail     │   │  Verdict resolver, fraud payees  │
└──────────────────────────────┘   └──────────────────────────────────┘
                               │
                    History (append-only, seq order)
                    indexes by account / customer / card / device / payee
```

### Why each piece exists

**L1: one process, one worker, in-memory state.** Each night is small, short-lived and isolated. A database adds latency, locking and failure modes but no correctness. With a single asyncio worker, the code between two `await` points is atomic. Ledger updates never race, which covers the 12 Concurrency marks with no locks on the money path. More workers would split the memory and break idempotency and ordering. Python gives you unlimited-size integers (numbers can exceed 32 bits), `unicodedata` NFC for Bangla `contains_any`, and fixed +06:00 time arithmetic. (Any language works. Node or Go with the same design is fine.)

**Validation before sequencing.** A 400 must not use up a seq or change state. So structural checks (JSON, required fields, types, enums, timestamp format, positive integer amount, `bool` is not `int`) run before the request touches the sequencer. UNKNOWN_SESSION and UNKNOWN_ACCOUNT need the session config, but they are still pure lookups that change nothing.

**L3: the sequencer is the heart of the out-of-order, idempotency and validation marks.**
- `processed[seq]` holds the first answer, including a 422. A duplicate with an identical canonical payload replays that answer; a different payload gets 409 `PAYLOAD_MISMATCH`. The same check applies while the first copy is still waiting in `pending`: the duplicate awaits the same Future.
- `seq < next_seq` and not processed (it was given up) → 409 `STALE_SEQ`.
- Otherwise the event parks in `pending` with a Future. A drain loop runs `next_seq` while it is present, one event at a time.
- **Gap timer:** it is armed only when `next_seq` is absent and *nothing is in flight*. When it fires after `gap_timeout_ms`, it gives up every seq from `next_seq` up to `min(pending)` and drains. It must not fire while a RULES_UPDATE is compiling. Otherwise a slow LLM call would give up the following events.
- Why Futures instead of polling: the request that completes a wave releases the whole chain in microseconds, and each HTTP handler simply awaits its own result well inside 8 s.

**L4: hybrid rule compiler.** This is the single biggest risk. A mistranslated rule costs marks on every event it touches, across Rule engine, Facts and Taka. Wording is free, so a regex-only parser is brittle. But the desk follows strict conventions (exact comparison phrases, quoted strings, outcome words, "don't check any further rules" / "keep checking the rest"), which makes an LLM *plus* a verifier very reliable:
- Cache by rule-text hash. Repeated texts across updates and nights compile in 0 ms.
- Compile all rules of a ruleset in parallel with a fast, current model (for example `claude-sonnet-5-5`, or `claude-haiku-5-5` for speed), temperature 0, structured JSON output. Put the full keyword table and the §1.7 conventions in a cached system prompt.
- Verifier: allowed operators only; keywords from the table, or a deliberately unknown name (which reads as missing); `freeze` only on DECLINE; reason in the enum; integer values kept as integers. Every number and every quoted string in the text must appear in the AST, and nothing extra. On failure, retry once with the error fed back, then try a second model. Return 422 only as a last resort, because 422 is never the right answer.
- Also compile disabled rules lazily. They don't run, but a later update may enable the same text.

**L5: bank engine.** It implements §10.2 exactly. **FactEngine** computes facts on demand from the append-only history (with per-key indexes) rather than from running counters. That way a feature first read after a RULES_UPDATE still sees the whole night, which the spec requires. Nights are tiny, so each scan takes microseconds. Every feature row is coded from the keyword table, with its exact key, event types, filter, inclusive window `[t−W, t]`, whether the current event counts, and its empty value (0 or missing).

**Deployment.** Use an always-on instance (Railway, Fly.io, a small VPS, or Render paid). A free tier that sleeps or restarts erases the nights in progress. A cold start before the first night is fine (90 s). Add an external uptime ping for the 48 h window.

**Assumption to flag.** The PDFs don't spell out how several matched non-stop rules combine into one decision. I chose: decision = the most severe matched (DECLINE > HOLD > APPROVE); `reason_codes` = matched rules' reasons in evaluation order, without duplicates; the default only when nothing matched. Put this in one function so it's easy to change.

---

## 3. Comparison with Gemini's architecture

| Area | Gemini | Mine | Verdict |
|---|---|---|---|
| Runtime | FastAPI + Uvicorn, 1 worker, asyncio, in-memory | Same | **Match** |
| Validation first, 400 changes no state or seq | Yes | Yes | **Match** |
| Session registry, isolation | dict of SessionActor | dict of Session | **Match** |
| Sequencer: processed cache, pending + Futures, gap timer → skip to min(pending), STALE_SEQ, PAYLOAD_MISMATCH incl. while pending | Yes | Yes | **Match** |
| Gap timer must not fire while a RULES_UPDATE is compiling | Mentions compiling inside the drain step | Explicit rule: arm the timer only when nothing is in flight | Mine is more explicit; it's an easy bug to miss |
| History: append-only log + indexes, features computed on demand | Yes | Yes | **Match** |
| Rule compiler | LLM (structured output) + hash cache + AST verifier + retry/escalate + 422 fallback | Same, plus a deterministic convention parser and a check that every number and quoted string appears in the AST | Same core idea; mine adds an offline-safe fallback and a stronger cross-check |
| Model suggestion | `claude-haiku-4-5`, `gpt-4o-mini`, `gemini-2.5-flash` | Current models: `claude-sonnet-5-5` / `claude-haiku-5-5` | Gemini's names are outdated |
| Disabled rules | Skip compiling them | Compile lazily (cheap) so a later update that enables them is cached | Minor |
| Multi-rule aggregation | Most severe decision; dedupe reasons; *drop NONE if any fraud reason* | Most severe; dedupe reasons in order; flagged as an assumption | Gemini's "drop NONE" is invented, not in the PDFs. Both are guesses, so keep them configurable |
| `facts` | All facts read by enabled rules; unknown names omitted | Same, and Night 0 confirms short-circuited facts are still reported | **Match** |
| Validation order | MISSING → UNKNOWN_TYPE → INVALID → SESSION → ACCOUNT | Same order works; the spec says each invalid event has exactly one problem, so order rarely matters | **Match** |
| Hosting risk | Says a free tier is fine | Warns that sleep or restart wipes in-memory nights; use always-on hosting + an uptime ping | Mine covers a real failure mode |

**Bottom line:** the two architectures are essentially the same design: a single-worker async service with in-memory per-session actors, a Future-based reorder buffer, an append-only history with on-demand features, and an LLM rule compiler guarded by a verifier. The differences are refinements: gap-timer behaviour during compilation, hosting persistence, current model names, and not inventing aggregation rules such as Gemini's "drop NONE".
