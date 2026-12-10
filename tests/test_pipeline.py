import asyncio
import json

import httpx
import orjson

from app import compiler, session
from app.evaluator import leaf
from app.main import app
from tests.test_bc import CUST, T0, ts


async def json_llm(text):  # rule text IS the compiled JSON in these tests
    return json.loads(text.split("|||")[0])


def setup():
    compiler._cache.clear(); compiler._rulesets.clear()
    compiler._llm = json_llm
    compiler.CACHE_FILE = "/tmp/claude-501/nw_test_cache.json"
    session.SESSIONS.clear()


def rule(rid, when, decision, reason="NONE", freeze=False, stop=False, prio=10, enabled=True):
    return {"id": rid, "priority": prio, "enabled": enabled,
            "text": json.dumps({"when": when, "decision": decision, "reason": reason,
                                "freeze": freeze, "stop": stop}) + (" ||| freeze the account" if freeze else "")}


def start(sid, rules, cap=5, accounts=None):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": T0, "received_at": T0,
            "config": {"night_start": T0, "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
                       "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
                                                {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules}}}


def tr(sid, seq, amount, rail="NPSB", cp="X-1", first_seen=None, minute=None, **kw):
    m = seq if minute is None else minute
    e = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
         "customer": dict(CUST), "account_id": "A-1", "amount": amount, "rail": rail,
         "device_id": "D-1", "geo": "Dhaka",
         "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}
    e.update(kw)
    return e


def ev(sid, seq, typ, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(seq), "received_at": ts(seq)}
    e.update(kw)
    return e


async def post(c, e):
    r = await c.post("/decide", content=orjson.dumps(e))
    return r.status_code, r.json()


def run(coro):
    setup()

    async def wrap():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            await coro(c)
    asyncio.run(wrap())


BIG = {"fact": "event.amount", "op": "gte", "value": 100}


def test_hold_capacity_and_verdicts():
    async def go(c):
        await post(c, start("S", [rule("H", BIG, "HOLD", "MULE_ACTIVITY")], cap=1))
        s, b = await post(c, tr("S", 2, 200))
        assert (b["decision"], b["reason_codes"], b["balance_after"]) == ("HOLD", ["MULE_ACTIVITY"], 800)
        s, b = await post(c, tr("S", 3, 100))
        assert (b["decision"], b["reason_codes"], b["matched_rules"], b["balance_after"]) == \
            ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["H"], 700)
        await post(c, ev("S", 4, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))  # release 200
        s, b = await post(c, tr("S", 5, 50, cp="X-1"))  # under 100 -> default approve
        assert b["balance_after"] == 850
        await post(c, ev("S", 6, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))  # already resolved
        s, b = await post(c, tr("S", 7, 10))
        assert b["balance_after"] == 840
    run(go)


def test_freeze_and_money_in():
    async def go(c):
        await post(c, start("S", [rule("D", BIG, "DECLINE", "ACCOUNT_TAKEOVER", freeze=True, stop=True)]))
        s, b = await post(c, tr("S", 2, 500))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b["balance_after"] == 1000
        s, b = await post(c, tr("S", 3, 1))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        s, b = await post(c, ev("S", 4, "SALARY_CREDIT", customer=dict(CUST), account_id="A-1", amount=5, source="X"))
        assert (b["decision"], b["balance_after"]) == ("APPROVE", 1005)
    run(go)


def test_insufficient_and_internal():
    async def go(c):
        await post(c, start("S", [rule("H", {"fact": "event.amount", "op": "eq", "value": 300}, "HOLD")]))
        s, b = await post(c, tr("S", 2, 5000))
        assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 1000
        await post(c, tr("S", 3, 100, rail="INTERNAL", cp="A-2"))
        assert session.SESSIONS["S"].balances["A-2"] == 100
        await post(c, tr("S", 4, 300, rail="INTERNAL", cp="A-2"))  # HOLD
        assert session.SESSIONS["S"].balances["A-2"] == 100
        await post(c, ev("S", 5, "ANALYST_VERDICT", ref_seq=4, verdict="LEGIT"))
        assert session.SESSIONS["S"].balances == {"A-1": 600, "A-2": 400}
    run(go)


def test_confirmed_fraud_fact():
    async def go(c):
        await post(c, start("S", [rule("CF", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                                       "DECLINE", "MULE_ACTIVITY")]))
        s, b = await post(c, tr("S", 2, 10, cp="X-9"))
        assert b["facts"] == {"counterparty.confirmed_fraud": False}
        await post(c, ev("S", 3, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        s, b = await post(c, tr("S", 4, 10, cp="X-9"))
        assert b["decision"] == "DECLINE" and b["facts"] == {"counterparty.confirmed_fraud": True}
    run(go)


def test_rush_hour_no_overdraft():
    async def go(c):
        await post(c, start("S", []))
        res = await asyncio.gather(*(post(c, tr("S", i, 100, minute=10)) for i in range(2, 32)))
        dec = [b["decision"] for _, b in res]
        assert dec.count("APPROVE") == 10 and dec.count("DECLINE") == 20
        assert session.SESSIONS["S"].balances["A-1"] == 0
    run(go)


def test_features_inc_exc_and_types():
    async def go(c):
        rules = [rule("R", {"all": [
            {"fact": "f.out_sum_30m", "op": "gte", "value": 0},
            {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 0},
            {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 0},
            {"fact": "f.payers_60m", "op": "gte", "value": 0},
            {"fact": "f.tr_max_60m", "op": "is_missing"},
            {"fact": "f.dev_fail_30m", "op": "gte", "value": 0},
            {"fact": "f.mins_since_login", "op": "is_missing"},
            {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 0},
            {"fact": "counterparty.first_seen_days", "op": "gte", "value": 0},
            {"fact": "f.risk_score", "op": "is_missing"},
            {"fact": "event.amount", "op": "gt", "value": 0}]}, "HOLD")]
        await post(c, start("S", rules, cap=99))
        await post(c, ev("S", 2, "LOGIN", customer=dict(CUST), device_id="D-1", geo="Dhaka", success=False))
        s, b = await post(c, tr("S", 3, 30, first_seen="2026-12-01"))
        f = b["facts"]
        assert f == {"f.out_sum_30m": 0, "f.out_sum_30m_inc": 30, "f.senders_to_cp_60m": 1, "f.payers_60m": 0,
                     "f.tr_max_60m": None, "f.dev_fail_30m": 1, "f.mins_since_login": None,
                     "txn.amount_pct_of_monthly_avg": 0, "counterparty.first_seen_days": 9}, f
        assert b["decision"] == "HOLD"
        s, b = await post(c, tr("S", 4, 40))
        assert b["facts"]["f.out_sum_30m"] == 30 and b["facts"]["f.tr_max_60m"] == 30
        assert b["facts"]["counterparty.first_seen_days"] is None
    run(go)


def test_leaf_strictness():
    assert leaf(True, "eq", 1) is False
    assert leaf(1, "eq", True) is False
    assert leaf(None, "neq", 5) is False
    assert leaf(None, "not_in", [1]) is False
    assert leaf("x", "not_in", []) is True
    assert leaf(5, "in", ["5"]) is False
    assert leaf("Hello WORLD", "contains_any", ["world"]) is True
    assert leaf("abc", "contains_any", [""]) is True
    assert leaf(5, "contains_any", ["5"]) is False
    assert leaf(2**40, "gt", 2**39) is True
