"""The keyword table (Rule Language section 2), as data.

FEATURES drives both the fact engine and the rule-compiler prompt, so the
two can never disagree.
"""
from dataclasses import dataclass, field
from typing import Callable, Optional

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

TYPE_NAMES = {
    "TRANSFER": "transfers", "MFS_CASHOUT": "MFS cash-outs", "CARD_TXN": "card payments",
    "BILL_PAY": "bill payments", "LOGIN": "logins", "DEVICE_CHANGE": "device changes",
    "SIM_SWAP": "SIM swaps", "PASSWORD_RESET": "password resets",
}
KEY_NAMES = {
    "account": "the same account (account_id)", "customer": "the same customer (customer.id)",
    "card": "the same card (card_id)", "device": "the same device (device_id)",
    "payee": "the same payee account (counterparty.account_id)",
}


@dataclass
class Feature:
    name: str
    agg: str            # count | distinct | sum | max | latest | mins_since
    types: tuple
    key: str
    window: Optional[int] = None
    include_current: bool = False
    field: Optional[str] = None          # distinct/latest field (dotted)
    filt: Optional[Callable] = None
    filt_text: str = ""

    @property
    def empty_missing(self):
        return self.agg in ("max", "latest", "mins_since")

    def describe(self):
        kinds = " or ".join(TYPE_NAMES[t] for t in self.types)
        codes = ", ".join(self.types)
        filt = f" {self.filt_text}" if self.filt_text else ""
        win = (f", whose time is in the {self.window} minutes before this event "
               f"(both ends included)") if self.window is not None else ""
        cur = (" The current event also counts if it qualifies." if self.include_current
               else (" The current event does not count." if self.window is not None else ""))
        if self.agg == "count":
            head = f"Number of earlier {kinds} ({codes}) of {KEY_NAMES[self.key]}{filt}{win}."
        elif self.agg == "distinct":
            head = (f"Number of different values of event.{self.field} among the earlier {kinds} "
                    f"({codes}) of {KEY_NAMES[self.key]}{filt}{win}.")
        elif self.agg == "sum":
            head = (f"Sum of event.amount over the earlier {kinds} ({codes}) of "
                    f"{KEY_NAMES[self.key]}{filt}{win}.")
        elif self.agg == "max":
            head = (f"Largest event.amount among the earlier {kinds} ({codes}) of "
                    f"{KEY_NAMES[self.key]}{filt}{win}.")
        elif self.agg == "latest":
            head = (f"The event.{self.field} of the latest earlier event among the {kinds} "
                    f"({codes}) of {KEY_NAMES[self.key]}{filt}.")
        else:
            head = (f"Whole minutes, rounded down, from the latest earlier event among the {kinds} "
                    f"({codes}) of {KEY_NAMES[self.key]}{filt} to this event.")
        tail = " Missing if none." if self.empty_missing else " 0 if none."
        return head + cur + tail


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _big(e):
    a = e.get("amount")
    return type(a) is int and a >= 10000


def _small(e):
    a = e.get("amount")
    return type(a) is int and a <= 100


def _new_payee(e):
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


F = Feature
_list = [
    F("f.agents_90m", "distinct", ("MFS_CASHOUT",), "account", 90, True, "agent_id"),
    F("f.bills_20m", "count", ("BILL_PAY",), "account", 20),
    F("f.card_30m", "count", ("CARD_TXN",), "card", 30),
    F("f.card_cnt_5m", "count", ("CARD_TXN",), "card", 5),
    F("f.card_count_10m", "count", ("CARD_TXN",), "card", 10),
    F("f.card_max_120m", "max", ("CARD_TXN",), "card", 120, True),
    F("f.card_max_30m", "max", ("CARD_TXN",), "card", 30),
    F("f.card_txn_15m", "count", ("CARD_TXN",), "card", 15),
    F("f.cash_count_60m", "count", ("MFS_CASHOUT",), "customer", 60),
    F("f.cash_max_45m", "max", ("MFS_CASHOUT",), "account", 45),
    F("f.cashouts_10m", "count", ("MFS_CASHOUT",), "account", 10),
    F("f.cp_senders_30m", "distinct", ("TRANSFER",), "payee", 30, True, "account_id"),
    F("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer", 60),
    F("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device", 60, filt=_big,
      filt_text="whose event.amount is at least 10000"),
    F("f.dev_fail_30m", "count", ("LOGIN",), "device", 30, filt=_failed,
      filt_text="whose event.success equals false"),
    F("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device", 60, field="customer.id"),
    F("f.devices_60m", "distinct", ("LOGIN",), "customer", 60, field="device_id"),
    F("f.failed_25m", "count", ("LOGIN",), "customer", 25, filt=_failed,
      filt_text="whose event.success equals false"),
    F("f.last_memo", "latest", ("TRANSFER",), "account", field="memo"),
    F("f.last_out_memo", "latest", ("TRANSFER", "MFS_CASHOUT"), "account", field="memo"),
    F("f.last_reset_method", "latest", ("PASSWORD_RESET",), "customer", field="method"),
    F("f.mins_since_device_change", "mins_since", ("DEVICE_CHANGE",), "customer"),
    F("f.mins_since_fail", "mins_since", ("LOGIN",), "customer", filt=_failed,
      filt_text="whose event.success equals false"),
    F("f.mins_since_login", "mins_since", ("LOGIN",), "customer", filt=_succeeded,
      filt_text="whose event.success equals true"),
    F("f.mins_since_out", "mins_since", OUT4, "account"),
    F("f.mins_since_reset", "mins_since", ("PASSWORD_RESET",), "customer"),
    F("f.mins_since_sim_swap", "mins_since", ("SIM_SWAP",), "customer"),
    F("f.new_device", "latest", ("DEVICE_CHANGE",), "customer", field="new_device_id"),
    F("f.out_cnt_60m", "count", OUT4, "account", 60),
    F("f.out_new_sum_90m", "sum", ("TRANSFER",), "account", 90, filt=_new_payee,
      filt_text="whose event.counterparty.first_seen is missing or null"),
    F("f.out_sum_30m_inc", "sum", OUT4, "account", 30, True),
    F("f.payers_60m", "distinct", ("TRANSFER",), "payee", 60, field="account_id"),
    F("f.senders_15m", "distinct", ("TRANSFER",), "payee", 15, True, "account_id"),
    F("f.senders_to_cp_60m", "distinct", ("TRANSFER",), "payee", 60, True, "account_id"),
    F("f.small_card_10m", "count", ("CARD_TXN",), "card", 10, filt=_small,
      filt_text="whose event.amount is at most 100"),
    F("f.tr_max_60m", "max", ("TRANSFER",), "account", 60),
]
for n in (20, 30, 45, 60):
    _list.append(F(f"f.failed_logins_{n}m", "count", ("LOGIN",), "customer", n, filt=_failed,
                   filt_text="whose event.success equals false"))
