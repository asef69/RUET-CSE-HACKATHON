"""English rule text -> compiled rule (Rule Language 1.1, 1.7).

Order: process-wide cache -> optional fixture file -> LLM providers in order
(e.g. PUKU then Gemini) with a deterministic verifier and retries -> the
convention parser. Raises CompileError if a rule cannot be
compiled, which the session turns into 422 COMPILATION_FAILED.
"""
import asyncio
import hashlib
import json
import logging
import os
import re

from .keywords import DECISIONS, KNOWN, OPS, REASONS, keyword_table_text
from .parser import parse_rule

log = logging.getLogger("nightwatch.compiler")

# NW_MODELS="primary,fallback" pins the models. Left empty, the gateway's /models list is
# read once and the two best models for this task are picked by MODEL_PREFERENCE.
MODELS = [m.strip() for m in os.getenv("NW_MODELS", "").split(",") if m.strip()]
# Best first for exact, structured English->JSON translation under an 8 s limit.
# Matching ignores case and punctuation ("Opus 4.8", "anthropic/claude-opus-4.8" and
# "opus-4-8" all match "opus-4.8").
# PUKU offers Opus 4.8 (high reasoning), Puku-ai 2.8 and Puku-ai 2.7 (fast), an "auto"
# router and a Minimax safety fallback. Rule translation needs exactness, so Opus 4.8 is
# primary and Puku-ai 2.8 is the fallback.
MODEL_PREFERENCE = [
    "opus-4.8", "claude-opus-5-5", "opus",
    "puku-ai-2.8", "puku-2.8",
    "claude-sonnet-5-5", "claude-fable-5-2", "claude-sonnet",
    "gpt-5", "gemini-3", "gemini-2.5-pro", "gpt-4.1", "gpt-4o",
    "puku-ai-2.7", "puku-2.7", "puku",
    "deepseek", "qwen", "glm", "claude-haiku", "gemini", "llama",
]
# Never chosen unless nothing else is offered: routers pick per request, Minimax is
# PUKU's safety fallback.
MODEL_AVOID = ["auto", "routing", "router", "minimax",
               # not text-chat models (Gemini's list mixes these in)
               "tts", "image", "live", "embedding", "transcribe", "robotics", "computeruse",
               "banana", "customtools", "audio", "omni", "veo", "imagen", "lyria", "aqa"]
BUDGET_S = float(os.getenv("NW_COMPILE_BUDGET_S", "6.5"))
MAX_ATTEMPTS = 3


class CompileError(Exception):
    pass


_cache = {}


