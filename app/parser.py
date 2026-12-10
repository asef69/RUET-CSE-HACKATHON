"""Deterministic fallback for the rule compiler (Rule Language 1.7 conventions).

Used only when the LLM is unreachable, too slow or returns nothing usable. It
returns a rule dict, or None when it is not confident. A rule it returns still
goes through compiler.verify (every number / quoted string must be accounted for).

Approach:
  1. mask quoted strings (they may contain any word or punctuation);
  2. read the outcome from the fixed outcome words;
  3. cut out the condition and mask fixed phrases that contain "and"/"or"
     ("50000 or more", "is missing or null", lists of event kinds, lists of values);
  4. recursive descent over the grouping words (both/either/all of these/N things/
     it is not the case that);
  5. map every leaf to a keyword: features are matched by their attributes
     (aggregate, event kinds, shared key, window, current-event, filter), taken from
     keywords.FEATURES itself; built-ins and event fields by phrase patterns.
"""
import re

from .keywords import FEATURES, OUT4

REASON_WORDS = [
    ("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE"),
]


class _Fail(Exception):
    pass


# ---------------------------------------------------------------- outcome
def _decision(text):
    """The decision word of the outcome: "decline it" beats a bare "hold" ("if all three hold")."""
    return (re.search(r"\b(approve|hold|decline)\s+(it|this|that|the\s+(payment|transaction|transfer|event))\b",
                      text, re.I)
            or re.search(r"\b(approve|hold|decline)\b", text, re.I))


def _outcome(text):
    low = text.lower()
    m = _decision(low)
    if not m:
        raise _Fail("no decision word")
    decision = m.group(1).upper()
    reasons = [code for words, code in REASON_WORDS if words in low]
    if len(reasons) != 1:
        raise _Fail("reason not found exactly once")
    if re.search(r"don'?t check any further|do not check any further|no further rules", low):
        stop = True
    elif re.search(r"keep checking|continue checking|carry on checking", low):
        stop = False
    else:
        raise _Fail("stop flag not said")
    freeze = decision == "DECLINE" and bool(re.search(r"\bfreez(e|ing)\b", low))
    return {"decision": decision, "reason": reasons[0], "freeze": freeze}, stop


_OUTCOME_START = re.compile(
    r"(,?\s*(and\s+)?then\s+|,\s*)?\b(approve|hold|decline)\b", re.I)


# "If all three hold, ..." / "When you find it, ...": the condition was said before
_BACKREF = re.compile(r"^\s*(?:(?:all|both|each)(?:\s+(?:two|three|four|five|six|\d+|of\s+(?:these|them|those)))?"
                      r"(?:\s+(?:hold|are\s+true|apply|are\s+met))?|(?:they|these|those)\s+(?:all\s+)?"
                      r"(?:hold|apply|are\s+true|are\s+met)|you\s+find\s+(?:it|one|this|that|such\s+a\s+\w+))"
                      r"[\s,.;:]*$", re.I)
# words that only a condition can contain; none may be left outside the condition part
_CONTENT = re.compile(
    r"\d|\bQ\d|\b(payees?|transfers?|amounts?|taka|sim|devices?|log\s*ins?|logins?|cards?|customers?|"
    r"merchants?|memo|balance|locations?|geo|elderly|students?|salaried|business|minutes?|hours?|days?|"
    r"never|new|payments?|cash-?outs?|bills?|mfs|channels?|segments?|age|kyc|swap\w*|failed|account|"
    r"missing|null|outgoing|incoming|same|different|more|less|least|most|than|either|both|not)\b", re.I)
_OUTCOME_WORDS = re.compile(
    r"\b(account takeover|mule activity|social engineering scam|card testing|dormant reactivation|"
    r"no fraud reason)\b|\bfreez\w*\s+(?:the|this|that)\s+(?:customer'?s\s+)?account\b|"
    r"\b(don'?t|do not) check any (more|further)( rules)?|\bno further rules\b|"
    r"\b(keep|continue|carry on) checking( the rest| the other rules| further rules)?\b", re.I)


