"""Spec conformance: Problem Statement 7, 8.4, 10 and Rule Language edge cases."""
import asyncio
import json

from app import compiler, session
from app.compiler import clean_cond
from tests.test_pipeline import BIG, CUST, ev, post, rule, run, start, tr, ts


def bad(e, code):
    async def go(c):
        await post(c, start("S", []))
        st, b = await post(c, e)
        assert (st, b) == (400, {"error": code}), (e, st, b)
    run(go)


def test_envelope_types():
    bad({**tr("S", 2, 10), "session_id": 5}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "seq": 0}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "seq": -3}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "seq": 2.0}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "type": None}, "MISSING_FIELD")
    bad({**tr("S", 2, 10), "ts": "2026-12-10T23:00:00Z"}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "ts": "2026-02-30T23:00:00+06:00"}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "received_at": "yesterday"}, "INVALID_FIELD")


def test_field_types():
    bad({**tr("S", 2, 10), "amount": True}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "amount": -5}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "amount": "10"}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "memo": 7}, "INVALID_FIELD")
    bad({**tr("S", 2, 10), "customer": "C-1"}, "INVALID_FIELD")
    e = tr("S", 2, 10); del e["customer"]["home_geo"]
    bad(e, "MISSING_FIELD")
    e = tr("S", 2, 10); e["customer"]["account_age_days"] = "900"
    bad(e, "INVALID_FIELD")
    e = tr("S", 2, 10); e["customer"]["age_band"] = "60"
    bad(e, "INVALID_FIELD")
    e = tr("S", 2, 10); e["counterparty"]["first_seen"] = 20261201
    bad(e, "INVALID_FIELD")
    bad(ev("S", 2, "ANALYST_VERDICT", ref_seq="1", verdict="FRAUD"), "INVALID_FIELD")
    bad(ev("S", 2, "ANALYST_VERDICT", ref_seq=1, verdict="MAYBE"), "INVALID_FIELD")
    bad(ev("S", 2, "CARD_TXN", customer=dict(CUST), account_id="A-1", amount=5, card_id="K",
           merchant={"id": "M", "category": "G", "country": "BD"}, entry_mode="CHIP"), "INVALID_FIELD")
    bad(ev("S", 2, "CARD_TXN", customer=dict(CUST), account_id="A-1", amount=5, card_id="K",
           merchant="M", entry_mode="POS"), "INVALID_FIELD")
    bad(ev("S", 2, "LOGIN", customer=dict(CUST), device_id="D", geo="G", success="false"), "INVALID_FIELD")
    bad(ev("S", 2, "RULES_UPDATE", rules="new rules"), "INVALID_FIELD")
    bad(ev("S", 2, "BILL_PAY", customer=dict(CUST), account_id="A-1", amount=5), "MISSING_FIELD")


def test_memo_optional_and_extra_fields_ignored():
    async def go(c):
        await post(c, start("S", [rule("M", {"fact": "event.memo", "op": "is_missing"}, "HOLD")], cap=99))
        st, b = await post(c, {**tr("S", 2, 10), "memo": None, "weird_extra": {"x": 1}})
        assert st == 200 and b["decision"] == "HOLD", b
        st, b = await post(c, ev("S", 3, "MFS_CASHOUT", customer=dict(CUST), account_id="A-1", amount=5,
                                 agent_id="AG", geo="Dhaka", memo="cash"))
        assert st == 200 and b["decision"] == "APPROVE", b
    run(go)


def test_invalid_event_repeated_is_still_400_and_does_not_block():
    async def go(c):
        await post(c, start("S", []))
        for _ in range(2):
            assert (await post(c, tr("S", 2, 0)))[0] == 400
        st, b = await post(c, tr("S", 2, 10))
        assert st == 200 and b["balance_after"] == 990
    run(go)


