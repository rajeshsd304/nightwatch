"""Bank mechanics and decision pipeline (Problem Statement 10)."""
import asyncio
import json
import logging
from datetime import datetime

from . import compiler
from .evaluator import run_rules
from .validate import MONEY_IN, MONEY_OUT

log = logging.getLogger("nightwatch")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
RULES_WAIT = 6.5  # seconds an event may wait for a ruleset still compiling


def prepare(sess, ev):
    """On arrival (before its turn): start compiling the ruleset early."""
    rules = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"]
    try:
        compiler.start(rules)
    except Exception:
        log.exception("prepare failed")


def _record(sess, ev):
    sess.history.append(ev)
    sess.events_by_seq[ev["seq"]] = ev


async def _ruleset(sess):
    rs = sess.ruleset
    if rs is None:
        return {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
    task, default, rules = rs
    try:
        res = await asyncio.wait_for(asyncio.shield(task), RULES_WAIT)
    except Exception:
        log.error("ruleset not ready sid=%s; using default only", sess.sid)
        return {"default": default, "rules": []}
    if res.get("failed"):
        # some rules failed to compile (e.g. rate limit): retry in the background for later events
        new = compiler.start(rules, retry=True)
        if new is not task:
            sess.ruleset = (new, default, rules)
    return res


def _set_ruleset(sess, rules):
    sess.ruleset = (compiler.start(rules), rules.get("default", {"decision": "APPROVE", "reason": "NONE"}), rules)


def _explain(decision, reasons, matched, facts, extra=""):
    if matched:
        fs = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items())
        return f"{decision} by {', '.join(matched)} ({', '.join(reasons)}); facts: {fs}.{extra}"
    return f"{decision}: no rule matched, default applied ({', '.join(reasons)}).{extra}"


async def process(sess, ev):
    ev["_t"] = datetime.fromisoformat(ev["ts"])
    t = ev["type"]

    if t == "SESSION_START":
        _set_ruleset(sess, ev["config"]["rules"])
        _record(sess, ev)
        return 200, dict(ACK)
    if t == "RULES_UPDATE":
        _set_ruleset(sess, ev["rules"])
        _record(sess, ev)
        return 200, dict(ACK)
    if t == "ANALYST_VERDICT":
        _verdict(sess, ev)
        _record(sess, ev)
        return 200, dict(ACK)
    if t not in MONEY_IN and t not in MONEY_OUT:
        _record(sess, ev)
        return 200, dict(ACK)

    acc, amt = ev["account_id"], ev["amount"]

    # 1. money in
    if t in MONEY_IN:
        sess.balances[acc] += amt
        _record(sess, ev)
        return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                     "balance_after": sess.balances[acc], "facts": {},
                     "explanation": f"Credit of {amt} to {acc}; money coming in is always approved."}

    # 2. frozen
    if acc in sess.frozen:
        _record(sess, ev)
        return 200, {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                     "actions": [], "balance_after": sess.balances[acc], "facts": {},
                     "explanation": f"{acc} is frozen; money-out declined."}
    # 3. funds
    bal = sess.balances[acc]
    if bal < amt:
        _record(sess, ev)
        return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                     "actions": [], "balance_after": bal, "facts": {},
                     "explanation": f"Available balance {bal} is lower than amount {amt}."}

    # 4. rules
    rs = await _ruleset(sess)
    decision, reasons, matched, freeze, facts = run_rules(rs, sess, ev, bal)
    extra = ""

    # 5. hold capacity
    if decision == "HOLD":
        hk = (ev["_t"].date().isoformat(), ev["_t"].hour)
        used = sess.hold_used.get(hk, 0)
        if used >= sess.config["hold_capacity_per_hour"]:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            extra = " Rules said HOLD but this hour's analyst capacity is used up, so approved."
        else:
            sess.hold_used[hk] = used + 1

    # 6. freeze
    actions = []
    if decision == "DECLINE" and freeze:
        actions = [{"type": "FREEZE", "account_id": acc}]
        sess.frozen.add(acc)
        extra += f" Account {acc} frozen."

    # 7. apply
    internal_to = None
    if t == "TRANSFER" and ev["rail"] == "INTERNAL":
        internal_to = ev["counterparty"]["account_id"]
    if decision == "APPROVE":
        sess.balances[acc] -= amt
        if internal_to is not None:
            sess.balances[internal_to] += amt
    elif decision == "HOLD":
        sess.balances[acc] -= amt
        sess.holds[ev["seq"]] = {"acc": acc, "amount": amt, "to": internal_to, "open": True}

    _record(sess, ev)
    return 200, {"decision": decision, "reason_codes": reasons, "matched_rules": matched, "actions": actions,
                 "balance_after": sess.balances[acc], "facts": facts,
                 "explanation": _explain(decision, reasons, matched, facts, extra)}


def _verdict(sess, ev):
    ref = ev["ref_seq"]
    target = sess.events_by_seq.get(ref)
    if target is None:
        return
    hold = sess.holds.get(ref)
    if hold and hold["open"]:
        hold["open"] = False
        if ev["verdict"] == "FRAUD":
            sess.balances[hold["acc"]] += hold["amount"]
        elif hold["to"] is not None:
            sess.balances[hold["to"]] += hold["amount"]
    if ev["verdict"] == "FRAUD" and target["type"] == "TRANSFER":
        sess.fraud_payees.add(target["counterparty"]["account_id"])