def _condition_text(text):
    """Return the condition part of the (quote-masked) text.

    Raises _Fail when any text outside the part used mentions condition content, so a
    rule is refused instead of being compiled with a silently dropped condition.
    """
    m_dec = _decision(text)
    m_out = None
    for m in _OUTCOME_START.finditer(text):  # the outcome clause that holds the decision
        if m.start(3) == m_dec.start():
            m_out = m
    d = m_out.start() if m_out else m_dec.start()
    m_if = re.search(r"\b(if|when|whenever|where)\b", text, re.I)
    m_look = re.match(r"\s*(?:look|watch|check)\s+(?:out\s+)?for\s+", text, re.I)
    if m_look and m_look.end() < d:
        # "Look for <X>, where <Y>. When you find it, decline ..."  ->  X and Y
        start, end = m_look.end(), d
        cond = re.sub(r",?\s*\bwhere\b", " and", text[start:end], flags=re.I)
        cond = re.sub(r"[.;,]?\s*\b(when|once|if)\s+(you\s+)?find\s+(it|one|this|that)\b.*$", "",
                      cond, flags=re.I | re.S)
    elif m_if and m_if.start() < d:  # condition first: "If <cond>, then decline it ..."
        start, end = m_if.end(), d
        cond = text[start:end]
        if _BACKREF.match(cond):  # "<cond>. If all three hold, decline ..."
            start, end = 0, m_if.start()
            cond = text[start:end]
    elif m_if:  # outcome first: "Decline it ... when <cond>. Once that matches ..."
        start = m_if.end()
        cond = re.split(r"(?<=[.!?])\s+", text[start:], maxsplit=1)[0]
        end = start + len(cond)
    elif d > 0:  # "Two failed logins ... : hold it" -- condition precedes the outcome
        start, end = 0, d
        cond = text[:d]
    else:  # "Decline it as card testing. The condition: ..."
        sents = list(re.finditer(r"[^.!?]+[.!?]*", text))
        if len(sents) < 2:
            raise _Fail("no condition")
        start, end = sents[1].start(), sents[1].end()
        cond = text[start:end]
    leftover = _OUTCOME_WORDS.sub(" ", text[:start] + " . " + text[end:])
    if _CONTENT.search(leftover):
        raise _Fail("part of the text is outside the condition that was read")
    cond = re.sub(r"(,?\s*(and\s+)?(then\s+)?(keep checking|continue checking|don'?t check|do not check|"
                  r"once that matches|freeze the account)\b.*)$", "", cond, flags=re.I | re.S)
    cond = re.sub(r"\b(come together|all hold|are all true|all apply|apply)\b\s*:?", ":", cond)
    return cond.strip(" ,.;:")


# ---------------------------------------------------------------- masking
_KIND = (r"(?:transfers?|MFS cash-outs?|cash-outs?|card payments?|bill payments?|logins?|"
         r"log-ins?|SIM swaps?|device changes?|password resets?)")
_KIND_LIST = re.compile(rf"{_KIND}(?:\s*(?:,\s*(?:or\s+|and\s+)?|\s+or\s+|\s+and\s+){_KIND})+", re.I)
_VAL = r"(?:Q\d+|-?\d+|[A-Z][A-Z0-9_+\-]*)"
_LIST_TAIL = rf"{_VAL}(?:\s*(?:,\s*(?:or\s+|and\s+)?|\s+or\s+|\s+and\s+){_VAL})*"


