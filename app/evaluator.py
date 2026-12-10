"""Condition evaluation and rule-set execution (Rule Language 1.2-1.4)."""
import unicodedata

from .features import compute_fact, is_known

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jt(x):
    if type(x) is bool:
        return "bool"
    if type(x) is int:
        return "num"
    if type(x) is str:
        return "str"
    return "other"


def _n(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(x, op, v):
    if op == "is_missing":
        return x is None
    if x is None:
        return False
    if op in ("eq", "neq"):
        if jt(x) == "other" or jt(x) != jt(v):
            return False
        return x == v if op == "eq" else x != v
    if op in ("gt", "gte", "lt", "lte"):
        if jt(x) != "num" or jt(v) != "num":
            return False
        return {"gt": x > v, "gte": x >= v, "lt": x < v, "lte": x <= v}[op]
    if op in ("in", "not_in"):
        if type(v) is not list or jt(x) == "other":
            return False
        hit = any(jt(e) == jt(x) and e == x for e in v)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if jt(x) != "str" or type(v) is not list:
            return False
        nx = _n(x)
        return any(jt(e) == "str" and _n(e) in nx for e in v)
    return False


def evaluate(cond, facts):
    if "all" in cond:
        return all(evaluate(c, facts) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, facts) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], facts)
    return leaf(facts.get(cond["fact"]), cond["op"], cond.get("value"))


def facts_read(cond, out):
    if "all" in cond:
        for c in cond["all"]:
            facts_read(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            facts_read(c, out)
    elif "not" in cond:
        facts_read(cond["not"], out)
    else:
        out.append(cond["fact"])
    return out


def run_rules(ruleset, sess, ev, balance_before):
    """ruleset: {"default": {...}, "rules": [compiled rule dicts, sorted, enabled only]}.
    Returns (decision, reason_codes, matched_ids, freeze, facts_for_response)."""
    rules = ruleset["rules"]
    names = []
    for r in rules:
        for f in facts_read(r["when"], []):
            if f not in names:
                names.append(f)
    values = {}
    for f in names:
        values[f] = compute_fact(f, sess, ev, balance_before) if is_known(f) else None

    matched = []
    for r in rules:
        if evaluate(r["when"], values):
            matched.append(r)
            if r["stop"]:
                break

    if not matched:
        d = ruleset["default"]
        decision, reasons = d["decision"], [d["reason"]]
    else:
        decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
        reasons = []
        for r in matched:
            rc = r["then"]["reason"]
            if rc != "NONE" and rc not in reasons:
                reasons.append(rc)
        if not reasons:
            reasons = ["NONE"]
    freeze = decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
    facts_out = {f: values[f] for f in names if not f.startswith("event.") and is_known(f)}
    return decision, reasons, [r["id"] for r in matched], freeze, facts_out
