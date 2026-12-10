"""Condition evaluation with the strict typing of Rule Language 1.3-1.4."""
import unicodedata

from .facts import MISSING


def jtype(x):
    if type(x) is bool:
        return "bool"
    if isinstance(x, (int, float)):
        return "num"
    if isinstance(x, str):
        return "str"
    if x is None:
        return "null"
    if isinstance(x, list):
        return "list"
    return "object"


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def _same(a, b):
    return jtype(a) == jtype(b) and a == b


def leaf(fact, op, value):
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    if op == "eq":
        return _same(fact, value)
    if op == "neq":
        return jtype(fact) == jtype(value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if type(fact) is not int or type(value) is not int:
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_same(fact, e) for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if type(fact) is not str or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(type(e) is str and _norm(e) in f for e in value)
    return False


def evaluate(cond, get):
    if "all" in cond:
        return all(evaluate(c, get) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, get) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], get)
    return leaf(get(cond.get("fact")), cond.get("op"), cond.get("value"))


def facts_read(cond, out):
    """Collect every fact name a condition reads, short-circuit or not."""
    if "all" in cond:
        for c in cond["all"]:
            facts_read(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            facts_read(c, out)
    elif "not" in cond:
        facts_read(cond["not"], out)
    elif isinstance(cond.get("fact"), str):
        if cond["fact"] not in out:
            out.append(cond["fact"])
    return out
