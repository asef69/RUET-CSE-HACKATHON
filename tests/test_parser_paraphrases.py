"""Reworded rules for the deterministic fallback parser.

Every text follows the desk's conventions (Rule Language 1.7): digits exactly, quoted
open values, plain words for enums, fixed comparison words, explicit grouping, the
outcome said once with its fixed words. Each must compile to exactly one rule, and
the result must pass compiler.verify (every number and quoted string accounted for).
"""
import pytest

from app.compiler import verify
from app.parser import parse_rule


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def ALL(*c):
    return {"all": list(c)}


def ANY(*c):
    return {"any": list(c)}


def NOT(c):
    return {"not": c}


def R(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop}


OUT = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"

CASES = [
    # --- simple comparisons, outcome last / first ---
    ("If the amount is more than 100000 Taka, decline it as a social engineering scam and keep checking the rest.",
     R(L("event.amount", "gt", 100000), "DECLINE", "SOCIAL_ENGINEERING_SCAM")),
    ("Hold it for the analysts with no fraud reason when the amount is less than 500 Taka, and keep checking the rest.",
     R(L("event.amount", "lt", 500), "HOLD", "NONE")),
    ("If the amount is no more than 2000 Taka, approve it with no fraud reason and don't check any further rules.",
     R(L("event.amount", "lte", 2000), "APPROVE", "NONE", stop=True)),
    # --- enums in plain words ---
    ("If either it was sent by RTGS or the amount is more than 500000 Taka, hold it for the analysts with no fraud reason, and keep checking the rest.",
     R(ANY(L("event.rail", "eq", "RTGS"), L("event.amount", "gt", 500000)), "HOLD", "NONE")),
    ("If the customer is aged 60 or more and it's a transfer to a payee they have never paid before, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     R(ALL(L("event.customer.age_band", "eq", "60+"), L("counterparty.is_new", "eq", True)), "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    ("When three things come together: the customer is elderly, the payee is new, and the memo contains any of these, ignoring case: \"gift\", \"lottery\", \"prize\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     R(ALL(L("event.customer.segment", "eq", "ELDERLY"), L("counterparty.is_new", "eq", True),
           L("event.memo", "contains_any", ["gift", "lottery", "prize"])), "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    # --- neq / not_in / in / is_missing / empty list ---
    ("If both the merchant's country is not equal to \"BD\" and the card was used online, hold it for the analysts as card testing, and keep checking the rest.",
     R(ALL(L("event.merchant.country", "neq", "BD"), L("event.entry_mode", "eq", "ONLINE")), "HOLD", "CARD_TESTING")),
    ("If the merchant's country is none of these: \"BD\", decline it as card testing and keep checking the rest.",
     R(L("event.merchant.country", "not_in", ["BD"]), "DECLINE", "CARD_TESTING")),
    ("If the merchant category is one of these: \"JEWELRY\", \"ELECTRONICS\", hold it for the analysts as card testing and keep checking the rest.",
     R(L("event.merchant.category", "in", ["JEWELRY", "ELECTRONICS"]), "HOLD", "CARD_TESTING")),
    ("If both the memo is missing or null and the amount is 20000 Taka or more, hold it for the analysts with no fraud reason and keep checking the rest.",
     R(ALL(L("event.memo", "is_missing"), L("event.amount", "gte", 20000)), "HOLD", "NONE")),
    ("If the merchant's category is one of an empty list of values, which is never true, decline it as card testing and keep checking the rest.",
     R(L("event.merchant.category", "in", []), "DECLINE", "CARD_TESTING")),
    ("If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.",
     R(ALL(), "APPROVE", "NONE")),
    ("If the memo contains any of these, ignoring case: \"টাকা পাঠান\", \"bKash\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     R(L("event.memo", "contains_any", ["টাকা পাঠান", "bKash"]), "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    # --- not ---
    ("If it is not the case that either the amount is 50000 Taka or more or the payee is new, approve it with no fraud reason and don't check any further rules.",
     R(NOT(ANY(L("event.amount", "gte", 50000), L("counterparty.is_new", "eq", True))), "APPROVE", "NONE", stop=True)),
    # --- typed values ---
    ("If whether the payee is new is equal to the number 1, decline it as mule activity and keep checking the rest.",
     R(L("counterparty.is_new", "eq", 1), "DECLINE", "MULE_ACTIVITY")),
    # --- built-ins ---
    ("If both the hour a clock in Dhaka showed when it happened is at least 1 and that hour is less than 5, hold it for the analysts as an account takeover, and keep checking the rest.",
     R(ALL(L("txn.hour", "gte", 1), L("txn.hour", "lt", 5)), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the customer added this payee as a beneficiary 30 minutes ago or less and the amount is 25000 Taka or more, decline it as a social engineering scam and keep checking the rest.",
     R(ALL(L("counterparty.mins_since_beneficiary_add", "lte", 30), L("event.amount", "gte", 25000)), "DECLINE", "SOCIAL_ENGINEERING_SCAM")),
    ("If the customer first paid this payee 3 days ago or less, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("counterparty.first_seen_days", "lte", 3), "HOLD", "MULE_ACTIVITY")),
    ("If the payee has been confirmed as a fraudster by the bank's analysts, decline it as mule activity, freeze the account, and don't check any further rules.",
     R(L("counterparty.confirmed_fraud", "eq", True), "DECLINE", "MULE_ACTIVITY", True, True)),
    ("Decline it as a dormant reactivation when both the customer was last active 365 days or more before tonight and the amount is 300 percent or more of the customer's average monthly outgoing amount. Once that matches, don't check any further rules.",
     R(ALL(L("event.customer.last_active_days", "gte", 365), L("txn.amount_pct_of_monthly_avg", "gte", 300)), "DECLINE", "DORMANT_REACTIVATION", stop=True)),
    ("If what the customer could still spend from the account just before this event is less than 5000 Taka, hold it for the analysts with no fraud reason and keep checking the rest.",
     R(L("account.balance", "lt", 5000), "HOLD", "NONE")),
    ("If the account was opened 30 days ago or less, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("event.customer.account_age_days", "lte", 30), "HOLD", "MULE_ACTIVITY")),
    ("If whether it was made in the customer's home city is false, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("txn.geo_is_home", "eq", False), "HOLD", "ACCOUNT_TAKEOVER")),
    # --- time-since features ---
    ("If the customer's password was reset 20 minutes ago or less, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.mins_since_reset", "lte", 20), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the customer's latest device change was 15 minutes ago or less, decline it as an account takeover and keep checking the rest.",
     R(L("f.mins_since_device_change", "lte", 15), "DECLINE", "ACCOUNT_TAKEOVER")),
    ("If the customer's latest failed login was 10 minutes ago or less, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.mins_since_fail", "lte", 10), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the customer's latest successful login was 5 minutes ago or less, approve it with no fraud reason and keep checking the rest.",
     R(L("f.mins_since_login", "lte", 5), "APPROVE", "NONE")),
    (f"If the account's latest {OUT[:-1].replace('payments (', 'payment (a ')}) was 2 minutes ago or less, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.mins_since_out", "lte", 2), "HOLD", "MULE_ACTIVITY")),
    # --- latest-value features ---
    ("If the method of the customer's latest password reset is \"CALL_CENTER\", hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.last_reset_method", "eq", "CALL_CENTER"), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the memo of the latest earlier transfer or MFS cash-out from the same account contains any of these, ignoring case: \"urgent\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     R(L("f.last_out_memo", "contains_any", ["urgent"]), "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    ("If the memo of the latest earlier transfer from the same account is \"loan\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     R(L("f.last_memo", "eq", "loan"), "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    ("If the new device of the customer's latest device change is \"D-77\", hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.new_device", "eq", "D-77"), "HOLD", "ACCOUNT_TAKEOVER")),
    # --- outgoing counts and sums ---
    (f"If the account made 3 or more {OUT} in the 25 minutes before this one, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.out_count_25m", "gte", 3), "HOLD", "MULE_ACTIVITY")),
    (f"If the number of {OUT} from the same account in the 60 minutes before this one is more than 8, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.out_cnt_60m", "gt", 8), "HOLD", "MULE_ACTIVITY")),
    (f"If the total amount of {OUT} from the same account in the 60 minutes before this one is more than 100000 Taka, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.out_sum_60m", "gt", 100000), "HOLD", "ACCOUNT_TAKEOVER")),
    (f"If the total amount of {OUT} from the same account in the 30 minutes before this one, including this one, is 150000 Taka or more, decline it as an account takeover and keep checking the rest.",
     R(L("f.out_sum_30m_inc", "gte", 150000), "DECLINE", "ACCOUNT_TAKEOVER")),
    ("If the total amount of transfers from the same account to payees the customer had never paid before in the 90 minutes before this one is 100000 Taka or more, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.out_new_sum_90m", "gte", 100000), "HOLD", "MULE_ACTIVITY")),
    ("If the total amount of the customer's transfers and logins in the 60 minutes before this one is 200000 Taka or more, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.cust_amt_60m", "gte", 200000), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the largest transfer from this account in the 60 minutes before this one is less than 1000 Taka, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.tr_max_60m", "lt", 1000), "HOLD", "MULE_ACTIVITY")),
    # --- MFS ---
    ("If the account made 2 or more MFS cash-outs in the 10 minutes before this one, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.cashouts_10m", "gte", 2), "HOLD", "MULE_ACTIVITY")),
    ("If the customer made at least 4 MFS cash-outs in the 60 minutes before this one, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.cash_count_60m", "gte", 4), "HOLD", "MULE_ACTIVITY")),
    ("If the largest MFS cash-out from the same account in the 45 minutes before this one was 20000 Taka or more, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.cash_max_45m", "gte", 20000), "HOLD", "MULE_ACTIVITY")),
    ("If the number of different agents that paid MFS cash-outs from the same account in the 90 minutes before this event, counting this one, is 3 or more, decline it as mule activity and keep checking the rest.",
     R(L("f.agents_90m", "gte", 3), "DECLINE", "MULE_ACTIVITY")),
    # --- logins / devices ---
    ("If the customer failed to log in 2 or more times in the 25 minutes before this one, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.failed_25m", "gte", 2), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the customer has failed to log in at least 3 times in the 60 minutes before this event, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.failed_logins_60m", "gte", 3), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the same device had 3 or more failed logins in the 30 minutes before this event, decline it as an account takeover and keep checking the rest.",
     R(L("f.dev_fail_30m", "gte", 3), "DECLINE", "ACCOUNT_TAKEOVER")),
    ("If the customer logged in from 3 or more different devices in the 60 minutes before this one, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.devices_60m", "gte", 3), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the number of different customers who logged in or made transfers on the same device in the 60 minutes before this one is 2 or more, hold it for the analysts as an account takeover and keep checking the rest.",
     R(L("f.dev_people_60m", "gte", 2), "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the same device made 2 or more transfers or MFS cash-outs of at least 10000 Taka in the 60 minutes before this one, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.dev_big_60m", "gte", 2), "HOLD", "MULE_ACTIVITY")),
    # --- cards ---
    ("If 3 or more card payments of 100 Taka or less were made with the same card in the 10 minutes before this one, decline it as card testing, freeze the account, and don't check any further rules.",
     R(L("f.small_card_10m", "gte", 3), "DECLINE", "CARD_TESTING", True, True)),
    ("If the same card made 2 or more card payments in the 5 minutes before this one, hold it for the analysts as card testing and keep checking the rest.",
     R(L("f.card_cnt_5m", "gte", 2), "HOLD", "CARD_TESTING")),
    ("If the same card made 4 or more card payments in the 10 minutes before this one, hold it for the analysts as card testing and keep checking the rest.",
     R(L("f.card_count_10m", "gte", 4), "HOLD", "CARD_TESTING")),
    ("If the number of card payments with the same card in the 15 minutes before this one is 5 or more, hold it for the analysts as card testing and keep checking the rest.",
     R(L("f.card_txn_15m", "gte", 5), "HOLD", "CARD_TESTING")),
    ("If the largest card payment on the same card in the 120 minutes before this one, counting this one, is 50000 Taka or more, hold it for the analysts as card testing and keep checking the rest.",
     R(L("f.card_max_120m", "gte", 50000), "HOLD", "CARD_TESTING")),
    ("If the largest card payment on the same card in the 30 minutes before this one is less than 200 Taka, hold it for the analysts as card testing and keep checking the rest.",
     R(L("f.card_max_30m", "lt", 200), "HOLD", "CARD_TESTING")),
    ("If the account paid 3 or more bills in the 20 minutes before this one, hold it for the analysts with no fraud reason and keep checking the rest.",
     R(L("f.bills_20m", "gte", 3), "HOLD", "NONE")),
    # --- payee fan-in ---
    ("If the number of different accounts that sent transfers to the same payee account in the 60 minutes before this one is 5 or more, decline it as mule activity and keep checking the rest.",
     R(L("f.payers_60m", "gte", 5), "DECLINE", "MULE_ACTIVITY")),
    ("If the number of different accounts that sent transfers to the same payee account in the 60 minutes before this one, counting this one, is 5 or more, decline it as mule activity and keep checking the rest.",
     R(L("f.senders_to_cp_60m", "gte", 5), "DECLINE", "MULE_ACTIVITY")),
    ("If the number of different accounts that sent transfers to the same payee account in the 15 minutes before this one, counting this one, is 3 or more, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.senders_15m", "gte", 3), "HOLD", "MULE_ACTIVITY")),
    ("If the number of different accounts that sent transfers to the same payee account in the 30 minutes before this one, counting this one, is 4 or more, hold it for the analysts as mule activity and keep checking the rest.",
     R(L("f.cp_senders_30m", "gte", 4), "HOLD", "MULE_ACTIVITY")),
    # --- the Night 0 shape, reworded ---
    (f"Decline it as an account takeover and freeze the account when both the customer's SIM was swapped 30 minutes ago or less and the account made at least 2 {OUT} in the 15 minutes before this one. Don't check any further rules.",
     R(ALL(L("f.mins_since_sim_swap", "lte", 30), L("f.out_count_15m", "gte", 2)), "DECLINE", "ACCOUNT_TAKEOVER", True, True)),
]

