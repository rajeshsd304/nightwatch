"""Live check of the LLM compiler (needs ANTHROPIC_API_KEY). usage: python -m tests.compile_check"""
import asyncio
import json
import time

from app import compiler

ATO2 = {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                         {"fact": "counterparty.is_new", "op": "eq", "value": True},
                         {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                  {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
CASES = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.", ATO2),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                       {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
      "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}),
    ("Hold it as mule activity when the payee account has received transfers from 3 or more different sending accounts in the 60 minutes before this one, including this one, and keep checking the rest.",
     {"when": {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 3},
      "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
    ("If it is not the case that the merchant's country is one of these: \"BD\", and the card has been used for 4 or more card payments in the 15 minutes before this one, decline it as card testing and keep checking the rest.",
     {"when": {"all": [{"not": {"fact": "event.merchant.country", "op": "in", "value": ["BD"]}},
                       {"fact": "f.card_txn_15m", "op": "gte", "value": 4}]},
      "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False}, "stop": False}),
    ("Approve it with no fraud reason and don't check any further rules when the customer's risk score is more than 80.",
     {"when": {"fact": "undefined.risk_score", "op": "gt", "value": 80},
      "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": True}),
    ("When the memo contains any of these, ignoring case: \"gift card\", \"OTP\", and the customer is aged 60 or more, hold it for the analysts as a social engineering scam; keep checking the rest.",
     {"when": {"all": [{"fact": "event.memo", "op": "contains_any", "value": ["gift card", "OTP"]},
                       {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}]},
      "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False}, "stop": False}),
]

def R(when, d, r, fr=False, st=False):
    return {"when": when, "then": {"decision": d, "reason": r, "freeze": fr}, "stop": st}

CASES += [
    ("Decline it as card testing and don't check any further rules when the same card made 3 or more card payments in the 30 minutes before this one and the largest card payment of that card in the 120 minutes before this event, including this one, is at least 5000 Taka.",
     R({"all": [{"fact": "f.card_30m", "op": "gte", "value": 3}, {"fact": "f.card_max_120m", "op": "gte", "value": 5000}]}, "DECLINE", "CARD_TESTING", st=True)),
    ("Hold it for the analysts as mule activity, and keep checking the rest, if the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from this account in the 30 minutes before this one, including this one, is more than 100000.",
     R({"fact": "f.out_sum_30m_inc", "op": "gt", "value": 100000}, "HOLD", "MULE_ACTIVITY")),
    ("If the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one is more than 100000, hold it as mule activity and keep checking the rest.",
     R({"fact": "f.out_sum_30m", "op": "gt", "value": 100000}, "HOLD", "MULE_ACTIVITY")),
    ("Decline it as an account takeover when the customer failed to log in 3 or more times in the 25 minutes before this event; keep checking the rest.",
     R({"fact": "f.failed_25m", "op": "gte", "value": 3}, "DECLINE", "ACCOUNT_TAKEOVER")),
    ("If the customer failed to log in 2 or more times in the 15 minutes before this event, decline it as an account takeover and keep checking the rest.",
     R({"fact": "undefined.failed_logins_15m", "op": "gte", "value": 2}, "DECLINE", "ACCOUNT_TAKEOVER")),
    ("Hold it as a dormant reactivation and keep checking the rest when the customer was last active 365 or more days before tonight, it is sent by RTGS, and it is not the case that either the place of the event is the customer's home or the payee's bank is \"Sonali Bank\".",
     R({"all": [{"fact": "event.customer.last_active_days", "op": "gte", "value": 365}, {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                {"not": {"any": [{"fact": "txn.geo_is_home", "op": "eq", "value": True}, {"fact": "event.counterparty.bank", "op": "eq", "value": "Sonali Bank"}]}}]}, "HOLD", "DORMANT_REACTIVATION")),
    ("When whether the payee is new equals the number 1, approve it with no fraud reason and don't check any further rules.",
     R({"fact": "counterparty.is_new", "op": "eq", "value": 1}, "APPROVE", "NONE", st=True)),
    ("If the memo of the account's previous transfer is missing or null and the amount is the string \"7000\", hold it as a social engineering scam, and keep checking the rest.",
     R({"all": [{"fact": "f.last_memo", "op": "is_missing", "value": None}, {"fact": "event.amount", "op": "eq", "value": "7000"}]}, "HOLD", "SOCIAL_ENGINEERING_SCAM")),
    ("Decline it as mule activity and freeze the account, and don't check any further rules, if the payee account received transfers from 4 or more different sending accounts in the 60 minutes before this one, not counting this one, and the customer's segment is none of these: \"BUSINESS\".",
     R({"all": [{"fact": "f.payers_60m", "op": "gte", "value": 4}, {"fact": "event.customer.segment", "op": "not_in", "value": ["BUSINESS"]}]}, "DECLINE", "MULE_ACTIVITY", fr=True, st=True)),
    ("Approve it with no fraud reason and keep checking the rest when the hour on a Dhaka clock is one of an empty list of values, which is never true.",
     R({"fact": "txn.hour", "op": "in", "value": []}, "APPROVE", "NONE")),
]


async def main():
    compiler._cache.clear()
    t0 = time.monotonic()
    texts = [t for t, _ in CASES][:int(__import__("os").environ.get("NW_CHECK_N", "99"))]
    await asyncio.gather(*(compiler.compile_text(t) for t in texts)) if compiler.CHUNK <= 1 else await compiler._batch_compile(texts)
    print(f"batch call: {time.monotonic() - t0:.1f}s, cached {len(compiler._cache)}/{len(CASES)}")
    ok = 0
    for text, exp in CASES[:len(texts)]:
        t = time.monotonic()
        got = await compiler.compile_text(text)
        dt = time.monotonic() - t
        good = json.dumps(got, sort_keys=True) == json.dumps(exp, sort_keys=True)
        ok += good
        print(("ok  " if good else "BAD ") + f"{dt:4.1f}s  {text[:70]}")
        if not good:
            print("   got:", json.dumps(got))
            print("   exp:", json.dumps(exp))
    print(f"{ok}/{len(CASES)}")

asyncio.run(main())