def test_verdict_edge_cases():
    async def go(c):
        await post(c, start("S", [rule("H", BIG, "HOLD", "MULE_ACTIVITY")], cap=99))
        await post(c, ev("S", 2, "ANALYST_VERDICT", ref_seq=9, verdict="FRAUD"))   # future: no effect
        st, b = await post(c, tr("S", 3, 50))                                      # approved, not a hold
        assert b["balance_after"] == 950
        await post(c, ev("S", 4, "ANALYST_VERDICT", ref_seq=3, verdict="FRAUD"))   # not a HOLD: no money
        st, b = await post(c, tr("S", 5, 10, cp="X-2"))
        assert b["balance_after"] == 940
        st, b = await post(c, tr("S", 6, 100, cp="X-3"))                           # HOLD
        assert b["decision"] == "HOLD" and b["balance_after"] == 840
        await post(c, ev("S", 7, "ANALYST_VERDICT", ref_seq=6, verdict="LEGIT"))   # capture
        await post(c, ev("S", 8, "ANALYST_VERDICT", ref_seq=6, verdict="FRAUD"))   # already resolved
        st, b = await post(c, tr("S", 9, 1, cp="X-3"))
        assert b["balance_after"] == 839
        # a FRAUD verdict on a transfer marks its payee whatever was decided (10.4)
        s = session.SESSIONS["S"]
        assert {"X-1", "X-3"} <= s.fraud_payees
    run(go)


def test_default_hold_uses_capacity_and_default_reason():
    async def go(c):
        await post(c, start("S", [], cap=1))
        s = session.SESSIONS["S"]
        # change default to HOLD / DORMANT_REACTIVATION via a rules update
        await post(c, ev("S", 2, "RULES_UPDATE", rules={"version": "x", "default": {"decision": "HOLD", "reason": "DORMANT_REACTIVATION"}, "rules": []}))
        st, b = await post(c, tr("S", 3, 10))
        assert (b["decision"], b["reason_codes"], b["matched_rules"]) == ("HOLD", ["DORMANT_REACTIVATION"], [])
        st, b = await post(c, tr("S", 4, 10))
        assert (b["decision"], b["reason_codes"]) == ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"])
        assert b["balance_after"] == 980
    run(go)


def test_hold_capacity_is_per_clock_hour():
    async def go(c):
        await post(c, start("S", [rule("H", BIG, "HOLD")], cap=1))
        a = tr("S", 2, 100); a["ts"] = a["received_at"] = "2026-12-10T23:59:00+06:00"
        b_ = tr("S", 3, 100); b_["ts"] = b_["received_at"] = "2026-12-11T00:00:00+06:00"
        assert (await post(c, a))[1]["decision"] == "HOLD"
        assert (await post(c, b_))[1]["decision"] == "HOLD"
    run(go)


def test_stop_and_multi_match():
    async def go(c):
        rules = [rule("A", BIG, "HOLD", "MULE_ACTIVITY", prio=1),
                 rule("B", BIG, "DECLINE", "CARD_TESTING", prio=2, stop=True),
                 rule("C", BIG, "DECLINE", "ACCOUNT_TAKEOVER", prio=3, freeze=True),
                 rule("D", BIG, "HOLD", prio=2, enabled=False)]
        await post(c, start("S", rules))
        st, b = await post(c, tr("S", 2, 200))
        assert b["matched_rules"] == ["A", "B"] and b["decision"] == "DECLINE"
        assert b["reason_codes"] == ["MULE_ACTIVITY", "CARD_TESTING"] and b["actions"] == []
    run(go)


def test_priority_tie_broken_by_id():
    async def go(c):
        rules = [rule("R-b", BIG, "HOLD", prio=5, stop=True), rule("R-a", BIG, "DECLINE", prio=5, stop=True)]
        await post(c, start("S", rules))
        st, b = await post(c, tr("S", 2, 200))
        assert b["matched_rules"] == ["R-a"]
    run(go)


def test_clean_cond_coerces_integral_floats():
    assert clean_cond({"fact": "event.amount", "op": "gte", "value": 50000.0})["value"] == 50000
    assert type(clean_cond({"fact": "event.amount", "op": "gte", "value": 50000.0})["value"]) is int
    assert clean_cond({"fact": "event.amount", "op": "in", "value": [1.0, "2"]})["value"] == [1, "2"]
