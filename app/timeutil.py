"""Strict timestamp handling. Every timestamp is Dhaka local time (+06:00), whole seconds."""
import re
from datetime import date, datetime

_TS = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00$")
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_EPOCH = datetime(2000, 1, 1)


def parse_ts(s):
    """Return a naive datetime in Dhaka local time, or None if malformed."""
    if type(s) is not str:
        return None
    m = _TS.match(s)
    if not m:
        return None
    try:
        return datetime(*(int(g) for g in m.groups()))
    except ValueError:
        return None


def parse_date(s):
    if type(s) is not str or not _DATE.match(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def secs(dt):
    """Whole seconds since a fixed local epoch (only differences matter)."""
    return int((dt - _EPOCH).total_seconds())
