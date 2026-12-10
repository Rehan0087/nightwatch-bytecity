"""Facts and features (Rule Language §1.5, §1.6, §2).

Every fact is computed against the night's history: the valid, non-duplicate events
already processed, in seq order. Each history item is a dict with keys
`ev` (the raw event), `t` (epoch seconds of ts).
"""
import unicodedata
from datetime import date

from .validation import MONEY_OUT

MISSING = object()
OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

# Event field keywords defined by the keyword table. Anything else is missing.
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out",
    "event.customer.home_geo", "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method",
    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def get_path(ev: dict, path: str):
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    if cur is None or isinstance(cur, (list, dict)):
        return MISSING
    return cur


def _f(kind, types, key, window=None, inc=False, field=None, filt=None):
    return {"kind": kind, "types": set(types), "key": key, "window": window,
            "inc": inc, "field": field, "filt": filt}


def _failed(ev):
    return ev.get("success") is False


def _succeeded(ev):
    return ev.get("success") is True


FEATURES = {
    "f.agents_90m": _f("distinct", ["MFS_CASHOUT"], "account_id", 90, True, "agent_id"),
    "f.bills_20m": _f("count", ["BILL_PAY"], "account_id", 20),
    "f.card_30m": _f("count", ["CARD_TXN"], "card_id", 30),
    "f.card_cnt_5m": _f("count", ["CARD_TXN"], "card_id", 5),
    "f.card_count_10m": _f("count", ["CARD_TXN"], "card_id", 10),
    "f.card_max_120m": _f("max", ["CARD_TXN"], "card_id", 120, True, "amount"),
    "f.card_max_30m": _f("max", ["CARD_TXN"], "card_id", 30, False, "amount"),
    "f.card_txn_15m": _f("count", ["CARD_TXN"], "card_id", 15),
    "f.cash_count_60m": _f("count", ["MFS_CASHOUT"], "customer.id", 60),
    "f.cash_max_45m": _f("max", ["MFS_CASHOUT"], "account_id", 45, False, "amount"),
    "f.cashouts_10m": _f("count", ["MFS_CASHOUT"], "account_id", 10),
    "f.cp_senders_30m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 30, True, "account_id"),
    "f.cust_amt_60m": _f("sum", ["TRANSFER", "LOGIN"], "customer.id", 60, False, "amount"),
    "f.dev_big_60m": _f("count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60,
                        filt=lambda e: _amount_at_least(e, 10000)),
    "f.dev_fail_30m": _f("count", ["LOGIN"], "device_id", 30, filt=_failed),
    "f.dev_people_60m": _f("distinct", ["LOGIN", "TRANSFER"], "device_id", 60, False, "customer.id"),
    "f.devices_60m": _f("distinct", ["LOGIN"], "customer.id", 60, False, "device_id"),
    "f.failed_25m": _f("count", ["LOGIN"], "customer.id", 25, filt=_failed),
    "f.last_memo": _f("last", ["TRANSFER"], "account_id", field="memo"),
    "f.last_out_memo": _f("last", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo"),
    "f.last_reset_method": _f("last", ["PASSWORD_RESET"], "customer.id", field="method"),
    "f.mins_since_device_change": _f("since", ["DEVICE_CHANGE"], "customer.id"),
    "f.mins_since_fail": _f("since", ["LOGIN"], "customer.id", filt=_failed),
    "f.mins_since_login": _f("since", ["LOGIN"], "customer.id", filt=_succeeded),
    "f.mins_since_out": _f("since", OUT4, "account_id"),
    "f.mins_since_reset": _f("since", ["PASSWORD_RESET"], "customer.id"),
    "f.mins_since_sim_swap": _f("since", ["SIM_SWAP"], "customer.id"),
    "f.new_device": _f("last", ["DEVICE_CHANGE"], "customer.id", field="new_device_id"),
    "f.out_cnt_60m": _f("count", OUT4, "account_id", 60),
    "f.out_new_sum_90m": _f("sum", ["TRANSFER"], "account_id", 90, False, "amount",
                            filt=lambda e: get_path(e, "counterparty.first_seen") is MISSING),
    "f.out_sum_30m_inc": _f("sum", OUT4, "account_id", 30, True, "amount"),
    "f.payers_60m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 60, False, "account_id"),
    "f.senders_15m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 15, True, "account_id"),
    "f.senders_to_cp_60m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 60, True, "account_id"),
    "f.small_card_10m": _f("count", ["CARD_TXN"], "card_id", 10,
                           filt=lambda e: _amount_at_most(e, 100)),
    "f.tr_max_60m": _f("max", ["TRANSFER"], "account_id", 60, False, "amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f("count", ["LOGIN"], "customer.id", _n, filt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f("count", OUT4, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f("sum", OUT4, "account_id", _n, False, "amount")


def _amount_at_least(e, n):
    a = get_path(e, "amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= n


def _amount_at_most(e, n):
    a = get_path(e, "amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= n


KNOWN_FACTS = EVENT_FIELDS | BUILTINS | set(FEATURES)


def _tkey(v):
    """Distinct-value key: values of different JSON types differ."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    return (type(v).__name__, v)


def compute_feature(name: str, ev: dict, t: int, history: list):
    spec = FEATURES[name]
    key_val = get_path(ev, spec["key"])
    if key_val is MISSING:
        return MISSING
    kk = _tkey(key_val)
    kind, types, window, filt, field = spec["kind"], spec["types"], spec["window"], spec["filt"], spec["field"]

    def qualifies(e):
        if e.get("type") not in types:
            return False
        kv = get_path(e, spec["key"])
        if kv is MISSING or _tkey(kv) != kk:
            return False
        if filt is not None and not filt(e):
            return False
        return True

    items = []  # (event, t) in seq order
    for h in history:
        if window is not None and not (t - window * 60 <= h["t"] <= t):
            continue
        if qualifies(h["ev"]):
            items.append((h["ev"], h["t"]))
    if spec["inc"] and qualifies(ev):
        items.append((ev, t))

    if kind == "count":
        return len(items)
    if kind == "sum":
        s = 0
        for e, _ in items:
            a = get_path(e, field)
            if isinstance(a, int) and not isinstance(a, bool):
                s += a
        return s
    if kind == "max":
        vals = [get_path(e, field) for e, _ in items]
        vals = [a for a in vals if isinstance(a, int) and not isinstance(a, bool)]
        return max(vals) if vals else MISSING
    if kind == "distinct":
        vals = {_tkey(v) for v in (get_path(e, field) for e, _ in items) if v is not MISSING}
        return len(vals)
    if kind == "last":
        if not items:
            return MISSING
        return get_path(items[-1][0], field)
    if kind == "since":
        if not items:
            return MISSING
        return (t - items[-1][1]) // 60
    raise RuntimeError(kind)  # pragma: no cover


class FactContext:
    """Lazily computes and caches every fact for one event."""

    def __init__(self, ev: dict, t: int, history: list, available_before: int | None,
                 confirmed_fraud: set):
        self.ev, self.t, self.history = ev, t, history
        self.available_before = available_before
        self.confirmed_fraud = confirmed_fraud
        self.cache: dict = {}

    def get(self, name: str):
        if name in self.cache:
            return self.cache[name]
        v = self._compute(name)
        self.cache[name] = v
        return v

    def _compute(self, name: str):
        ev, t = self.ev, self.t
        etype = ev.get("type")
        if name in EVENT_FIELDS:
            return get_path(ev, name[len("event."):])
        if name in FEATURES:
            return compute_feature(name, ev, t, self.history)
        money_out = etype in MONEY_OUT
        if name == "account.balance":
            return self.available_before if money_out and self.available_before is not None else MISSING
        if name == "txn.hour":
            return int(ev["ts"][11:13]) if money_out else MISSING
        if name == "txn.geo_is_home":
            if not money_out:
                return MISSING
            geo = get_path(ev, "geo")
            home = get_path(ev, "customer.home_geo")
            if geo is MISSING:
                return MISSING
            return home is not MISSING and geo == home
        if name == "txn.amount_pct_of_monthly_avg":
            if not money_out:
                return MISSING
            avg = get_path(ev, "customer.avg_monthly_out")
            avg = avg if isinstance(avg, int) and not isinstance(avg, bool) else 0
            return ev["amount"] * 100 // max(1, avg)
        if etype != "TRANSFER":
            return MISSING
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            return (date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.confirmed_fraud
        if name == "counterparty.mins_since_beneficiary_add":
            cust = get_path(ev, "customer.id")
            payee = cp.get("account_id")
            last = None
            for h in self.history:
                e = h["ev"]
                if (e.get("type") == "BENEFICIARY_ADD" and get_path(e, "customer.id") == cust
                        and cust is not MISSING
                        and get_path(e, "beneficiary.account_id") == payee):
                    last = h["t"]
            if last is None:
                return MISSING
            return (t - last) // 60
        return MISSING


def to_json(v):
    return None if v is MISSING else v


# ---------------------------------------------------------------- conditions

def _jt(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    if isinstance(v, list):
        return "array"
    return "object"


def _eq(a, b):
    return _jt(a) == _jt(b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_cond(cond, ctx: FactContext) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    fact, op, val = cond.get("fact"), cond.get("op"), cond.get("value")
    v = ctx.get(fact) if fact in KNOWN_FACTS else MISSING
    if op == "is_missing":
        return v is MISSING or v is None
    if v is MISSING or v is None:
        return False
    if op == "eq":
        return _eq(v, val)
    if op == "neq":
        return _jt(v) == _jt(val) and v != val
    if op in ("gt", "gte", "lt", "lte"):
        if _jt(v) != "num" or _jt(val) != "num":
            return False
        return {"gt": v > val, "gte": v >= val, "lt": v < val, "lte": v <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(_eq(v, x) for x in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(val, list):
            return False
        nv = _norm(v)
        return any(isinstance(x, str) and _norm(x) in nv for x in val)
    return False


def cond_facts(cond, out: list):
    """Collect fact names read by a condition, in order, without duplicates."""
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                cond_facts(c, out)
            return
    if "not" in cond:
        cond_facts(cond["not"], out)
        return
    f = cond.get("fact")
    if isinstance(f, str) and f not in out:
        out.append(f)
