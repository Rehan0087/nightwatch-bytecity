"""Engine tests. The LLM is not called: compiled rules are seeded into the compiler cache by text."""
import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from app import compiler
from app.main import app, registry

NIGHT0 = json.loads((Path(__file__).parent / "night0.json").read_text())

T_ATO02 = NIGHT0["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
R2 = NIGHT0["deliveries"][4]["event"]["rules"]["rules"]
ATO02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}
ATO03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}


def seed(text, rule):
    compiler._cache[compiler._key(text)] = rule


seed(T_ATO02, ATO02)
seed(R2[0]["text"], ATO02)
seed(R2[1]["text"], ATO03)


@pytest.fixture
def client():
    registry.sessions.clear()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def post(c, ev):
    r = await c.post("/decide", json=ev)
    return r.status_code, r.json()


def ev_of(i):
    return copy.deepcopy(NIGHT0["deliveries"][i]["event"])


async def test_night0_in_grader_order(client):
    async with client as c:
        for d in NIGHT0["deliveries"]:
            pass
        # grader order: 1,2, then ooo wave [4,3], then 5,6,7
        order = [d for d in NIGHT0["deliveries"]]
        for d in order[:2]:
            assert await post(c, d["event"]) == (d["status"], d["body"])
        r4, r3 = await asyncio.gather(post(c, order[3]["event"]), _later(post(c, order[2]["event"])))
        assert r3 == (200, order[2]["body"]) and r4 == (200, order[3]["body"])
        for d in order[4:]:
            st, body = await post(c, d["event"])
            assert st == d["status"]
            exp = {k: v for k, v in d["body"].items() if k != "explanation"}
            got = {k: v for k, v in body.items() if k != "explanation"}
            assert got == exp
            # duplicates repeat the first answer
            assert await post(c, d["event"]) == (st, body)


async def _later(coro, s=0.05):
    await asyncio.sleep(s)
    return await coro


def start(sid="S-T", balance=80000, capacity=5, gap=200, rules=None, accounts=None):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
            "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": capacity, "gap_timeout_ms": gap,
                       "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
                       "rules": rules or {"version": "x", "default": {"decision": "APPROVE", "reason": "NONE"},
                                          "rules": []}}}


CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


def transfer(seq, amount, minute=10, sid="S-T", rail="NPSB", cp="X-9", first_seen=None, acct="A-1"):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER",
            "ts": f"2026-12-10T22:{minute:02d}:{seq % 60:02d}+06:00",
            "received_at": f"2026-12-10T22:{minute:02d}:{seq % 60:02d}+06:00",
            "customer": CUST, "account_id": acct, "amount": amount, "rail": rail, "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}