def _h(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_fixtures():
    path = os.getenv("NW_RULE_FIXTURES")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for text, rule in json.load(f).items():
                _cache[_h(text)] = rule


_load_fixtures()

SYSTEM = f"""You translate one spoken fraud rule of Byte City Bank into an exact JSON rule.

OUTPUT (call the tool emit_rule):
{{"when": condition, "then": {{"decision": D, "reason": R, "freeze": bool}}, "stop": bool}}
condition = {{"fact": keyword, "op": operator, "value": value}} | {{"all": [condition,...]}} | {{"any": [condition,...]}} | {{"not": condition}}
D in {list(DECISIONS)}. R in {list(REASONS)}. operators: {list(OPS)} (is_missing takes value null).

HOW THE DESK SPEAKS (always true):
- Facts are named by meaning; exactly one keyword below fits. Use that keyword verbatim.
- "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)" = the OUT features (f.out_*).
- Numbers appear in digits exactly; copy them as JSON integers. "Taka"/"minutes" may follow.
- Quoted strings ("Cash", "GROCERY") are copied exactly, case and Bangla kept, as JSON strings.
- Plain words for enums map to the single fitting value: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "online" -> event.entry_mode "ONLINE"; "a transfer" (as an event kind) -> event.type eq "TRANSFER" only when the text actually asks for the event type.
- "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over that whole group. "is missing or null" = is_missing.
- "is one of ..." = in, "is none of ..." = not_in (keep every element in order, even a single one). "contains any of these, ignoring case: ..." = contains_any.
- Booleans: true/false; null: null. If a type is named ("the number 1", "the string \\"7000\\"") use exactly that JSON type, even if it can never match.
- Empty lists/groups are said explicitly: "one of an empty list of values" -> in []; "all of an empty list of conditions" -> {{"all": []}}; "any of an empty list" -> {{"any": []}}.
- Grouping: "both A and B" / "all of these" / "N things" = all; "either A or B" / "any one of these" = any.
- "a transfer to a payee they have never paid before" = counterparty.is_new eq true.
- "SIM was swapped 60 minutes ago or less" = f.mins_since_sim_swap lte 60.
- Outcome words: approve/hold (for the analysts)/decline. Reasons: "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE.
- "freeze the account" -> freeze true (only on decline); otherwise false.
- "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.
- Every part of the condition is said, nothing else. Never add, drop or "fix" a condition, even if it looks like a mistake.
- If the text mentions something NO keyword defines (a risk score, a window the table does not have such as failed logins in 15 minutes, a field that does not exist), use the fact name "unknown.<short_slug>" for it, and put any number of that phrase in the slug (e.g. unknown.failed_logins_15m). Never approximate with a nearby keyword or a different window.
- Several features differ only in details. Match ALL of them to the text: the event kinds counted (e.g. f.last_memo = transfers only, f.last_out_memo = transfers or MFS cash-outs), the shared key (same account vs same customer vs same card vs same device vs same payee account), the window in minutes, whether the current event also counts (e.g. f.payers_60m does NOT count the current event, f.senders_to_cp_60m DOES; f.card_max_120m DOES, f.card_max_30m does NOT), and filters (failed vs successful logins, amount at least 10000, amount at most 100, new payees).
- "The amount" of the current event is event.amount; the customer's own profile values are event.customer.*.

KEYWORD TABLE:
{keyword_table_text()}

EXAMPLE
Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Rule: {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "then": {{"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}}, "stop": true}}

Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Rule: {{"when": {{"all": [{{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}}, {{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}]}}, "then": {{"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false}}, "stop": false}}
"""

TOOL = {
    "name": "emit_rule",
    "description": "Emit the compiled rule.",
    "input_schema": {
        "type": "object",
        "properties": {
            "when": {"type": "object"},
            "then": {"type": "object", "properties": {
                "decision": {"type": "string", "enum": list(DECISIONS)},
                "reason": {"type": "string", "enum": list(REASONS)},
                "freeze": {"type": "boolean"}}, "required": ["decision", "reason", "freeze"]},
            "stop": {"type": "boolean"},
        },
        "required": ["when", "then", "stop"],
    },
}


# ---------------- verifier ----------------
def _walk(cond, depth, errors, ints, strs, facts):
    if not isinstance(cond, dict):
        errors.append("condition is not an object")
        return
    if depth > 6:
        errors.append("nesting deeper than 5 levels")
    if "all" in cond or "any" in cond:
        k = "all" if "all" in cond else "any"
        if not isinstance(cond[k], list):
            errors.append(f"{k} must be a list")
            return
        for c in cond[k]:
            _walk(c, depth + 1, errors, ints, strs, facts)
        return
    if "not" in cond:
        _walk(cond["not"], depth + 1, errors, ints, strs, facts)
        return
    fact, op = cond.get("fact"), cond.get("op")
    if not isinstance(fact, str):
        errors.append(f"leaf without fact: {cond}")
        return
    facts.append(fact)
    if fact not in KNOWN and not fact.startswith("unknown."):
        errors.append(f"'{fact}' is not a keyword; use the exact keyword or unknown.<slug>")
    if op not in OPS:
        errors.append(f"bad operator {op}")
    v = cond.get("value")
    if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
        errors.append(f"{op} needs a list value")
    if op != "is_missing" and "value" not in cond:
        errors.append(f"leaf {fact} has no value")
    for x in (v if isinstance(v, list) else [v]):
        if type(x) is int:
            ints.append(x)
        elif isinstance(x, float):
            errors.append(f"value {x} must be an integer")
        elif isinstance(x, str):
            strs.append(x)


IMPLIED_CONSTANTS = {"f.dev_big_60m": 10000, "f.small_card_10m": 100}
_QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”')
# a whole integer: not part of a word, a decimal or an id; a trailing full stop is fine ("is 5.")
_NUM = re.compile(r"(?<![\w.])-?\d+(?!\w)(?!\.\d)")


def verify(rule, text):
    """Return (normalized_rule, structural_errors, literal_errors)."""
    errors, lit = [], []
    if not isinstance(rule, dict):
        return None, ["output is not an object"], []
    then = rule.get("then") or {}
    if then.get("decision") not in DECISIONS:
        errors.append("bad decision")
    if then.get("reason") not in REASONS:
        errors.append("bad reason")
    if type(rule.get("stop")) is not bool:
        errors.append("stop must be boolean")
    ints, strs, facts = [], [], []
    _walk(rule.get("when"), 1, errors, ints, strs, facts)
    if errors:
        return None, errors, []
    freeze = bool(then.get("freeze")) and then["decision"] == "DECLINE"
    norm = {"when": rule["when"],
            "then": {"decision": then["decision"], "reason": then["reason"], "freeze": freeze},
            "stop": rule["stop"]}
    # literal cross-check: every number / quoted string of the text appears, nothing extra
    quoted = [a or b for a, b in _QUOTED.findall(text)]
    bare = _QUOTED.sub(" ", text)
    text_nums = [int(n) for n in _NUM.findall(bare)]
    name_digits = {int(d) for f in facts for d in re.findall(r"\d+", f)}
    # thresholds that belong to a feature's own definition, said in the text with it
    name_digits |= {IMPLIED_CONSTANTS[f] for f in facts if f in IMPLIED_CONSTANTS}
    str_digits = {int(d) for s in strs for d in re.findall(r"\d+", s)}
    for n in text_nums:
        if n not in ints and n not in name_digits and n not in str_digits:
            lit.append(f"number {n} from the text is not in the rule")
    for n in ints:
        if n not in text_nums and str(n) not in quoted:
            lit.append(f"integer {n} does not appear in the text")
    for q in quoted:
        if q not in strs and not q.isdigit():
            lit.append(f'quoted string "{q}" is not in the rule exactly')
    low = bare.lower()
    if (not re.search(r"\b(approve|hold|decline)\b", low)
            or not any(p in low for p in REASON_PHRASES.values())):
        # Rule Language 1.7: every rule says its outcome with fixed words. Without them the
        # text is not a rule, and a model's "best guess" must never be installed (-> 422).
        return None, ["the text states no outcome (approve/hold/decline it as <reason>): not a rule"], []
    lit += _outcome_mismatches(norm, bare)
    return norm, [], lit


REASON_PHRASES = {"ACCOUNT_TAKEOVER": "account takeover", "MULE_ACTIVITY": "mule activity",
                  "SOCIAL_ENGINEERING_SCAM": "social engineering scam", "CARD_TESTING": "card testing",
                  "DORMANT_REACTIVATION": "dormant reactivation", "NONE": "no fraud reason"}


def _outcome_mismatches(rule, text):
    """The outcome is always said with fixed words (Rule Language 1.7): check them."""
    low = text.lower()
    out = []
    then = rule["then"]
    said_freeze = bool(re.search(r"\bfreez(e|ing)\b", low))
    if then["freeze"] and not said_freeze:
        out.append("freeze is true but the text never says to freeze the account")
    if said_freeze and then["decision"] == "DECLINE" and not then["freeze"]:
        out.append("the text says to freeze the account but freeze is false")
    said_stop = bool(re.search(r"don'?t check any further|do not check any further", low))
    said_continue = bool(re.search(r"keep checking", low))
    if said_stop != said_continue:  # exactly one is said
        if rule["stop"] != said_stop:
            out.append(f"stop must be {str(said_stop).lower()} (the text says "
                       f"{'don’t check any further rules' if said_stop else 'keep checking the rest'})")
    if not re.search(rf"\b{then['decision'].lower()}\b", low):
        out.append(f"decision {then['decision']} is not the outcome word the text uses")
    phrase = REASON_PHRASES.get(then["reason"])
    if phrase and phrase not in low:
        out.append(f"reason {then['reason']} is not said in the text")
    return out


# ---------------- LLM providers ----------------
# Providers are tried in order; the first that answers wins, and the parser is the last
# resort. Configure an ordered chain:
#   NW_PROVIDERS=puku,gemini
#   NW_PUKU_API_KEY=...      (kind, base URL and fallback model have PUKU defaults)
#   NW_GEMINI_API_KEY=...    (kind, base URL have Gemini defaults)
#   optional per provider: NW_<NAME>_KIND (anthropic|openai), NW_<NAME>_BASE_URL,
#                          NW_<NAME>_MODELS (primary,fallback), NW_<NAME>_FALLBACK_MODELS
# Without NW_PROVIDERS, the single provider of NW_LLM_PROVIDER / NW_LLM_API_KEY /
# NW_LLM_BASE_URL / NW_MODELS is used (the older configuration).
PROVIDER = os.getenv("NW_LLM_PROVIDER", "openai").lower()
API_KEY = os.getenv("NW_LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY")
BASE_URL = os.getenv("NW_LLM_BASE_URL") or None
# Used when a gateway has no model list (PUKU's SDK example uses puku-ai-2.8).
FALLBACK_MODELS = [m.strip() for m in os.getenv("NW_FALLBACK_MODELS", "puku-ai-2.8").split(",")
                   if m.strip()]
# Circuit breaker: after a provider fails at the connection / account level, skip it for a
# while, so an offline gateway costs nothing per request and is retried later by itself.
DOWN_COOLDOWN_S = float(os.getenv("NW_LLM_DOWN_COOLDOWN_S", "30"))

PROVIDER_DEFAULTS = {  # name -> (kind, base URL, fallback models)
    "puku": ("anthropic", "https://agent.sdk.puku.sh", ["puku-ai-2.8"]),
    "gemini": ("openai", "https://generativelanguage.googleapis.com/v1beta/openai", []),
    "anthropic": ("anthropic", None, []),
    "openai": ("openai", "https://api.openai.com/v1", []),
}
JSON_ONLY = ("\n\nReply with ONLY the JSON object of the rule "
             '({"when": ..., "then": {...}, "stop": ...}), no prose, no code fence.')


def _split(v):
    return [m.strip() for m in (v or "").split(",") if m.strip()]


def _is_connection_error(e):
    names = {c.__name__ for c in type(e).__mro__}
    return bool(names & {"APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout",
                         "TransportError", "SSLError", "OSError", "TimeoutException"})


def _status_of(e):
    status = getattr(e, "status_code", None)
    if status is None and getattr(e, "response", None) is not None:
        status = getattr(e.response, "status_code", None)
    return status if isinstance(status, int) else None


def _is_provider_error(e):
    """Errors that mean "this provider can't serve us right now", not "bad attempt"."""
    if _is_connection_error(e):
        return True
    s = _status_of(e)
    return s is not None and (s in (401, 402, 403, 404, 429) or s >= 500)


def _messages(text, feedback):
    msgs = [{"role": "user", "content": f"Rule text:\n{text}"}]
    if feedback:
        msgs.append({"role": "assistant", "content": f"Previous attempt: {json.dumps(feedback[0])}"})
        msgs.append({"role": "user", "content": "That attempt has problems:\n- "
                     + "\n- ".join(feedback[1]) + "\nRe-read the text and emit the corrected rule."})
    return msgs


class Provider:
    def __init__(self, name, kind, key, base_url, models, fallback_models):
        self.name, self.kind, self.key = name, kind, key
        self.base_url = base_url or None
        self.models = list(models)            # pinned or discovered (primary, fallback)
        self.fallback_models = list(fallback_models)
        self.client = None
        self.down_until = 0.0
        self.lock = None
        # learned gateway quirks; "reasoning" is sent as reasoning_effort when set
        self.gw = {"tools": True, "temperature": True, "max_key": "max_tokens",
                   "json_mode": False, "reasoning": None}
        if name == "gemini":
            # Gemini's OpenAI layer empties free-form object fields in tool calls (our
            # condition tree), so ask for plain JSON; low thinking keeps answers in budget.
            self.gw.update(tools=False, json_mode=True,
                           reasoning=os.getenv("NW_GEMINI_REASONING", "low") or None)

    def __repr__(self):
        return f"<{self.name}:{self.kind} {self.base_url or 'default'}>"

    def available(self):
        return bool(self.key) and asyncio.get_running_loop().time() >= self.down_until

    def mark_down(self, e):
        self.down_until = asyncio.get_running_loop().time() + DOWN_COOLDOWN_S
        log.warning("provider %s unavailable (%s); skipping it for %.0fs",
                    self.name, str(e)[:160], DOWN_COOLDOWN_S)

    def get_client(self):
        if self.client is None:
            if self.kind == "openai":
                import httpx
                self.client = httpx.AsyncClient(
                    base_url=(self.base_url or "https://api.openai.com/v1").rstrip("/"),
                    headers={"Authorization": f"Bearer {self.key}"}, timeout=BUDGET_S)
            else:
                import anthropic
                # No SDK retries: a dead gateway must fail in milliseconds so the next
                # provider (or the parser) still answers inside the 8 s request limit.
                self.client = anthropic.AsyncAnthropic(api_key=self.key, base_url=self.base_url,
                                                       max_retries=0, timeout=BUDGET_S)
        return self.client

    async def ensure_models(self):
        if self.models:
            return self.models
        self.lock = self.lock or asyncio.Lock()
        async with self.lock:
            if self.models:
                return self.models
            try:
                if self.kind == "openai":
                    r = await self.get_client().get("/models")
                    r.raise_for_status()
                    ids = [m.get("id") for m in r.json().get("data", [])]
                else:
                    ids = [m.id async for m in self.get_client().models.list()]
            except Exception as e:
                if _is_connection_error(e) or _status_of(e) in (401, 403):
                    raise
                if not self.fallback_models:
                    raise CompileError(f"{self.name}: no model list and no fallback model ({e})")
                log.info("%s: no model list (%s); using %s", self.name, e, self.fallback_models)
                return self.fallback_models  # not stored: discovery is retried later
            ids = [i.split("/", 1)[1] if isinstance(i, str) and i.startswith("models/") else i
                   for i in ids]  # Gemini lists "models/<id>"
            self.models.extend(pick_models(ids) or self.fallback_models)
            log.info("%s: auto-selected models %s (from %d offered)", self.name, self.models, len(ids))
            if not self.models:
                raise CompileError(f"{self.name}: offers no models")
            return self.models

    # ----- one request -----
    def _openai_payload(self, model, text, feedback):
        gw = self.gw
        payload = {"model": model, gw["max_key"]: 2000,
                   "messages": [{"role": "system", "content": SYSTEM + ("" if gw["tools"] else JSON_ONLY)}]
                   + _messages(text, feedback)}
        if gw["temperature"]:
            payload["temperature"] = 0
        if gw["reasoning"]:
            payload["reasoning_effort"] = gw["reasoning"]
        if gw["json_mode"] and not gw["tools"]:
            payload["response_format"] = {"type": "json_object"}
        if gw["tools"]:
            payload["tools"] = [{"type": "function", "function": {
                "name": TOOL["name"], "description": TOOL["description"],
                "parameters": TOOL["input_schema"]}}]
            payload["tool_choice"] = {"type": "function", "function": {"name": TOOL["name"]}}
        return payload

    async def _ask_openai(self, model, text, feedback):
        gw = self.gw
        for _ in range(4):
            r = await self.get_client().post("/chat/completions",
                                             json=self._openai_payload(model, text, feedback))
            if r.status_code in (400, 422):
                err = r.text.lower()
                if "max_tokens" in err and gw["max_key"] == "max_tokens":
                    gw["max_key"] = "max_completion_tokens"
                elif "temperature" in err and gw["temperature"]:
                    gw["temperature"] = False
                elif gw["reasoning"] and ("reasoning" in err or "thinking" in err):
                    gw["reasoning"] = None
                elif gw["json_mode"] and ("response_format" in err or "json" in err):
                    gw["json_mode"] = False
                elif gw["tools"] and ("tool" in err or "function" in err):
                    gw["tools"] = False
                else:
                    break
                log.info("%s rejected a parameter; retrying with %s", self.name, gw)
                continue
            break
        r.raise_for_status()
        msg = r.json()["choices"][0]["message"]
        for call in msg.get("tool_calls") or []:
            return json.loads(call["function"]["arguments"])
        content = msg.get("content") or ""
        if isinstance(content, list):  # some gateways return content parts
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        m = re.search(r"\{.*\}", content, re.S)  # gateway without tool support
        if m:
            return json.loads(m.group(0))
        raise CompileError("model returned no rule")

    async def ask(self, model, text, feedback):
        if self.kind == "openai":
            return await self._ask_openai(model, text, feedback)
        kwargs = dict(model=model, max_tokens=2000,
                      system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                      tools=[TOOL], tool_choice={"type": "tool", "name": "emit_rule"},
                      messages=_messages(text, feedback))
        try:
            resp = await self.get_client().messages.create(temperature=0, **kwargs)
        except Exception as e:  # some models reject temperature
            if "temperature" not in str(e):
                raise
            resp = await self.get_client().messages.create(**kwargs)
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                return block.input
        raise CompileError("model returned no tool call")


def _load_providers():
    names = [n.strip().lower() for n in os.getenv("NW_PROVIDERS", "").split(",") if n.strip()]
    provs = []
    for n in names:
        up = n.upper()
        key = os.getenv(f"NW_{up}_API_KEY")
        if not key or "your-" in key or "<" in key:
            log.warning("CONFIG: provider %s has no NW_%s_API_KEY; skipped", n, up)
            continue
        kind, url, fb = PROVIDER_DEFAULTS.get(n, ("openai", None, []))
        provs.append(Provider(
            n, (os.getenv(f"NW_{up}_KIND") or kind).lower(), key,
            os.getenv(f"NW_{up}_BASE_URL") or url,
            _split(os.getenv(f"NW_{up}_MODELS")),
            _split(os.getenv(f"NW_{up}_FALLBACK_MODELS")) or fb))
    if not names and API_KEY:
        provs.append(Provider("llm", PROVIDER, API_KEY, BASE_URL, MODELS, FALLBACK_MODELS))
    return provs


PROVIDERS = _load_providers()
for _prov in PROVIDERS:
    # Build clients (and import their SDKs) at startup, not on the first rule: a lazy
    # import blocks the event loop for seconds and made the first compile time out.
    try:
        _prov.get_client()
    except Exception as _e:  # missing SDK etc.: that provider will just fail over
        log.warning("CONFIG: could not create client for %s: %s", _prov.name, _e)
if not API_KEY and PROVIDERS:
    API_KEY = PROVIDERS[0].key  # "some LLM is configured" for callers that check API_KEY


def config_problems():
    """Human-readable problems with the LLM configuration (empty list = looks fine)."""
    out = []
    if not PROVIDERS:
        out.append("no LLM provider has an API key: rules will only compile through the fallback parser")
    for p in PROVIDERS:
        if p.kind == "openai" and (not p.base_url or "<" in p.base_url or "your-gateway" in p.base_url):
            out.append(f"{p.name}: base URL is not set to the gateway's real URL")
        if any("<" in m or m in ("primary-model", "fallback-model") for m in p.models):
            out.append(f"{p.name}: model names are still placeholders")
    return out


for _p in config_problems():
    log.warning("CONFIG: %s", _p)
log.info("LLM provider chain: %s -> parser", " -> ".join(p.name for p in PROVIDERS) or "(none)")


def pick_models(available):
    """Choose (primary, fallback) from a gateway's model ids by MODEL_PREFERENCE."""
    def norm(s):
        return re.sub(r"[^a-z0-9]", "", s.lower())

    ids = [m for m in available if isinstance(m, str)]
    good = [m for m in ids if not any(a in norm(m) for a in MODEL_AVOID)]
    ranked = []
    for pref in MODEL_PREFERENCE:
        p = norm(pref)
        hits = sorted((m for m in good if p in norm(m) and m not in ranked), reverse=True)
        ranked += hits  # reverse sort puts newer versions / dated ids first
    ranked += [m for m in good if m not in ranked]
    ranked += [m for m in ids if m not in ranked]  # avoided ones only as a last resort
    return ranked[:2]


def llm_available():
    if PROVIDERS:
        return any(p.available() for p in PROVIDERS)
    return bool(API_KEY)


async def _compile_with(p, text):
    try:
        models = await p.ensure_models()
    except CompileError:
        raise
    except Exception as e:
        if _is_provider_error(e):
            p.mark_down(e)
        raise CompileError(f"{p.name}: {e}")
    best, feedback, last_err = None, None, None
    for attempt in range(MAX_ATTEMPTS):
        model = models[min(attempt // 2, len(models) - 1)]
        try:
            raw = await p.ask(model, text, feedback)
        except CompileError as e:
            last_err = e
            continue
        except Exception as e:
            last_err = e
            if _is_provider_error(e):
                p.mark_down(e)
                break
            log.warning("%s call failed (%s): %s", p.name, model, e)
            continue
        norm, errors, lit = verify(raw, text)
        if norm is not None and not lit:
            return norm
        if norm is not None:
            best = norm
        feedback = (raw, errors or lit)
        log.info("%s attempt %d rejected: %s", p.name, attempt + 1, errors or lit)
    if best is not None:  # structurally valid; literal check unsure -> better than a 422
        return best
    raise CompileError(f"{p.name}: could not compile rule: {last_err}")


async def compile_text(text, deadline=None):
    """Try each available provider in order; the first good answer wins (and is cached)."""
    key = _h(text)
    if key in _cache:
        return _cache[key]
    loop = asyncio.get_running_loop()
    live = [p for p in PROVIDERS if p.available()]
    errors = []
    for i, p in enumerate(live):
        remaining = (deadline - loop.time()) if deadline else BUDGET_S
        if remaining <= 0.05:
            break
        # leave time for the providers after this one if this one hangs
        share = remaining if i == len(live) - 1 else max(remaining * 0.5, remaining - 3.0)
        try:
            rule = await asyncio.wait_for(_compile_with(p, text), share)
        except asyncio.TimeoutError:
            errors.append(f"{p.name}: timed out after {share:.1f}s")
            log.warning("provider %s timed out; trying the next one", p.name)
            continue
        except CompileError as e:
            errors.append(str(e))
            continue
        if i > 0:
            log.info("rule compiled by fallback provider %s", p.name)
        _cache[key] = rule
        return rule
    raise CompileError("; ".join(errors) or "no LLM provider available")


async def _compile_one(text, deadline):
    """LLM providers in order; on failure or timeout the deterministic convention parser."""
    loop = asyncio.get_running_loop()
    llm_err = None
    if llm_available():
        try:
            return await asyncio.wait_for(compile_text(text, deadline),
                                          max(0.05, deadline - loop.time()))
        except TypeError:  # a compile_text replaced by a one-argument stand-in (tests)
            try:
                return await asyncio.wait_for(compile_text(text), max(0.05, deadline - loop.time()))
            except Exception as e:
                llm_err = e
        except Exception as e:  # timeout, network, CompileError
            llm_err = e
    else:
        llm_err = CompileError("no API key configured" if not PROVIDERS and not API_KEY
                               else "all providers marked down")
    rule = parse_rule(text)
    if rule is not None:
        norm, errors, lit = verify(rule, text)
        if norm is not None and not lit:
            log.warning("LLM unavailable (%s); used the convention parser", str(llm_err)[:200])
            return norm
    raise CompileError(f"could not compile rule ({llm_err}): {text[:80]}")


async def compile_ruleset(ruleset, budget=None):
    """Compile every enabled rule in parallel within `budget` seconds.

    Returns {rule_id: compiled}. Disabled rules are compiled in the background
    so a later RULES_UPDATE that enables them hits the cache.
    """
    budget = BUDGET_S if budget is None else min(BUDGET_S, budget)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.5, budget)
    rules = [r for r in ruleset.get("rules", []) if r.get("enabled")]
    for r in ruleset.get("rules", []):
        if not r.get("enabled") and llm_available() and _h(r.get("text", "")) not in _cache:
            t = loop.create_task(compile_text(r["text"]))
            _background.add(t)
            t.add_done_callback(_background.discard)
            t.add_done_callback(lambda t: t.cancelled() or t.exception())  # silence
    if not rules:
        return {}
    results = await asyncio.gather(*(_compile_one(r["text"], deadline) for r in rules),
                                   return_exceptions=True)
    for res in results:
        if isinstance(res, BaseException):
            raise res if isinstance(res, CompileError) else CompileError(str(res))
    return {r["id"]: res for r, res in zip(rules, results)}


_background = set()
