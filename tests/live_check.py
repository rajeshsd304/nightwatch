"""End-to-end scenarios against a deployed service (Phase 8 + 9).

usage: python -m tests.live_check https://your-url
Uses only HTTP responses. One ruleset (3 English rules) is compiled once by the server.
"""
import asyncio
import sys
import time
import uuid

import httpx

URL = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8080"
LAT = []
FAILS = []


def ts(m):
    return f"2026-12-10T23:{m:02d}:00+06:00"


def cust(cid="C-1"):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def start(sid, rules, cap=5, a1=1000, a2=0):
    t0 = "2026-12-10T22:30:00+06:00"
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": t0, "received_at": t0,
            "config": {"night_start": t0, "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": a1},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": a2}],
                       "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules}}}


def tr(sid, seq, amount, cp="X-1", rail="NPSB", acc="A-1", cid="C-1", minute=None):
    m = seq if minute is None else minute
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
            "customer": cust(cid), "account_id": acc, "amount": amount, "rail": rail, "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": None}}


def login(sid, seq, geo="Dhaka"):
    return {"session_id": sid, "seq": seq, "type": "LOGIN", "ts": ts(seq), "received_at": ts(seq),
            "customer": cust(), "device_id": "D-1", "geo": geo, "success": False}


async def post(c, ev):
    t = time.monotonic()
    r = await c.post(URL + "/decide", json=ev)
    LAT.append(time.monotonic() - t)
    return r.status_code, r.json()


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"))
    if not cond:
        FAILS.append(name)


def sid():
    return "LIVE-" + uuid.uuid4().hex[:8]


async def ordering_and_idempotency(c):
    s = sid()
    await post(c, start(s, []))
    await post(c, login(s, 2))
    r4 = asyncio.create_task(post(c, login(s, 4)))
    await asyncio.sleep(0.05)
    r3 = await post(c, login(s, 3))
    r4 = await r4
    check("out of order 4,3 both ACK", r3[0] == 200 and r4[0] == 200, (r3, r4))
    dups = [await post(c, login(s, 3)) for _ in range(3)]
    check("duplicate x3 identical", all(d == r3 for d in dups), dups)
    check("changed payload -> 409 PAYLOAD_MISMATCH",
          await post(c, login(s, 3, geo="Khulna")) == (409, {"error": "PAYLOAD_MISMATCH"}))
    await post(c, login(s, 5))
    t = time.monotonic()
    st, _ = await post(c, login(s, 7))  # seq 6 lost
    dt = time.monotonic() - t
    check(f"lost seq: later event answered after gap ({dt:.2f}s)", st == 200 and 1.3 <= dt <= 3.5, dt)
    await asyncio.sleep(4.0)
    check("late copy 4s after give-up -> 409 STALE_SEQ",
          await post(c, login(s, 6)) == (409, {"error": "STALE_SEQ"}))


async def rush_hour(c):
    s = sid()
    await post(c, start(s, [], a1=1000))
    res = await asyncio.gather(*(post(c, tr(s, i, 100, minute=10)) for i in range(2, 32)))
    dec = [b.get("decision") for _, b in res]
    bal = [b.get("balance_after") for _, b in res]
    check("rush: 30 concurrent transfers -> 10 approve, 20 insufficient",
          dec.count("APPROVE") == 10 and dec.count("DECLINE") == 20, dec)
    check("rush: balance never negative, ends at 0", min(bal) >= 0 and sorted(bal)[0] == 0, bal)


RULES = [
    {"id": "R-1", "priority": 10, "enabled": True,
     "text": "If the amount is 5000 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules."},
    {"id": "R-2", "priority": 20, "enabled": True,
     "text": "If the amount is 300 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."},
    {"id": "R-3", "priority": 30, "enabled": True,
     "text": "If the bank's analysts have confirmed this payee as a fraudster, decline it as mule activity and keep checking the rest."},
]


