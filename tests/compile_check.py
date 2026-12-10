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


async def main():
    compiler._cache.clear()
    ok = 0
    for text, exp in CASES:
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