def _mask(cond, lists):
    s = cond
    s = re.sub(r"\([^()]*\)", " ", s)  # parenthetical restatements of the four kinds etc.
    s = re.sub(r"\b(both ends( of the window)? included|with both ends included)\b", " ", s, flags=re.I)
    s = re.sub(r",?\s*\b(with )?(this one|this event|the current (one|event)) (also )?(included|counted|counts)\b,?|"
               r",?\s*\b(including|counting|together with) (this one|this event|the current (one|event))( too| as well)?\b,?",
               " INCLUDECURRENT ", s, flags=re.I)
    s = re.sub(r"\bis missing or (is )?null\b", " ISMISSING ", s, flags=re.I)
    s = re.sub(r"\bor more\b", " ORMORE ", s, flags=re.I)
    s = re.sub(r"\bor less\b|\bor fewer\b", " ORLESS ", s, flags=re.I)

    def take(op):
        def f(m):
            body = m.group("body")
            if "EMPTYLIST" in body or re.search(r"empty list", m.group(0), re.I):
                vals = []
            else:
                vals = re.findall(_VAL, body)
            lists.append(vals)
            return f" {op} L{len(lists) - 1} "
        return f

    s = re.sub(r"\b(an?\s+)?empty list of values,?\s*(which is (never|always) true)?",
               " EMPTYLIST ", s, flags=re.I)
    s = re.sub(rf"\bcontains any of (these|the following)(,\s*ignoring case)?\s*:?\s*(?P<body>{_LIST_TAIL}|EMPTYLIST)",
               take("CONTAINSANY"), s, flags=re.I)
    s = re.sub(rf"\b(is|are|was)\s+none of\s*(these|the following)?\s*:?\s*(?P<body>{_LIST_TAIL}|EMPTYLIST)",
               take("NOTIN"), s, flags=re.I)
    s = re.sub(rf"\b(is|are|was)\s+(one|any) of\s*(these|the following)?\s*:?\s*(?P<body>{_LIST_TAIL}|EMPTYLIST)",
               take("ISIN"), s, flags=re.I)
    # Amount thresholds that are part of a feature's own definition (f.dev_big_60m: "of at
    # least 10000"; f.small_card_10m: "of 100 Taka or less") are not the rule's comparison.
    s = re.sub(r"\b(of|for|worth)\s+(at least|no less than)\s+10000(\s+Taka)?\b|"
               r"\b(of|for|worth)\s+10000(\s+Taka)?\s+ORMORE|"
               r"\b(whose|with an?|where the) amount (is|was) (at least 10000|10000(\s+Taka)?\s+ORMORE)(\s+Taka)?",
               " BIGAMT ", s, flags=re.I)
    s = re.sub(r"\b(of|for|worth)\s+(at most|no more than)\s+100(\s+Taka)?\b|"
               r"\b(of|for|worth)\s+100(\s+Taka)?\s+ORLESS|"
               r"\b(whose|with an?|where the) amount (is|was) (at most 100|no more than 100|100(\s+Taka)?\s+ORLESS)(\s+Taka)?",
               " SMALLAMT ", s, flags=re.I)
    s = _KIND_LIST.sub(lambda m: " " + re.sub(r"[\s,]+", "_", m.group(0)) + " ", s)
    s = re.sub(r"\b(on top of (both of )?(those|that|these|this|them)|in addition|as well|also|at the same time)\b",
               " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- grouping
_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


class _Toks:
    def __init__(self, s):
        s = re.sub(r"([,;:])", r" \1 ", s)
        self.t = s.split()
        self.i = 0

    def peek(self, n=0):
        j = self.i + n
        return self.t[j].lower() if j < len(self.t) else None

    def at(self, *words):
        return all(self.peek(k) == w for k, w in enumerate(words))

    def take(self, n=1):
        self.i += n


def _parse_expr(tk, stops):
    # separators, and list enumerators ("first, ...; second, ...")
    while tk.peek() in (",", "and", ";") or (
            tk.peek() in ("first", "second", "third", "fourth", "finally", "lastly") and tk.peek(1) == ","):
        tk.take()
    if tk.at("it", "is", "not", "the", "case", "that") or tk.at("it's", "not", "the", "case", "that"):
        tk.take(6 if tk.peek() == "it" else 5)
        return {"not": _parse_expr(tk, stops)}
    if tk.peek() == "both" and not (tk.peek(1) == "of" and tk.peek(2) in ("these", "the", "them")):
        tk.take()
        a = _parse_expr(tk, {"and"})
        if tk.peek() != "and":
            raise _Fail("both without and")
        tk.take()
        return {"all": [a, _parse_expr(tk, stops)]}
    if tk.peek() == "either":
        tk.take()
        a = _parse_expr(tk, {"or"})
        if tk.peek() != "or":
            raise _Fail("either without or")
        tk.take()
        return {"any": [a, _parse_expr(tk, stops)]}
    group = _group_opener(tk)
    if group:
        kind, n = group
        items = []
        while tk.peek() is not None and tk.peek() not in stops:
            items.append(_parse_expr(tk, stops | {",", ";", "and", "or"}))
            while tk.peek() in (",", ";", "and", "or"):
                tk.take()
            if n and len(items) == n:
                break
        if n and len(items) != n:
            raise _Fail("group count mismatch")
        return {kind: items}
    if tk.at("EMPTYGROUP".lower()):
        tk.take()
        return {"all": []}
    words = []
    while tk.peek() is not None and tk.peek() not in stops:
        words.append(tk.t[tk.i])
        tk.take()
    if not words:
        raise _Fail("empty condition")
    return " ".join(words).strip(" ,;:")


def _group_opener(tk):
    p = tk.peek()
    if p == "both" and tk.peek(1) == "of" and tk.peek(2) in ("these", "the", "them"):
        tk.take(3)
        while tk.peek() in (":", "following", "conditions", "are", "is", "met", "true", "hold"):
            tk.take()
        return "all", 2
    if p in ("all", "any") and tk.peek(1) == "of" and tk.peek(2) in ("these", "the"):
        kind = "all" if p == "all" else "any"
        tk.take(3)
        if tk.peek() == "following":
            tk.take()
        while tk.peek() in (":", "conditions", "are", "is", "met", "true", "hold"):
            tk.take()
        return kind, 0
    if p == "any" and tk.peek(1) == "one" and tk.peek(2) == "of":
        tk.take(4 if tk.peek(3) in ("these", "the") else 3)
        while tk.peek() in (":", "following"):
            tk.take()
        return "any", 0
    if p == "at" and tk.peek(1) == "least" and tk.peek(2) == "one" and tk.peek(3) == "of":
        tk.take(5 if tk.peek(4) in ("these", "the") else 4)
        while tk.peek() in (":", "following"):
            tk.take()
        return "any", 0
    if (p in _WORDS or (p or "").isdigit()) and tk.peek(1) in ("things", "conditions"):
        n = _WORDS.get(p) or int(p)
        tk.take(2)
        while tk.peek() in (":", "together", "come", "are", "all", "true", "hold", "met"):
            tk.take()
        return "all", n
    return None


# ---------------------------------------------------------------- leaves
_SEGMENTS = [(r"\bstudents?\b", "STUDENT"), (r"\bsalaried\b", "SALARIED"), (r"\bbusiness(es)?\b", "BUSINESS"),
             (r"\belderly\b", "ELDERLY"), (r"\bexpat famil(y|ies)\b", "EXPAT_FAMILY"),
             (r"\bgeneral\b", "GENERAL")]
_AGES = [(r"\b60 ?\+|\b60 ORMORE|\b60 and (over|above|older)", "60+"), (r"\b46\s*(-|to)\s*59\b", "46-59"),
         (r"\b36\s*(-|to)\s*45\b", "36-45"), (r"\b26\s*(-|to)\s*35\b", "26-35"), (r"\b18\s*(-|to)\s*25\b", "18-25")]
_ENUM_WORDS = {"NPSB": "NPSB", "BEFTN": "BEFTN", "RTGS": "RTGS", "INTERNAL": "INTERNAL", "ONLINE": "ONLINE",
               "POS": "POS", "FRAUD": "FRAUD", "LEGIT": "LEGIT", "STUDENT": "STUDENT", "SALARIED": "SALARIED",
               "BUSINESS": "BUSINESS", "ELDERLY": "ELDERLY", "EXPAT_FAMILY": "EXPAT_FAMILY", "GENERAL": "GENERAL"}

_CMP = [  # (regex, op) -- the LAST comparator in a leaf is its comparison
    (r"(?P<v>-?\d+)(\s+[A-Za-z%]+){0,3}\s+ORMORE", "gte"),
    (r"\b(at least|no fewer than|no less than|a minimum of)\s+(?P<v>-?\d+)", "gte"),
    (r"(?P<v>-?\d+)(\s+[A-Za-z%]+){0,3}\s+ORLESS", "lte"),
    (r"\b(no more than|at most|a maximum of)\s+(?P<v>-?\d+)", "lte"),
    (r"\bmore than\s+(?P<v>-?\d+)", "gt"),
    (r"\b(less|fewer) than\s+(?P<v>-?\d+)", "lt"),
]


def _value(tok, lists, quotes):
    tok = tok.strip(" ,.;:")
    m = re.fullmatch(r"(the number\s+)?(-?\d+)", tok, re.I)
    if m:
        return int(m.group(2))
    m = re.fullmatch(r"(the string\s+)?Q(\d+)", tok, re.I)
    if m:
        return quotes[int(m.group(2))]
    low = tok.lower()
    if low in ("true", "false"):
        return low == "true"
    if low == "null":
        return None
    if tok.upper() in _ENUM_WORDS:
        return _ENUM_WORDS[tok.upper()]
    raise _Fail(f"cannot read value {tok!r}")


def _list_values(idx, lists, quotes):
    return [_value(v, lists, quotes) for v in lists[idx]]


def _feature_attrs(s):
    low = re.sub(r"\s+", " ", s.lower().replace("_", " "))  # joined kind lists back to words
    kinds = set()
    for pat, k in [(r"outgoing payments?", OUT4), (r"\btransfer(s|red|ring)?\b", ("TRANSFER",)),
                   (r"cash-outs?|cashouts?", ("MFS_CASHOUT",)), (r"card payments?|card txn", ("CARD_TXN",)),
                   (r"bill payments?|bills?\b", ("BILL_PAY",)), (r"\blog(ged)?[ -]?ins?\b|failed to log|logins?", ("LOGIN",)),
                   (r"sim (card )?(was )?swap", ("SIM_SWAP",)), (r"device change|changed (their |the )?device", ("DEVICE_CHANGE",)),
                   (r"password (was )?reset", ("PASSWORD_RESET",))]:
        if re.search(pat, low):
            kinds.update(k)
    if re.search(r"\b(same|this|that) payee|payee'?s? account|payee account|receiving account", low):
        key = "payee"
    elif re.search(r"\bfrom (this|the same|that|the) account\b", low):
        key = "account"  # "from the same account to payees never paid before"
    elif "payee" in low:
        key = "payee"
    elif re.search(r"\b(this|the same|that) card\b|\bthe card\b", low):
        key = "card"
    elif re.search(r"\b(this|the same|that) device\b|\bthe device\b", low):
        key = "device"
    elif re.search(r"\b(this|the same|that|the) account\b", low):
        key = "account"
    elif re.search(r"\b(customer|they|their|them)\b", low):
        key = "customer"
    else:
        key = None
    w = re.search(r"(\d+)\s+minutes?\s+(before|prior|leading)", low) or \
        re.search(r"(last|past|previous)\s+(\d+)\s+minutes", low)
    window = None
    if w:
        window = int(w.group(1) if w.group(1).isdigit() else w.group(2))
    include = bool(re.search(r"includecurrent|includ\w* (this|the current)|counting (this|the current)|"
                             r"(this|the current) one (also )?(included|counts)|also counts", low))
    if re.search(r"minutes (since|ago|have passed|had passed)|minutes after|whole minutes|full minutes", low):
        agg = "mins_since"
    elif re.search(r"different|distinct", low):
        agg = "distinct"
    elif re.search(r"\b(sum|total|altogether|combined)\b", low):
        agg = "sum"
    elif re.search(r"\b(largest|biggest|highest|maximum|max)\b", low):
        agg = "max"
    elif re.search(r"\bmemo\b|\bmethod\b|new device", low) and re.search(r"latest|last|most recent", low):
        agg = "latest"
    elif re.search(r"\b(number of|how many|times|count)\b", low) or window:
        agg = "count"
    else:
        agg = None
    filt = None
    if re.search(r"fail|unsuccessful", low):
        filt = "_failed"
    elif re.search(r"success", low):
        filt = "_succeeded"
    elif re.search(r"\bbigamt\b|\b10000\b", low):
        filt = "_big"
    elif re.search(r"\bsmallamt\b|\b100\b", low) and "CARD_TXN" in kinds:
        filt = "_small"
    elif re.search(r"never paid|new payees?|first time|not paid before", low):
        filt = "_new_payee"
    field = None
    if agg == "distinct":
        if "agent" in low:
            field = "agent_id"
        elif "device" in low and key != "device":
            field = "device_id"
        elif re.search(r"customers|people|persons", low):
            field = "customer.id"
        elif re.search(r"accounts|senders|payers", low):
            field = "account_id"
    elif agg == "latest":
        field = "memo" if "memo" in low else "method" if "method" in low else "new_device_id"
    return agg, kinds, key, window, include, filt, field


def _match_feature(s):
    agg, kinds, key, window, include, filt, field = _feature_attrs(s)
    if agg is None or not kinds:
        return None
    cands = []
    for f in FEATURES.values():
        if f.agg != agg or set(f.types) != kinds:
            continue
        if key and f.key != key:
            continue
        if (f.window or None) != window:
            continue
        if f.agg in ("distinct", "latest") and field and f.field != field:
            continue
        fname = f.filt.__name__ if f.filt else None
        if fname != filt:
            continue
        cands.append(f)
    if len(cands) > 1:
        cands = [f for f in cands if f.include_current == include] or cands
    if len(cands) == 1:
        return cands[0].name
    if window is not None and agg in ("count", "sum", "max", "distinct"):
        # a window or variant the table does not define -> missing on purpose
        return "unknown." + re.sub(r"\W+", "_", f"{agg}_{'_'.join(sorted(kinds))}_{window}m").lower()
    return None


_BOOL_PHRASES = [  # (regex, fact, value)
    (r"never paid( them| this payee| it)? before|payee (they|the customer|this customer) (has|have) never paid|"
     r"payee is new|new payee|first time .* pa(y|id)", "counterparty.is_new", True),
    (r"confirmed (as )?(a )?fraud", "counterparty.confirmed_fraud", True),
    (r"(made|is|was) (from |in )?(their|the customer's) (home|usual)", "txn.geo_is_home", True),
    (r"(away from|outside|not in) (their|the customer's) (home|usual)", "txn.geo_is_home", False),
]

_FIELD_PHRASES = [  # (regex on leaf subject, fact)
    (r"percent(age)? of (their |the customer's )?(average )?monthly|monthly average", "txn.amount_pct_of_monthly_avg"),
    (r"\bbalance\b|could still spend|left to spend|available to spend", "account.balance"),
    (r"\bhour\b|o'clock", "txn.hour"),
    (r"days ago.*first paid|first paid.*days ago|days since .*first paid", "counterparty.first_seen_days"),
    (r"(added|saved) .* (as a )?beneficiary|beneficiary .* added", "counterparty.mins_since_beneficiary_add"),
    (r"account (was )?opened|account age|account is \S+ days old", "event.customer.account_age_days"),
    (r"last active|inactive|dormant for", "event.customer.last_active_days"),
    (r"average monthly outgoing|monthly outgoing average", "event.customer.avg_monthly_out"),
    (r"home (city|district|geo)|usual city|usual district", "event.customer.home_geo"),
    (r"\bmemo\b", "event.memo"),
    (r"merchant'?s? (category|sells)|merchant category|kind of merchant", "event.merchant.category"),
    (r"merchant'?s? country|merchant country|merchant is (based )?in", "event.merchant.country"),
    (r"biller|kind of bill|bill category", "event.biller_category"),
    (r"remittance came from|source country|sent from abroad", "event.source_country"),
    (r"reset method|password was reset by|reset by", "event.method"),
    (r"\bagent\b", "event.agent_id"),
    (r"payee'?s? bank", "event.counterparty.bank"),
    (r"payee'?s? name", "event.counterparty.name"),
    (r"\bcard (used|id)\b", "event.card_id"),
    (r"\bgeo\b|made (from|in)|city or district|\blocation\b|"
     r"(place|city|district)( where| that)? (the event|this event|the payment|this payment|it) (was|is) made|"
     r"where (the event|this event|the payment|this payment|it) (was|is) made", "event.geo"),
    (r"\bsegment\b", "event.customer.segment"),
    (r"age band", "event.customer.age_band"),
    (r"\brail\b", "event.rail"),
    (r"entry mode", "event.entry_mode"),
    (r"\b(the|its|payment) amount\b|amount (is|was)|\bfor (at least|more than|less than)", "event.amount"),
]


def _leaf(s, lists, quotes):
    low = s.lower()
    # ---- list / missing operators
    m = re.search(r"\b(CONTAINSANY|NOTIN|ISIN) L(\d+)", s)
    op_word = m.group(1) if m else None
    subject = s[:m.start()] if m else s
    if "ISMISSING" in s:
        return {"fact": _fact(s.replace("ISMISSING", ""), lists, quotes), "op": "is_missing", "value": None}
    if op_word:
        vals = _list_values(int(m.group(2)), lists, quotes)
        op = {"CONTAINSANY": "contains_any", "NOTIN": "not_in", "ISIN": "in"}[op_word]
        return {"fact": _fact(subject, lists, quotes), "op": op, "value": vals}
    if re.search(r"\bEMPTYLIST\b", s):
        return {"fact": _fact(s.replace("EMPTYLIST", ""), lists, quotes), "op": "in", "value": []}
    # ---- plain-word enums
    for pat, age in _AGES:
        if re.search(pat, s) and re.search(r"\baged?\b|age band|years", low):
            return {"fact": "event.customer.age_band", "op": "eq", "value": age}
    m = re.search(r"\b(sent |made |paid )?(by|over|via|through|on) (NPSB|BEFTN|RTGS|INTERNAL)\b", s, re.I)
    if m and not re.search(r"not equal|something other", low):
        return {"fact": "event.rail", "op": "eq", "value": m.group(3).upper()}
    # ---- neq / eq with an explicit value
    m = re.search(r"\b(is not equal to|is something other than|does not equal|is not)\s+(?P<v>.+)$", s, re.I)
    if m and not re.search(r"\bthe case\b", low):
        return {"fact": _fact(s[:m.start()], lists, quotes), "op": "neq", "value": _value(m.group("v"), lists, quotes)}
    # ---- numeric comparisons
    best = None  # the last comparator wins; at the same end, the longer one
    for pat, op in _CMP:   # ("no more than 5" beats the "more than 5" inside it)
        for mm in re.finditer(pat, s, re.I):
            key = (mm.end(), mm.end() - mm.start())
            if best is None or key > (best[0].end(), best[0].end() - best[0].start()):
                best = (mm, op)
    if best:
        mm, op = best
        span = re.sub(r"-?\d+|ORMORE|ORLESS|(at least|no fewer than|no less than|a minimum of|no more than|"
                      r"at most|a maximum of|more than|less than|fewer than)", " ", mm.group(0), flags=re.I)
        subject = (s[:mm.start()] + " " + span + " " + s[mm.end():]).strip()
        return {"fact": _fact(subject, lists, quotes), "op": op, "value": int(mm.group("v"))}
    m = re.search(r"\b(is equal to|equals|is exactly|is|was|are)\s+(?P<v>(the number |the string )?(Q\d+|-?\d+|true|false|null|[A-Z][A-Z_]+))\s*$", s)
    if m:
        return {"fact": _fact(s[:m.start()], lists, quotes), "op": "eq", "value": _value(m.group("v"), lists, quotes)}
    for pat, fact, val in _BOOL_PHRASES:
        if re.search(pat, low):
            return {"fact": fact, "op": "eq", "value": val}
    for pat, seg in _SEGMENTS:
        if re.search(pat, low) and re.search(r"customer|segment", low):
            return {"fact": "event.customer.segment", "op": "eq", "value": seg}
    if re.search(r"\bonline\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}
    if re.search(r"point of sale|\bpos\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}
    raise _Fail(f"cannot read leaf {s!r}")


_TYPE_WORDS = [("TRANSFER", r"transfer"), ("MFS_CASHOUT", r"cash-?out"), ("CARD_TXN", r"card payment"),
               ("BILL_PAY", r"bill payment")]


def _fact(subject, lists, quotes):
    s = re.sub(r"\s+", " ", subject).strip(" ,.;:")
    low = s.lower()
    if re.search(r"\bwhether\b", low):
        for pat, fact, _ in _BOOL_PHRASES:
            if re.search(pat, low):
                return fact
    f = _match_feature(s)
    if f:
        return f
    for pat, fact in _FIELD_PHRASES:
        if re.search(pat, low):
            return fact
    if re.search(r"\b(event|payment) type\b|kind of event|type of (the )?event", low):
        return "event.type"
    # Something the table does not define: a fact that reads as missing (Rule Language 1.6 item 5),
    # rather than failing the whole ruleset.
    slug = re.sub(r"[^a-z0-9]+", "_", re.sub(r"\b(the|a|an|is|was|of|this|that|customer'?s?)\b", " ", low))
    slug = slug.strip("_")
    if not slug or re.search(r"\b(number|sum|total|largest|minutes|latest)\b", low):
        raise _Fail(f"cannot map fact {s!r}")  # looks like a feature we failed to read: don't guess
    return "unknown." + slug[:60]


# ---------------------------------------------------------------- entry point
def parse_rule(text):
    """Return {"when", "then", "stop"} or None if the text is not understood."""
    try:
        quotes = []

        def q(m):
            quotes.append(m.group(1) if m.group(1) is not None else m.group(2))
            return f"Q{len(quotes) - 1}"
        masked = re.sub(r'"([^"]*)"|“([^”]*)”', q, text)
        then, stop = _outcome(masked)
        cond = _condition_text(masked)
        if re.search(r"all of an empty list of conditions|empty group", cond, re.I):
            when = {"all": []}
        elif re.search(r"any (one )?of an empty list of conditions", cond, re.I):
            when = {"any": []}
        else:
            lists = []
            body = _mask(cond, lists)
            tk = _Toks(body)
            parts = []
            while tk.peek() is not None:
                parts.append(_parse_expr(tk, {",", ";", "and"}))
                while tk.peek() in (",", ";", "and"):
                    tk.take()
            when = parts[0] if len(parts) == 1 else {"all": parts}
            when = _resolve(when, lists, quotes)
            if isinstance(when, dict) and "all" in when and len(when["all"]) == 1:
                when = when["all"][0]
        return {"when": when, "then": then, "stop": stop}
    except _Fail:
        return None
    except Exception:  # never let the fallback crash a request
        return None


def _resolve(node, lists, quotes):
    if isinstance(node, str):
        return _leaf(node, lists, quotes)
    if "not" in node:
        return {"not": _resolve(node["not"], lists, quotes)}
    k = "all" if "all" in node else "any"
    return {k: [_resolve(c, lists, quotes) for c in node[k]]}