async def test_validation_errors(client):
    async with client as c:
        r = await c.post("/decide", content=b"{bad")
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
        r = await c.post("/decide", content=b"[1,2]")
        assert r.json() == {"error": "MALFORMED_JSON"}
        assert await post(c, transfer(2, 100)) == (400, {"error": "UNKNOWN_SESSION"})
        assert (await post(c, start()))[0] == 200
        e = transfer(2, 100); e["type"] = "WIRE"
        assert await post(c, e) == (400, {"error": "UNKNOWN_TYPE"})
        e = transfer(2, 100); del e["rail"]
        assert await post(c, e) == (400, {"error": "MISSING_FIELD"})
        e = transfer(2, 100); e["geo"] = None
        assert await post(c, e) == (400, {"error": "MISSING_FIELD"})
        assert await post(c, transfer(2, -5)) == (400, {"error": "INVALID_FIELD"})
        assert await post(c, transfer(2, 10.5)) == (400, {"error": "INVALID_FIELD"})
        e = transfer(2, 100); e["rail"] = "SWIFT"
        assert await post(c, e) == (400, {"error": "INVALID_FIELD"})
        e = transfer(2, 100); e["ts"] = "2026-12-10 22:00:00"
        assert await post(c, e) == (400, {"error": "INVALID_FIELD"})
        assert await post(c, transfer(2, 100, acct="A-404")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        assert await post(c, transfer(2, 100, rail="INTERNAL", cp="A-404")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        e = transfer(2, 100); e["memo"] = None  # memo may be null
        st, body = await post(c, e)
        assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 79900
        e2 = transfer(2, 200)
        assert await post(c, e2) == (409, {"error": "PAYLOAD_MISMATCH"})


async def test_gap_timeout_and_stale(client):
    async with client as c:
        await post(c, start(gap=200))
        # seq 2 is lost; 3 must be answered after the gap timeout
        st, body = await post(c, transfer(3, 1000))
        assert st == 200 and body["balance_after"] == 79000
        assert await post(c, transfer(2, 500)) == (409, {"error": "STALE_SEQ"})


async def test_out_of_order_wave(client):
    async with client as c:
        await post(c, start(gap=1500))
        res = await asyncio.gather(post(c, transfer(4, 30000)), _later(post(c, transfer(3, 30000))),
                                   _later(post(c, transfer(2, 30000)), 0.1))
        # processed 2,3,4 in order: the third one has insufficient funds
        assert [r[1]["decision"] for r in res] == ["DECLINE", "APPROVE", "APPROVE"]
        assert res[0][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert res[0][1]["balance_after"] == 20000


async def test_rush_concurrency(client):
    async with client as c:
        await post(c, start(balance=10000))
        res = await asyncio.gather(*(post(c, transfer(s, 1000)) for s in range(2, 32)))
        approved = sum(r[1]["decision"] == "APPROVE" for r in res)
        assert approved == 10
        assert min(r[1]["balance_after"] for r in res) == 0


HOLD_ALL = {"when": {"fact": "event.amount", "op": "gte", "value": 1}, "decision": "HOLD",
            "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}
DECL_FREEZE = {"when": {"fact": "event.amount", "op": "gte", "value": 5000}, "decision": "DECLINE",
               "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}
seed("HOLD-ALL", HOLD_ALL)
seed("DECL-FREEZE", DECL_FREEZE)


def rules(*pairs):
    return {"version": "t", "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": i, "priority": p, "enabled": True, "text": t} for i, p, t in pairs]}


async def test_hold_capacity_verdicts_and_internal(client):
    accts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
             {"account_id": "A-2", "customer_id": "C-2", "balance": 0}]
    async with client as c:
        await post(c, start(capacity=1, rules=rules(("H", 1, "HOLD-ALL")), accounts=accts))
        st, b = await post(c, transfer(2, 1000, rail="INTERNAL", cp="A-2"))
        assert b["decision"] == "HOLD" and b["balance_after"] == 9000 and b["matched_rules"] == ["H"]
        st, b = await post(c, transfer(3, 1000))
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b["matched_rules"] == ["H"] and b["balance_after"] == 8000
        v = {"session_id": "S-T", "seq": 4, "type": "ANALYST_VERDICT", "ts": "2026-12-10T22:30:00+06:00",
             "received_at": "2026-12-10T22:30:00+06:00", "ref_seq": 2, "verdict": "LEGIT"}
        assert (await post(c, v))[1]["decision"] == "ACK"
        sess = registry.sessions["S-T"]
        assert sess.available == {"A-1": 8000, "A-2": 1000}
        v2 = dict(v, seq=5, verdict="FRAUD", ts="2026-12-10T22:31:00+06:00", received_at="2026-12-10T22:31:00+06:00")
        await post(c, v2)  # already resolved: no money effect, but payee becomes confirmed fraud
        assert sess.available == {"A-1": 8000, "A-2": 1000}
        assert "A-2" in sess.confirmed_fraud


async def test_freeze(client):
    async with client as c:
        await post(c, start(rules=rules(("F", 1, "DECL-FREEZE"), ("H", 2, "HOLD-ALL"))))
        st, b = await post(c, transfer(2, 6000))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b["matched_rules"] == ["F"] and b["balance_after"] == 80000
        st, b = await post(c, transfer(3, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        sal = {"session_id": "S-T", "seq": 4, "type": "SALARY_CREDIT", "ts": "2026-12-10T22:40:00+06:00",
               "received_at": "2026-12-10T22:40:00+06:00", "customer": CUST, "account_id": "A-1",
               "amount": 500, "source": "ACME"}
        st, b = await post(c, sal)
        assert b["decision"] == "APPROVE" and b["balance_after"] == 80500


async def test_duplicate_while_waiting_and_multi_gap(client):
    async with client as c:
        await post(c, start(gap=200))
        # seqs 2 and 3 lost; 4 arrives twice while waiting -> both get the same answer
        a, b = await asyncio.gather(post(c, transfer(4, 1000)), _later(post(c, transfer(4, 1000))))
        assert a == b and a[1]["balance_after"] == 79000
        assert await post(c, transfer(3, 5)) == (409, {"error": "STALE_SEQ"})
        assert await post(c, transfer(2, 5)) == (409, {"error": "STALE_SEQ"})
        # different payload for a processed seq
        assert await post(c, transfer(4, 999)) == (409, {"error": "PAYLOAD_MISMATCH"})


async def test_verdict_edge_cases(client):
    accts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
             {"account_id": "A-2", "customer_id": "C-2", "balance": 0}]
    async with client as c:
        await post(c, start(capacity=5, rules=rules(("H", 1, "HOLD-ALL")), accounts=accts))
        v = {"session_id": "S-T", "seq": 2, "type": "ANALYST_VERDICT", "ts": "2026-12-10T22:05:00+06:00",
             "received_at": "2026-12-10T22:05:00+06:00", "ref_seq": 9, "verdict": "LEGIT"}
        assert (await post(c, v))[1] == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
        st, b = await post(c, transfer(3, 4000, rail="INTERNAL", cp="A-2"))
        assert b["decision"] == "HOLD" and b["balance_after"] == 6000
        v2 = dict(v, seq=4, ref_seq=3, ts="2026-12-10T22:30:00+06:00", received_at="2026-12-10T22:30:00+06:00")
        await post(c, v2)
        s = registry.sessions["S-T"]
        assert s.available == {"A-1": 6000, "A-2": 4000}
        # FRAUD on an already-captured hold: no money effect, payee flagged
        v3 = dict(v2, seq=5, verdict="FRAUD", ts="2026-12-10T22:31:00+06:00", received_at="2026-12-10T22:31:00+06:00")
        await post(c, v3)
        assert s.available == {"A-1": 6000, "A-2": 4000} and "A-2" in s.confirmed_fraud


def test_features_and_operators():
    from app.facts import FactContext, eval_cond, MISSING
    base = "2026-12-10T22:%02d:00+06:00"
    from app.validation import parse_ts
    hist = []
    def add(ev):
        hist.append({"ev": ev, "t": parse_ts(ev["ts"]), "seq": len(hist) + 2})
    add({"type": "LOGIN", "ts": base % 0, "customer": {"id": "C-1"}, "device_id": "D-1", "success": False})
    add({"type": "LOGIN", "ts": base % 10, "customer": {"id": "C-2"}, "device_id": "D-1", "success": True})
    add({"type": "TRANSFER", "ts": base % 20, "customer": {"id": "C-1"}, "account_id": "A-1", "amount": 12000,
         "device_id": "D-1", "counterparty": {"account_id": "X-1", "first_seen": None}, "memo": "Hello"})
    add({"type": "BENEFICIARY_ADD", "ts": base % 25, "customer": {"id": "C-1"}, "beneficiary": {"account_id": "X-1"}})
    cur = {"type": "TRANSFER", "ts": base % 50, "customer": {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 0},
           "account_id": "A-1", "amount": 300, "device_id": "D-1", "geo": "Dhaka",
           "counterparty": {"account_id": "X-1", "first_seen": "2026-12-01"}}
    ctx = FactContext(cur, parse_ts(cur["ts"]), hist, 5000, set())
    assert ctx.get("f.failed_logins_60m") == 1 and ctx.get("f.failed_logins_45m") == 0  # [22:05, 22:50]
    assert ctx.get("f.dev_people_60m") == 2
    assert ctx.get("f.dev_big_60m") == 1
    assert ctx.get("f.mins_since_out") == 30
    assert ctx.get("f.out_sum_30m_inc") == 12300 and ctx.get("f.out_sum_30m") == 12000
    assert ctx.get("f.senders_15m") == 1 and ctx.get("f.payers_60m") == 1
    assert ctx.get("f.last_memo") == "Hello" and ctx.get("f.tr_max_60m") == 12000
    assert ctx.get("f.out_new_sum_90m") == 12000
    assert ctx.get("counterparty.mins_since_beneficiary_add") == 25
    assert ctx.get("counterparty.first_seen_days") == 9 and ctx.get("counterparty.is_new") is False
    assert ctx.get("txn.amount_pct_of_monthly_avg") == 30000 and ctx.get("txn.geo_is_home") is True
    assert ctx.get("txn.hour") == 22 and ctx.get("account.balance") == 5000
    assert ctx.get("f.card_30m") is MISSING and ctx.get("f.mins_since_sim_swap") is MISSING
    assert ctx.get("f.cash_max_45m") is MISSING and ctx.get("f.cashouts_10m") == 0
    # operators: strict types, missing facts, not
    assert not eval_cond({"fact": "counterparty.is_new", "op": "eq", "value": 0}, ctx)
    assert not eval_cond({"fact": "f.mins_since_sim_swap", "op": "neq", "value": 5}, ctx)
    assert eval_cond({"not": {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 5}}, ctx)
    assert eval_cond({"fact": "f.mins_since_sim_swap", "op": "is_missing", "value": None}, ctx)
    assert eval_cond({"fact": "f.last_memo", "op": "contains_any", "value": ["xx", "hELLo"]}, ctx)
    assert eval_cond({"fact": "f.last_memo", "op": "contains_any", "value": [""]}, ctx)
    assert not eval_cond({"fact": "event.amount", "op": "in", "value": []}, ctx)
    assert eval_cond({"fact": "event.amount", "op": "not_in", "value": ["300"]}, ctx)
    assert not eval_cond({"fact": "event.amount", "op": "eq", "value": "300"}, ctx)
    assert eval_cond({"all": []}, ctx) and not eval_cond({"any": []}, ctx)
    assert not eval_cond({"fact": "risk.score", "op": "is_missing", "value": None}, ctx) is False
