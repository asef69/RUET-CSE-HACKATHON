"""The deterministic fallback compiler on Night 0 and on paraphrases written to Rule Language 1.7."""
import json
import os

import pytest

from app.compiler import verify
from app.parser import parse_rule

HERE = os.path.dirname(__file__)
NIGHT0 = json.load(open(os.path.join(HERE, "fixtures", "night0_rules.json"), encoding="utf-8"))


def L(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


def R(when, decision, reason, stop, freeze=False):
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


@pytest.mark.parametrize("text", list(NIGHT0))
def test_night0_texts(text):
    assert parse_rule(text) == NIGHT0[text]


CASES = [
    ("If the payment is sent by RTGS and the amount is more than 200000 Taka, hold it for the analysts "
     "as mule activity, and keep checking the rest.",
     R({"all": [L("event.rail", "eq", "RTGS"), L("event.amount", "gt", 200000)]}, "HOLD", "MULE_ACTIVITY", False)),
    ("Decline it as card testing when the number of card payments with the same card in the 5 minutes "
     "before this one is 3 or more. Don't check any further rules.",
     R(L("f.card_cnt_5m", "gte", 3), "DECLINE", "CARD_TESTING", True)),
    ('If the memo contains any of these, ignoring case: "gift", "lottery", "প্রাইজ", hold it for the '
     "analysts as a social engineering scam and keep checking the rest.",
     R(L("event.memo", "contains_any", ["gift", "lottery", "প্রাইজ"]), "HOLD", "SOCIAL_ENGINEERING_SCAM", False)),
    ("If the customer is elderly and it is not the case that the merchant's country is one of these: "
     '"BD", then decline it with no fraud reason and keep checking the rest.',
     R({"all": [L("event.customer.segment", "eq", "ELDERLY"),
                {"not": L("event.merchant.country", "in", ["BD"])}]}, "DECLINE", "NONE", False)),
    ("Approve it with no fraud reason when the payee's bank is missing or null, and keep checking the rest.",
     R(L("event.counterparty.bank", "is_missing", None), "APPROVE", "NONE", False)),
    ("If either the customer failed to log in 3 or more times in the 15 minutes before this event or the "
     "amount is at least 9000 Taka, decline it as an account takeover and don't check any further rules.",
     R({"any": [L("unknown.count_login_15m", "gte", 3), L("event.amount", "gte", 9000)]},
       "DECLINE", "ACCOUNT_TAKEOVER", True)),
    ("Hold it for the analysts as mule activity when both the number of different sending accounts that "
     "transferred to the same payee account in the 60 minutes before this one, this one included, is 4 or "
     "more and the payee was confirmed as a fraudster by the analysts. Keep checking the rest.",
     R({"all": [L("f.senders_to_cp_60m", "gte", 4), L("counterparty.confirmed_fraud", "eq", True)]},
       "HOLD", "MULE_ACTIVITY", False)),
    ("If the largest amount among card payments on the same card in the 120 minutes before this one, "
     "counting this one, is 5000 or more, decline it as card testing, freeze the account, and don't check "
     "any further rules.",
     R(L("f.card_max_120m", "gte", 5000), "DECLINE", "CARD_TESTING", True, freeze=True)),
    ("If the customer is aged 60 or more and the payee is new, hold it for the analysts as a social "
     "engineering scam and keep checking the rest.",
     R({"all": [L("event.customer.age_band", "eq", "60+"), L("counterparty.is_new", "eq", True)]},
       "HOLD", "SOCIAL_ENGINEERING_SCAM", False)),
    ('If the amount is the string "7000", decline it as mule activity and keep checking the rest.',
     R(L("event.amount", "eq", "7000"), "DECLINE", "MULE_ACTIVITY", False)),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_paraphrases(text, expected):
    got = parse_rule(text)
    assert got == expected
    assert verify(got, text)[1:] == ([], [])


def test_unreadable_text_returns_none():
    assert parse_rule("Something entirely unrelated.") is None
