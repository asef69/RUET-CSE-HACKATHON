"""Stateless request validation (Problem Statement sections 7 and 8.4).

Returns an error code string, or None if the event is structurally valid.
Session-dependent checks (UNKNOWN_SESSION, UNKNOWN_ACCOUNT) live in main.py.
"""
from .timeutil import parse_date, parse_ts

MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY = MONEY_OUT | MONEY_IN

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

CUSTOMER = {
    "id": "str", "segment": ("enum", SEGMENTS), "age_band": ("enum", AGE_BANDS),
    "account_age_days": "nnint", "last_active_days": "nnint",
    "avg_monthly_out": "nnint", "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": "date_or_null"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}
ACCOUNT_ROW = {"account_id": "str", "customer_id": "str", "balance": "int"}
CONFIG = {
    "night_start": "ts", "night_end": "ts", "hold_capacity_per_hour": "nnint",
    "gap_timeout_ms": "nnint", "accounts": ("list", ACCOUNT_ROW), "rules": "ruleset",
}

C = ("block", CUSTOMER)
TYPE_FIELDS = {
    "SESSION_START": {"config": ("block", CONFIG)},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": "ruleset"},
    "LOGIN": {"customer": C, "device_id": "str", "geo": "str", "success": "bool"},
    "DEVICE_CHANGE": {"customer": C, "old_device_id": "str", "new_device_id": "str"},
    "SIM_SWAP": {"customer": C},
    "PASSWORD_RESET": {"customer": C, "device_id": "str", "method": "str"},
    "BENEFICIARY_ADD": {"customer": C, "beneficiary": ("block", BENEFICIARY)},
    "TRANSFER": {"customer": C, "account_id": "str", "amount": "posint", "rail": ("enum", RAILS),
                 "device_id": "str", "geo": "str", "counterparty": ("block", COUNTERPARTY),
                 "memo": "memo"},
    "MFS_CASHOUT": {"customer": C, "account_id": "str", "amount": "posint", "agent_id": "str",
                    "geo": "str", "memo": "memo"},
    "CARD_TXN": {"customer": C, "account_id": "str", "amount": "posint", "card_id": "str",
                 "merchant": ("block", MERCHANT), "entry_mode": ("enum", ENTRY_MODES)},
    "BILL_PAY": {"customer": C, "account_id": "str", "amount": "posint", "biller_category": "str"},
    "SALARY_CREDIT": {"customer": C, "account_id": "str", "amount": "posint", "source": "str"},
    "REMITTANCE_IN": {"customer": C, "account_id": "str", "amount": "posint",
                      "source_country": "str"},
    "ANALYST_VERDICT": {"ref_seq": "posint", "verdict": ("enum", VERDICTS)},
}
ENVELOPE = {"session_id": "str", "seq": "posint", "type": "str", "ts": "ts", "received_at": "ts"}


def is_int(x):
    return type(x) is int


# ---------- missing-field pass ----------
def _missing(obj, spec):
    for name, kind in spec.items():
        if kind == "memo":
            continue
        if kind == "date_or_null":  # key required, value may be null
            if name not in obj:
                return True
            continue
        v = obj.get(name)
        if v is None:
            return True
        if isinstance(kind, tuple) and kind[0] == "block" and isinstance(v, dict):
            if _missing(v, kind[1]):
                return True
        if isinstance(kind, tuple) and kind[0] == "list" and isinstance(v, list):
            for row in v:
                if isinstance(row, dict) and _missing(row, kind[1]):
                    return True
    return False


# ---------- invalid-field pass ----------
def _ok(kind, v):
    if kind == "str":
        return type(v) is str
    if kind == "int":
        return is_int(v)
    if kind == "posint":
        return is_int(v) and v > 0
    if kind == "nnint":
        return is_int(v) and v >= 0
    if kind == "bool":
        return type(v) is bool
    if kind == "ts":
        return parse_ts(v) is not None
    if kind == "memo":
        return v is None or type(v) is str
    if kind == "date_or_null":
        return v is None or parse_date(v) is not None
    if kind == "ruleset":
        return (isinstance(v, dict) and isinstance(v.get("rules"), list)
                and isinstance(v.get("default"), dict))
    if isinstance(kind, tuple):
        tag, sub = kind
        if tag == "enum":
            return type(v) is str and v in sub
        if tag == "block":
            return isinstance(v, dict) and _invalid(v, sub) is False
        if tag == "list":
            return isinstance(v, list) and all(
                isinstance(r, dict) and _invalid(r, sub) is False for r in v)
    return False


def _invalid(obj, spec):
    for name, kind in spec.items():
        if name not in obj:
            continue  # only memo can be absent at this point
        if not _ok(kind, obj[name]):
            return True
    return False


def validate(ev):
    """ev is the parsed JSON value. Returns an error code or None."""
    if not isinstance(ev, dict):
        return "MALFORMED_JSON"
    if _missing(ev, ENVELOPE):
        return "MISSING_FIELD"
    t = ev["type"]
    if type(t) is not str:
        return "INVALID_FIELD"
    if t not in TYPE_FIELDS:
        return "UNKNOWN_TYPE"
    spec = TYPE_FIELDS[t]
    if _missing(ev, spec):
        return "MISSING_FIELD"
    if _invalid(ev, ENVELOPE) or _invalid(ev, spec):
        return "INVALID_FIELD"
    return None