async def ledger(c):
    s = sid()
    await post(c, start(s, RULES, cap=1, a1=20000, a2=0))
    st, b = await post(c, tr(s, 2, 100, cp="A-2", rail="INTERNAL"))
    check("internal approve", b.get("decision") == "APPROVE" and b.get("balance_after") == 19900, b)
    st, b = await post(c, tr(s, 3, 400, cp="X-9"))
    check("HOLD by rule", (b.get("decision"), b.get("reason_codes"), b.get("matched_rules"), b.get("balance_after"))
          == ("HOLD", ["MULE_ACTIVITY"], ["R-2"], 19500), b)
    check("facts reported", b.get("facts") == {"counterparty.confirmed_fraud": False}, b.get("facts"))
    st, b = await post(c, tr(s, 4, 500, cp="X-8"))
    check("capacity exceeded -> APPROVE", (b.get("decision"), b.get("reason_codes"), b.get("matched_rules"),
                                          b.get("balance_after")) == ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-2"], 19000), b)
    await post(c, {"session_id": s, "seq": 5, "type": "ANALYST_VERDICT", "ts": ts(5), "received_at": ts(5),
                   "ref_seq": 3, "verdict": "FRAUD"})
    st, b = await post(c, tr(s, 6, 50, cp="X-9"))
    check("FRAUD verdict released hold + confirmed_fraud", (b.get("decision"), b.get("matched_rules"),
          b.get("balance_after"), (b.get("facts") or {}).get("counterparty.confirmed_fraud"))
          == ("DECLINE", ["R-3"], 19400, True), b)
    st, b = await post(c, tr(s, 7, 100, acc="A-2", cid="C-2"))
    check("internal credit landed on receiver", b.get("decision") == "APPROVE" and b.get("balance_after") == 0, b)
    st, b = await post(c, tr(s, 8, 6000))
    check("DECLINE + FREEZE", b.get("decision") == "DECLINE" and
          b.get("actions") == [{"type": "FREEZE", "account_id": "A-1"}] and b.get("balance_after") == 19400, b)
    st, b = await post(c, tr(s, 9, 10))
    check("frozen", b.get("reason_codes") == ["ACCOUNT_FROZEN"] and b.get("matched_rules") == [], b)
    st, b = await post(c, {"session_id": s, "seq": 10, "type": "SALARY_CREDIT", "ts": ts(10), "received_at": ts(10),
                           "customer": cust(), "account_id": "A-1", "amount": 1000, "source": "ACME"})
    check("salary into frozen account", b.get("decision") == "APPROVE" and b.get("balance_after") == 20400, b)


async def isolation(c):
    s1, s2 = sid(), sid()
    await post(c, start(s1, [], a1=500))
    await post(c, start(s2, [], a1=9000))
    r = await asyncio.gather(post(c, tr(s1, 2, 400)), post(c, tr(s2, 2, 400)), post(c, tr(s1, 3, 400)))
    check("isolation: same account ids, separate balances",
          [x[1].get("balance_after") for x in r] == [100, 8600, 100] and r[2][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"], r)


async def validation(c):
    s = sid()
    await post(c, start(s, []))
    cases = [
        ("unknown session", login("NOPE-" + s, 2), "UNKNOWN_SESSION"),
        ("unknown account", {**tr(s, 2, 10), "account_id": "A-404"}, "UNKNOWN_ACCOUNT"),
        ("bad rail", {**tr(s, 2, 10), "rail": "SWIFT"}, "INVALID_FIELD"),
        ("amount 0", tr(s, 2, 0), "INVALID_FIELD"),
        ("bad timestamp", {**login(s, 2), "ts": "2026-12-10 23:00"}, "INVALID_FIELD"),
        ("unknown type", {**login(s, 2), "type": "TELEPORT"}, "UNKNOWN_TYPE"),
        ("missing field", {k: v for k, v in login(s, 2).items() if k != "geo"}, "MISSING_FIELD"),
    ]
    for name, ev, code in cases:
        st, b = await post(c, ev)
        check(f"validation: {name}", (st, b) == (400, {"error": code}), (st, b))
    r = await c.post(URL + "/decide", content=b"{oops")
    check("validation: malformed json", (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"}))
    st, b = await post(c, login(s, 2))
    check("400s did not consume seq 2", st == 200, b)


async def main():
    async with httpx.AsyncClient(timeout=10) as c:
        await asyncio.gather(ordering_and_idempotency(c), rush_hour(c), ledger(c), isolation(c), validation(c))
    lat = sorted(LAT)
    p = lambda q: lat[min(len(lat) - 1, int(q * len(lat)))]
    print(f"\n{len(lat)} requests; p50 {p(0.5):.3f}s p99 {p(0.99):.3f}s max {lat[-1]:.3f}s (gap waits included)")
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0

sys.exit(asyncio.run(main()))