for n in (10, 15, 20, 25, 30):
    _list.append(F(f"f.out_count_{n}m", "count", OUT4, "account", n))
for n in (15, 30, 60, 90):
    _list.append(F(f"f.out_sum_{n}m", "sum", OUT4, "account", n))

FEATURES = {f.name: f for f in _list}

BUILTINS = {
    "account.balance": "integer. What the customer could still spend from account_id just before this event. Money-out events only.",
    "txn.hour": "integer 0-23. The hour a clock in Dhaka showed when the event happened. Money-out events only.",
    "txn.geo_is_home": "boolean. Whether geo is exactly customer.home_geo. Money-out events that carry a geo.",
    "txn.amount_pct_of_monthly_avg": "integer. floor(amount x 100 / max(1, avg_monthly_out)). Money-out events only.",
    "counterparty.is_new": "boolean. Whether this is a transfer to a payee this customer has never paid before (first_seen is null). Transfers only.",
    "counterparty.first_seen_days": "integer. How many days ago, on a Dhaka calendar, the customer first paid this payee. Missing if first_seen is null. Transfers only.",
    "counterparty.confirmed_fraud": "boolean. Whether the bank's analysts have confirmed this payee as a fraudster. Transfers only.",
    "counterparty.mins_since_beneficiary_add": "integer. Full minutes since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
}

EVENT_FIELDS = {
    "event.type": "The event type (LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT).",
    "event.amount": "The amount in whole Taka (money events).",
    "event.account_id": "The customer's own account (money events).",
    "event.customer.id": "The customer.",
    "event.customer.segment": "STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.",
    "event.customer.age_band": "18-25, 26-35, 36-45, 46-59 or 60+.",
    "event.customer.account_age_days": "Days since the customer's account was opened.",
    "event.customer.last_active_days": "Days since the customer was last active before tonight.",
    "event.customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka.",
    "event.customer.home_geo": "The customer's usual city or district.",
    "event.geo": "Where this event was made (transfer, MFS cash-out, login).",
    "event.device_id": "The device used (transfer, login, password reset).",
    "event.rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL.",
    "event.memo": "Free text the customer wrote on a transfer or MFS cash-out.",
    "event.counterparty.account_id": "The payee's account (transfer).",
    "event.counterparty.bank": "The payee's bank (transfer).",
    "event.counterparty.name": "The payee's name (transfer).",
    "event.counterparty.first_seen": "Date this customer first paid this payee, or null (transfer).",
    "event.agent_id": "The MFS agent who paid the cash out.",
    "event.card_id": "The card used (card payment).",
    "event.merchant.id": "The merchant (card payment).",
    "event.merchant.category": "What the merchant sells, e.g. GROCERY (card payment).",
    "event.merchant.country": "The merchant's country, e.g. BD (card payment).",
    "event.entry_mode": "How the card was used: ONLINE or POS.",
    "event.biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment).",
    "event.source": "Who paid the salary (salary credit).",
    "event.source_country": "Where the remittance came from (incoming remittance).",
    "event.success": "Whether the login worked (login).",
    "event.old_device_id": "The device before the change (device change).",
    "event.new_device_id": "The device after the change (device change).",
    "event.method": "How the password was reset, e.g. SMS_OTP (password reset).",
    "event.beneficiary.account_id": "The account saved as a payee (beneficiary add).",
    "event.beneficiary.bank": "The saved payee's bank (beneficiary add).",
    "event.beneficiary.name": "The saved payee's name (beneficiary add).",
    "event.ref_seq": "The seq of the earlier event the verdict is about (analyst verdict).",
    "event.verdict": "FRAUD or LEGIT (analyst verdict).",
}

# Facts that are reported in `facts` (everything except event.* fields).
REPORTABLE = set(BUILTINS) | set(FEATURES)
KNOWN = REPORTABLE | set(EVENT_FIELDS)

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE")
OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")


def keyword_table_text():
    lines = ["EVENT FIELDS (read from the current event; absent/null = missing):"]
    lines += [f"- {k}: {v}" for k, v in EVENT_FIELDS.items()]
    lines.append("\nBUILT-IN FACTS:")
    lines += [f"- {k}: {v}" for k, v in BUILTINS.items()]
    lines.append("\nFEATURES (computed from tonight's history):")
    lines += [f"- {f.name}: {f.describe()}" for f in FEATURES.values()]
    return "\n".join(lines)
