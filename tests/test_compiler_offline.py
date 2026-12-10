"""Compiler checks that need no LLM: outcome parsing, validators, canonical form and voting."""
from app import compiler


def test_parse_outcome():
    o = compiler.parse_outcome("Decline it as an account takeover and freeze the account when X; "
                               "don't check any further rules.")
    assert o == {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}
    o = compiler.parse_outcome('Hold it for the analysts with no fraud reason if the memo has "decline", keep checking the rest.')
    assert o["decision"] == "HOLD" and o["reason"] == "NONE" and o["stop"] is False and o["freeze"] is False


def test_validators():
    t = "If the account made 2 or more outgoing payments in the 10 minutes before this one, hold it ..."
    ok = {"when": {"fact": "f.out_count_10m", "op": "gte", "value": 2}, "decision": "HOLD", "reason": "NONE"}
    assert compiler.validate_rule(ok, t) == []
    wrong_window = {**ok, "when": {"fact": "f.out_count_15m", "op": "gte", "value": 2}}
    assert any("window" in p for p in compiler.validate_rule(wrong_window, t))
    t2 = "the total in the 30 minutes before this one, this one included, is 500 or more"
    excl = {**ok, "when": {"fact": "f.out_sum_30m", "op": "gte", "value": 500}}
    assert any("f.out_sum_30m_inc" in p for p in compiler.validate_rule(excl, t2))
    t3 = 'the payee name is "Rakib" and the amount is 5 or more'
    miss = {**ok, "when": {"fact": "event.amount", "op": "gte", "value": 5}}
    assert any("Rakib" in p for p in compiler.validate_rule(miss, t3))
    assert any("unknown fact" in p for p in compiler.validate_rule(
        {**ok, "when": {"fact": "amount", "op": "gte", "value": 5}}, t3))


def test_canon_and_vote():
    a = {"all": [{"fact": "event.type", "op": "eq", "value": "CARD_TXN"},
                 {"fact": "event.entry_mode", "op": "eq", "value": "POS"}]}
    b = {"fact": "event.entry_mode", "op": "eq", "value": "POS"}
    assert compiler.canon_when(a, True) == compiler.canon_when(b, True)
    c = {"any": [{"fact": "event.rail", "op": "eq", "value": "NPSB"}, {"fact": "event.rail", "op": "eq", "value": "BEFTN"}]}
    assert compiler.canon_when(c) == {"fact": "event.rail", "op": "in", "value": ["BEFTN", "NPSB"]}
    out = {"decision": "HOLD", "reason": "NONE", "freeze": False, "stop": False}
    r1, r2, r3 = ({"when": w, **out} for w in (b, a, {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}))
    # two voters agree on the meaning (b and a); within it the exact form with more weight wins
    assert compiler._vote([(r3, 1.0, 0), (r1, 1.0, 1), (r2, 1.0, 2), (r1, 0.5, 3)]) == r1


async def test_translate_survives_bad_replies(monkeypatch):
    """None content, non-object JSON and HTTP-ish failures are retried; soft problems lower the vote."""
    replies = iter([None, "[1, 2]", '{"when": {"fact": "event.amount", "op": "gte", "value": 99}, '
                                    '"decision": "HOLD", "reason": "NONE", "freeze": false, "stop": false}'])

    async def fake(messages, model=None):
        return next(replies)
    monkeypatch.setattr(compiler, "_call_llm", fake)
    monkeypatch.setattr(compiler.asyncio, "sleep", _nosleep)
    r = await compiler._translate("the amount is 5 or more, hold it, keep checking the rest")
    assert r["_soft_problems"] == 1  # survived None and a non-object reply; 99 is not in the text

    replies2 = iter(['{"when": {"fact": "event.amount", "op": "gte", "value": 99}, "decision": "HOLD", '
                     '"reason": "NONE", "freeze": false, "stop": false}'] * 2 + [None])

    async def fake2(messages, model=None):
        return next(replies2)
    monkeypatch.setattr(compiler, "_call_llm", fake2)
    r = await compiler._translate("the amount is 5 or more, hold it, keep checking the rest")
    assert r["_soft_problems"] and r["when"]["value"] == 99


async def _nosleep(_):
    return None