UNKNOWN_CASES = [
    # windows / measures the keyword table does not define -> a fact that reads as missing
    "If the customer failed to log in 2 or more times in the 15 minutes before this one, hold it for the analysts as an account takeover and keep checking the rest.",
    "If the customer's risk score is more than 80, decline it as an account takeover and keep checking the rest.",
]


@pytest.mark.parametrize("text,want", CASES, ids=[c[1]["when"].get("fact") or str(i) for i, c in enumerate(CASES)])
def test_paraphrase(text, want):
    got = parse_rule(text)
    assert got is not None, "parser gave up"
    norm, errors, lit = verify(got, text)
    assert not errors and not lit, (errors, lit, got)
    assert norm == want


def _facts(c, out):
    for k in ("all", "any"):
        if k in c:
            for x in c[k]:
                _facts(x, out)
            return out
    if "not" in c:
        return _facts(c["not"], out)
    out.append(c["fact"])
    return out


@pytest.mark.parametrize("text", UNKNOWN_CASES)
def test_undefined_reads_missing(text):
    got = parse_rule(text)
    assert got is not None
    facts = _facts(got["when"], [])
    assert any(f.startswith("unknown.") for f in facts), facts


# ---- round 2: phrasings written without looking at the parser ----
CASES_2 = [
    ("Hold it for the analysts as an account takeover if both of these are true: the customer's SIM was swapped 120 minutes ago or less, and either the payee is new or the amount is at least 30000 Taka. Keep checking the rest.",
     R(ALL(L("f.mins_since_sim_swap", "lte", 120), ANY(L("counterparty.is_new", "eq", True), L("event.amount", "gte", 30000))), "HOLD", "ACCOUNT_TAKEOVER")),
    ("Approve it with no fraud reason and don't check any further rules when any one of these is true: the amount is less than 100 Taka, it was sent by INTERNAL transfer, or the merchant's category is \"UTILITIES\".",
     R(ANY(L("event.amount", "lt", 100), L("event.rail", "eq", "INTERNAL"), L("event.merchant.category", "eq", "UTILITIES")), "APPROVE", "NONE", stop=True)),
    ("If the memo is equal to the string \"7000\", decline it as a social engineering scam and keep checking the rest.",
     R(L("event.memo", "eq", "7000"), "DECLINE", "SOCIAL_ENGINEERING_SCAM")),
    ("If the customer's average monthly outgoing amount is 0 or less, hold it for the analysts as a dormant reactivation and keep checking the rest.",
     R(L("event.customer.avg_monthly_out", "lte", 0), "HOLD", "DORMANT_REACTIVATION")),
    ("If the amount is more than -5 Taka, approve it with no fraud reason and keep checking the rest.",
     R(L("event.amount", "gt", -5), "APPROVE", "NONE")),
    ("If it is not the case that the payee's bank is one of these: \"Byte City Bank\", \"Eastern Bank\", hold it for the analysts as mule activity and keep checking the rest.",
     R(NOT(L("event.counterparty.bank", "in", ["Byte City Bank", "Eastern Bank"])), "HOLD", "MULE_ACTIVITY")),
    ("Decline it as card testing. The condition: the card was used online and the same card made 3 or more card payments in the 5 minutes before this one. Freeze the account and don't check any further rules.",
     R(ALL(L("event.entry_mode", "eq", "ONLINE"), L("f.card_cnt_5m", "gte", 3)), "DECLINE", "CARD_TESTING", True, True)),
    ("If the biller category is \"ELECTRICITY\" and the amount is more than 50000 Taka, hold it for the analysts with no fraud reason, and keep checking the rest.",
     R(ALL(L("event.biller_category", "eq", "ELECTRICITY"), L("event.amount", "gt", 50000)), "HOLD", "NONE")),
    ("If the payee's name contains any of these, ignoring case: \"crypto\", \"invest\", decline it as a social engineering scam and keep checking the rest.",
     R(L("event.counterparty.name", "contains_any", ["crypto", "invest"]), "DECLINE", "SOCIAL_ENGINEERING_SCAM")),
    ("If the customer is a student and the amount is 40000 Taka or more, hold it for the analysts as mule activity and keep checking the rest.",
     R(ALL(L("event.customer.segment", "eq", "STUDENT"), L("event.amount", "gte", 40000)), "HOLD", "MULE_ACTIVITY")),
    ("If the place the event was made is \"Dhaka\", approve it with no fraud reason and keep checking the rest.",
     R(L("event.geo", "eq", "Dhaka"), "APPROVE", "NONE")),
    ("If whether the payee is confirmed as a fraudster is true, decline it as mule activity, freeze the account, and don't check any further rules.",
     R(L("counterparty.confirmed_fraud", "eq", True), "DECLINE", "MULE_ACTIVITY", True, True)),
    ("If the customer's age band is \"18-25\" and the amount is 200 percent or more of the customer's average monthly outgoing amount, hold it for the analysts as mule activity and keep checking the rest.",
     R(ALL(L("event.customer.age_band", "eq", "18-25"), L("txn.amount_pct_of_monthly_avg", "gte", 200)), "HOLD", "MULE_ACTIVITY")),
    ("If the payee is new and it is not the case that it was made in the customer's home city, hold it for the analysts as an account takeover and keep checking the rest.",
     R(ALL(L("counterparty.is_new", "eq", True), NOT(L("txn.geo_is_home", "eq", True))), "HOLD", "ACCOUNT_TAKEOVER")),
]


@pytest.mark.parametrize("text,want", CASES_2, ids=[str(i) for i in range(len(CASES_2))])
def test_paraphrase_round2(text, want):
    got = parse_rule(text)
    assert got is not None, "parser gave up"
    norm, errors, lit = verify(got, text)
    assert not errors and not lit, (errors, lit, got)
    assert norm == want
