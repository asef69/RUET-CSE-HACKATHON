# Night Watch: demo video script (about 4½ minutes)

**Before you record**
- Open https://night-watch-juej.onrender.com/health in a browser once, so the service is awake.
- Open a PowerShell window in the project folder, with a large font.
- Have these open in tabs: the GitHub repo, the Render logs page, and VS Code with `app/`.
- Every command below has been tested and gives the output shown.

---

## 1. Hook (0:00–0:20)
**Screen:** title slide, or the repo page.

> "Hi, I'm [name]. This is Night Watch, our real-time fraud rule engine for Byte City.
> It takes bank events one at a time, applies fraud rules written in plain English, and answers
> approve, hold or decline within 8 seconds, even when events arrive late, duplicated or out of order."

## 2. The problem (0:20–0:50)
**Screen:** scroll the problem statement, sections 5–10.

> "Every night is a session of numbered events: money in, money out, logins, SIM swaps, analyst verdicts.
> The rules arrive as English sentences and can change in the middle of the night.
> So there are three hard parts: turning English into exact logic, keeping a correct ledger
> when the network delivers events in the wrong order, and doing all of it within the time limit."

## 3. Architecture (0:50–1:50)
**Screen:** VS Code, clicking through the `app/` files while you talk.

> "It's a FastAPI service with one worker and everything in memory, so there's no database round trip.
>
> - `main.py` validates each request. Bad input gets a 400 and never changes any state.
> - `session.py` is one object per night. Its **sequencer** holds events that arrive early and
>   releases them in order. If an event is missing for 1.5 seconds, a gap timer gives up on it,
>   so a late copy gets 409 STALE_SEQ. A duplicate gets exactly the same answer again.
> - Then the **pipeline** from the spec: money in, frozen check, funds, rules, analyst hold capacity
>   by Dhaka time, freeze, apply.
> - `facts.py` computes features like 'payments from this device in the last 10 minutes' from the
>   night's history, so a rule added at 3 a.m. still sees the whole night.
> - `evaluator.py` uses strictly typed operators: a missing value makes every comparison false
>   except `is_missing`.
>
> One worker on asyncio means two requests can never race on the ledger."

## 4. English rules to logic (1:50–2:50)
**Screen:** `app/compiler.py` (the provider chain and `verify`), then `tests/test_r_ato_02_rewordings.py`.

> "Rules are compiled into a small condition tree. We try LLM providers in order: PUKU first,
> then Google Gemini. If a provider fails, it's skipped for 30 seconds and the next one answers.
>
> We never trust the model blindly. A deterministic **verifier** checks every answer: only known
> facts and operators, every number and quoted value from the sentence present in the rule,
> and the outcome words (freeze, stop, decision, reason) matching the text. A wrong answer is sent back
> with the errors for a retry.
>
> If every LLM is down, a **built-in parser** compiles the rule language's fixed phrasings itself.
> Its golden rule: refuse rather than guess. Here's one rule written ten different ways.
> The parser gets nine exactly right and refuses one, and a test makes sure it can never
> silently drop part of a condition."

## 5. Live demo (2:50–3:50)
**Screen:** PowerShell.

> "This is the live deployment on Render."

```powershell
curl.exe -s https://night-watch-juej.onrender.com/health
```
Output: `{"status":"ok"}`

> "Bad input is rejected without changing any state:"

```powershell
curl.exe -s -X POST -H "Content-Type: application/json" --data "{oops" https://night-watch-juej.onrender.com/decide
```
Output: `{"error":"MALFORMED_JSON"}`

> "Now the official Night 0, sent to the live service with events 3 and 4 swapped:"

```powershell
.venv\Scripts\python scripts\replay_night.py problem_set\Night_Watch_Night_0.json https://night-watch-juej.onrender.com
```
Output: `ok seq 1 … ok seq 7`, then **`7/7 deliveries match`**

> "Every decision, reason, matched rule and fact matches the expected answers."

**Screen:** the Render logs.

> "And here's the fallback working in production: PUKU's endpoint isn't live yet, Gemini was busy,
> so the parser compiled the rules, and the answers were still correct."

```powershell
.venv\Scripts\python -m pytest -q tests
```
Output: **`139 passed`**

## 6. Design choices (3:50–4:20)
**Screen:** README, the "Organizer clarifications" section.

> "A few deliberate choices:
> - when several rules match, the strictest decision wins (DECLINE over HOLD over APPROVE),
>   and reason codes come from the rules that made that decision;
> - every request answers inside its own 8-second budget, including rule compiling;
> - API keys live only in the host's settings, never in git;
> - a GitHub Actions ping every 5 minutes keeps the free instance awake for the whole 48-hour window."

## 7. Close (4:20–4:35)
**Screen:** the repo page.

> "Night Watch is accurate, tolerates network disorder, and never lets a flaky AI provider
> turn into a wrong decision. Thanks for watching."

---

**If you're short on time (about 2 minutes):** do sections 1, 3 (just the sequencer and pipeline lines),
4 (just the verifier and parser), and 5 (the Night 0 replay only), then 7.
