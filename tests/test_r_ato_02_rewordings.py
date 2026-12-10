"""Ten rewordings of Night 0's R-ATO-02. The parser may refuse a text (-> LLM or 422),
but it must never return a different rule: a wrong rule is worse than a refusal."""
import json

import pytest

from app.compiler import verify
from app.parser import parse_rule

WANT = json.load(open("tests/fixtures/night0_rules.json", encoding="utf-8"))
WANT = next(v for v in WANT.values() if v["then"]["freeze"])  # R-ATO-02

T = [
    "Decline it as an account takeover and freeze the account when all of these are true: the customer's SIM was swapped no more than 60 minutes ago, it's a transfer to a payee the customer has never paid before, and either the amount is at least 50000 Taka or the account made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Don't check any further rules.",
    "When three things come together: the customer's latest SIM swap was 60 minutes ago or less, the transfer goes to a payee this customer has never paid before, and either the amount is 50000 Taka or more or this account sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, decline it as an account takeover, freeze the account, and don't check any further rules.",
    "If it's a transfer to a payee the customer has never paid before, the customer's SIM was swapped 60 minutes ago or less, and either the account has already made at least 1 outgoing payment (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one or the amount is at least 50000 Taka, then decline it as an account takeover and freeze the account, and don't check any further rules.",
    "Three things: the customer's SIM was swapped 60 minutes ago or less, the payment is a transfer to a payee they have never paid before, and either the amount is 50000 Taka or more or the account sent at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. If all three hold, decline it as an account takeover, freeze the account, and don't check any further rules.",
    "Freeze the account and decline it as an account takeover if the customer's SIM was swapped 60 minutes ago or less and both of these are true: it's a transfer to a payee they have never paid before, and either the amount is at least 50000 Taka or the account made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one. Don't check any further rules.",
    "Should the customer's SIM have been swapped 60 minutes ago or less, with this being a transfer to a payee they have never paid before, and with either an amount of 50000 Taka or more or at least 1 outgoing payment (transfers, MFS cash-outs, card payments or bill payments) from this account in the 10 minutes before this one, decline it as an account takeover, freeze the account, and don't check any further rules.",
    "Look for a transfer to a payee this customer has never paid before, where the customer's SIM was swapped 60 minutes ago or less and either the amount is 50000 Taka or more or the account made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one. When you find it, decline it as an account takeover, freeze the account, and don't check any further rules.",
    "Decline it as an account takeover, freeze the account, and don't check any further rules if all of these are met: the customer's most recent SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or the account already made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one.",
    "If the customer's SIM was swapped no more than 60 minutes ago, it's a transfer to a payee they have never paid before, and either the amount is 50000 Taka or more or the account made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one, decline it as an account takeover and freeze the account. Don't check any further rules.",
    "Decline it as an account takeover and freeze the account when both of these hold: first, both the customer's SIM was swapped 60 minutes ago or less and it's a transfer to a payee they have never paid before; second, either the amount is 50000 Taka or more or the account made at least 1 outgoing payment (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one. Don't check any further rules.",
]
MUST_PARSE = {1, 2, 3, 4, 5, 7, 8, 9, 10}  # version 6 ("Should ..., with ...") may be refused


def canon(c):
    """Meaning-preserving normal form: flatten nested all/any of the same kind, sort children."""
    for k in ("all", "any"):
        if k in c:
            kids = []
            for x in (canon(y) for y in c[k]):
                kids += x[k] if k in x else [x]
            kids = sorted(kids, key=lambda x: json.dumps(x, sort_keys=True))
            return kids[0] if len(kids) == 1 else {k: kids}
    if "not" in c:
        return {"not": canon(c["not"])}
    return c


def same(a, b):
    return canon(a["when"]) == canon(b["when"]) and a["then"] == b["then"] and a["stop"] == b["stop"]


@pytest.mark.parametrize("n", range(1, 11))
def test_never_a_wrong_rule(n):
    got = parse_rule(T[n - 1])
    if got is None:
        return
    norm, errors, lit = verify(got, T[n - 1])
    assert norm is not None and not errors and not lit, (errors, lit)
    assert same(norm, WANT), json.dumps(norm)


@pytest.mark.parametrize("n", sorted(MUST_PARSE))
def test_parses(n):
    got = parse_rule(T[n - 1])
    assert got is not None, "parser refused"
    assert same(verify(got, T[n - 1])[0], WANT)


@pytest.mark.parametrize("text", [
    # the payee condition sits outside the "If ..." clause: must be refused, not dropped
    "The payee is new. If the amount is 50000 or more, decline it as an account takeover and don't check any further rules.",
    "Decline it as an account takeover when the amount is 50000 or more. Also the customer must be elderly. Don't check any further rules.",
])
def test_unread_condition_text_is_refused(text):
    assert parse_rule(text) is None


def test_which_versions_parse():
    assert {n for n in range(1, 11) if parse_rule(T[n - 1]) is not None} >= MUST_PARSE
