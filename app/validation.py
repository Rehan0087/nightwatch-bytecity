"""Request validation for POST /decide (Problem Statement §7, §8.4)."""
import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def bad(code: str):
    raise ApiError(400, code)


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(v) -> int:
    """Return epoch seconds for a +06:00 timestamp, or raise INVALID_FIELD."""
    if not isinstance(v, str) or not TS_RE.match(v):
        bad("INVALID_FIELD")
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except ValueError:
        bad("INVALID_FIELD")


def check_date(v):
    if not isinstance(v, str) or not DATE_RE.match(v):
        bad("INVALID_FIELD")
    try:
        date.fromisoformat(v)
    except ValueError:
        bad("INVALID_FIELD")


# Field kinds: str, int (any), pos (positive int), nonneg (>=0 int), bool,
# ts, enum:<set>, obj:<spec>, date_or_null
def _check(obj: dict, spec: dict, missing_first: bool = True):
    # First pass: presence (absent or null => MISSING_FIELD), except nullable kinds.
    for name, kind in spec.items():
        if kind == "optional_str":
            continue
        if name not in obj:
            bad("MISSING_FIELD")
        if obj[name] is None and kind != "date_or_null":
            bad("MISSING_FIELD")
    for name, kind in spec.items():
        v = obj.get(name)
        if kind == "str":
            if not isinstance(v, str):
                bad("INVALID_FIELD")
        elif kind == "optional_str":
            if v is not None and not isinstance(v, str):
                bad("INVALID_FIELD")
        elif kind == "pos":
            if not is_int(v) or v <= 0:
                bad("INVALID_FIELD")
        elif kind == "nonneg":
            if not is_int(v) or v < 0:
                bad("INVALID_FIELD")
        elif kind == "int":
            if not is_int(v):
                bad("INVALID_FIELD")
        elif kind == "bool":
            if not isinstance(v, bool):
                bad("INVALID_FIELD")
        elif kind == "ts":
            parse_ts(v)
        elif kind == "date_or_null":
            if v is not None:
                check_date(v)
        elif kind == "object":
            if not isinstance(v, dict):
                bad("INVALID_FIELD")
        elif isinstance(kind, set):
            if not isinstance(v, str) or v not in kind:
                bad("INVALID_FIELD")
        elif isinstance(kind, dict):
            if not isinstance(v, dict):
                bad("INVALID_FIELD")
            _check(v, kind)
        else:  # pragma: no cover
            raise RuntimeError(kind)


CUSTOMER = {
    "id": "str", "segment": SEGMENTS, "age_band": AGE_BANDS,
    "account_age_days": "nonneg", "last_active_days": "nonneg",
    "avg_monthly_out": "nonneg", "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": "date_or_null"}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}

TYPE_SPECS = {
    "ANALYST_VERDICT": {"ref_seq": "pos", "verdict": VERDICTS},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "biller_category": "str"},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "card_id": "str",
                 "merchant": MERCHANT, "entry_mode": ENTRY_MODES},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": CUSTOMER, "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "agent_id": "str",
                    "geo": "str", "memo": "optional_str"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "source_country": "str"},
    "RULES_UPDATE": {"rules": "object"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": "object"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "rail": RAILS,
                 "device_id": "str", "geo": "str", "counterparty": COUNTERPARTY, "memo": "optional_str"},
}

CONFIG = {
    "night_start": "ts", "night_end": "ts", "hold_capacity_per_hour": "nonneg",
    "gap_timeout_ms": "nonneg", "rules": "object",
}
ACCOUNT = {"account_id": "str", "customer_id": "str", "balance": "nonneg"}


def validate(ev) -> None:
    """Raise ApiError(400, ...) if the event is invalid. Session-level checks are done elsewhere."""
    if not isinstance(ev, dict):
        bad("MALFORMED_JSON")
    # Envelope presence
    for f in ("session_id", "seq", "type", "ts", "received_at"):
        if f not in ev or ev[f] is None:
            bad("MISSING_FIELD")
    if not isinstance(ev["type"], str):
        bad("INVALID_FIELD")
    if ev["type"] not in EVENT_TYPES:
        bad("UNKNOWN_TYPE")
    spec = TYPE_SPECS[ev["type"]]
    # Type-specific presence before type checks so a missing field wins.
    for name, kind in spec.items():
        if kind == "optional_str":
            continue
        if name not in ev or ev[name] is None:
            bad("MISSING_FIELD")
    if not isinstance(ev["session_id"], str):
        bad("INVALID_FIELD")
    if not is_int(ev["seq"]) or ev["seq"] < 1:
        bad("INVALID_FIELD")
    ts = parse_ts(ev["ts"])
    rcv = parse_ts(ev["received_at"])
    if rcv < ts:
        bad("INVALID_FIELD")
    _check(ev, spec)
    if ev["type"] == "SESSION_START":
        cfg = ev["config"]
        _check(cfg, CONFIG)
        accts = cfg.get("accounts")
        if accts is None:
            bad("MISSING_FIELD")
        if not isinstance(accts, list):
            bad("INVALID_FIELD")
        for a in accts:
            if not isinstance(a, dict):
                bad("INVALID_FIELD")
            _check(a, ACCOUNT)
