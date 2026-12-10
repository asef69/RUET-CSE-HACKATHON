"""Built-in facts and features (Rule Language 1.5, 1.6)."""
from .keywords import BUILTINS, EVENT_FIELDS, FEATURES
from .timeutil import parse_date
from .validate import MONEY_OUT


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()


def get_path(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def hk(v):
    """Hashable key that keeps values of different JSON types apart."""
    if type(v) is bool:
        return ("bool", v)
    if isinstance(v, (int, float)):
        return ("num", v)
    if isinstance(v, str):
        return ("str", v)
    return ("other", repr(v))


KEY_PATHS = {
    "account": "account_id", "customer": "customer.id", "card": "card_id",
    "device": "device_id", "payee": "counterparty.account_id",
}


def entity_keys(ev):
    out = []
    for name, path in KEY_PATHS.items():
        v = get_path(ev, path)
        if v is not MISSING:
            out.append((name, hk(v)))
    return out


class FactContext:
    """Computes facts for one money-out event, before it joins the history."""

    def __init__(self, session, ev, dt, t):
        self.s, self.ev, self.dt, self.t = session, ev, dt, t
        self.cache = {}

    def get(self, name):
        if name in self.cache:
            return self.cache[name]
        if name.startswith("event."):
            v = get_path(self.ev, name[6:]) if name in EVENT_FIELDS else MISSING
        elif name in BUILTINS:
            v = self._builtin(name)
        elif name in FEATURES:
            v = self._feature(FEATURES[name])
        else:
            v = MISSING
        self.cache[name] = v
        return v

    # ----- built-ins -----
    def _builtin(self, name):
        ev, s = self.ev, self.s
        typ = ev["type"]
        if typ not in MONEY_OUT:
            return MISSING
        if name == "account.balance":
            return s.accounts[ev["account_id"]]
        if name == "txn.hour":
            return self.dt.hour
        if name == "txn.geo_is_home":
            geo = ev.get("geo")
            if geo is None:
                return MISSING
            return geo == ev["customer"]["home_geo"]
        if name == "txn.amount_pct_of_monthly_avg":
            return ev["amount"] * 100 // max(1, ev["customer"]["avg_monthly_out"])
        if typ != "TRANSFER":
            return MISSING
        cp = ev["counterparty"]
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            d = parse_date(cp.get("first_seen"))
            return MISSING if d is None else (self.dt.date() - d).days
        if name == "counterparty.confirmed_fraud":
            return cp["account_id"] in s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid = ev["customer"]["id"]
            for h in reversed(s.index.get(("customer", hk(cid)), [])):
                if h.type == "BENEFICIARY_ADD" and get_path(
                        h.ev, "beneficiary.account_id") == cp["account_id"]:
                    return (self.t - h.t) // 60
            return MISSING
        return MISSING

    # ----- features -----
    def _feature(self, f):
        kv = get_path(self.ev, KEY_PATHS[f.key])
        if kv is MISSING:
            return MISSING
        lo = self.t - f.window * 60 if f.window is not None else None
        rows = []  # (event, t)
        for h in self.s.index.get((f.key, hk(kv)), []):
            if h.type in f.types and (lo is None or h.t >= lo) and (f.filt is None or f.filt(h.ev)):
                rows.append((h.ev, h.t))
        if f.include_current and self.ev["type"] in f.types and (f.filt is None or f.filt(self.ev)):
            rows.append((self.ev, self.t))
        if f.agg == "count":
            return len(rows)
        if f.agg == "distinct":
            return len({hk(v) for v in (get_path(e, f.field) for e, _ in rows) if v is not MISSING})
        amounts = [e.get("amount") for e, _ in rows if type(e.get("amount")) is int]
        if f.agg == "sum":
            return sum(amounts)
        if f.agg == "max":
            return max(amounts) if amounts else MISSING
        if not rows:
            return MISSING
        last_ev, last_t = rows[-1]
        if f.agg == "latest":
            return get_path(last_ev, f.field)
        return (self.t - last_t) // 60  # mins_since
