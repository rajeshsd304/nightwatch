"""Features (f.*), built-in facts and event fields (Rule Language 1.5, 1.6, 2)."""
from datetime import date, timedelta

OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MISSING = None


def get(ev, path):
    cur = ev
    for p in path.split("."):
        if type(cur) is not dict or p not in cur:
            return None
        cur = cur[p]
    return cur


def num(x):
    return type(x) is int


FAIL = lambda e: e.get("success") is False
OK = lambda e: e.get("success") is True

F = {}


def feat(name, types, key, agg, win=None, inc=False, field=None, filt=None):
    F[name] = dict(types=types, key=key, agg=agg, win=win, inc=inc, field=field, filt=filt)


feat("f.agents_90m", {"MFS_CASHOUT"}, "account_id", "distinct", 90, inc=True, field="agent_id")
feat("f.bills_20m", {"BILL_PAY"}, "account_id", "count", 20)
for _n, _w in [("card_30m", 30), ("card_cnt_5m", 5), ("card_count_10m", 10), ("card_txn_15m", 15)]:
    feat("f." + _n, {"CARD_TXN"}, "card_id", "count", _w)
feat("f.card_max_120m", {"CARD_TXN"}, "card_id", "max", 120, inc=True, field="amount")
feat("f.card_max_30m", {"CARD_TXN"}, "card_id", "max", 30, field="amount")
feat("f.cash_count_60m", {"MFS_CASHOUT"}, "customer.id", "count", 60)
feat("f.cash_max_45m", {"MFS_CASHOUT"}, "account_id", "max", 45, field="amount")
feat("f.cashouts_10m", {"MFS_CASHOUT"}, "account_id", "count", 10)
feat("f.cp_senders_30m", {"TRANSFER"}, "counterparty.account_id", "distinct", 30, inc=True, field="account_id")
feat("f.cust_amt_60m", {"TRANSFER", "LOGIN"}, "customer.id", "sum", 60, field="amount")
feat("f.dev_big_60m", {"TRANSFER", "MFS_CASHOUT"}, "device_id", "count", 60,
     filt=lambda e: num(e.get("amount")) and e["amount"] >= 10000)
feat("f.dev_fail_30m", {"LOGIN"}, "device_id", "count", 30, filt=FAIL)
feat("f.dev_people_60m", {"LOGIN", "TRANSFER"}, "device_id", "distinct", 60, field="customer.id")
feat("f.devices_60m", {"LOGIN"}, "customer.id", "distinct", 60, field="device_id")
feat("f.failed_25m", {"LOGIN"}, "customer.id", "count", 25, filt=FAIL)
for _w in (20, 30, 45, 60):
    feat(f"f.failed_logins_{_w}m", {"LOGIN"}, "customer.id", "count", _w, filt=FAIL)
feat("f.last_memo", {"TRANSFER"}, "account_id", "last", field="memo")
feat("f.last_out_memo", {"TRANSFER", "MFS_CASHOUT"}, "account_id", "last", field="memo")
feat("f.last_reset_method", {"PASSWORD_RESET"}, "customer.id", "last", field="method")
feat("f.new_device", {"DEVICE_CHANGE"}, "customer.id", "last", field="new_device_id")
feat("f.mins_since_device_change", {"DEVICE_CHANGE"}, "customer.id", "mins")
feat("f.mins_since_fail", {"LOGIN"}, "customer.id", "mins", filt=FAIL)
feat("f.mins_since_login", {"LOGIN"}, "customer.id", "mins", filt=OK)
feat("f.mins_since_out", OUT, "account_id", "mins")
feat("f.mins_since_reset", {"PASSWORD_RESET"}, "customer.id", "mins")
feat("f.mins_since_sim_swap", {"SIM_SWAP"}, "customer.id", "mins")
feat("f.out_cnt_60m", OUT, "account_id", "count", 60)
for _w in (10, 15, 20, 25, 30):
    feat(f"f.out_count_{_w}m", OUT, "account_id", "count", _w)
feat("f.out_new_sum_90m", {"TRANSFER"}, "account_id", "sum", 90, field="amount",
     filt=lambda e: get(e, "counterparty.first_seen") is None)
feat("f.out_sum_30m_inc", OUT, "account_id", "sum", 30, inc=True, field="amount")
for _w in (15, 30, 60, 90):
    feat(f"f.out_sum_{_w}m", OUT, "account_id", "sum", _w, field="amount")
feat("f.payers_60m", {"TRANSFER"}, "counterparty.account_id", "distinct", 60, field="account_id")
feat("f.senders_15m", {"TRANSFER"}, "counterparty.account_id", "distinct", 15, inc=True, field="account_id")
feat("f.senders_to_cp_60m", {"TRANSFER"}, "counterparty.account_id", "distinct", 60, inc=True, field="account_id")
feat("f.small_card_10m", {"CARD_TXN"}, "card_id", "count", 10,
     filt=lambda e: num(e.get("amount")) and e["amount"] <= 100)
feat("f.tr_max_60m", {"TRANSFER"}, "account_id", "max", 60, field="amount")

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

EVENT_PATHS = {
    "type", "amount", "account_id", "customer.id", "customer.segment", "customer.age_band",
    "customer.account_age_days", "customer.last_active_days", "customer.avg_monthly_out",
    "customer.home_geo", "geo", "device_id", "rail", "memo", "counterparty.account_id",
    "counterparty.bank", "counterparty.name", "counterparty.first_seen", "agent_id", "card_id",
    "merchant.id", "merchant.category", "merchant.country", "entry_mode", "biller_category",
    "source", "source_country", "success", "old_device_id", "new_device_id", "method",
    "beneficiary.account_id", "beneficiary.bank", "beneficiary.name", "ref_seq", "verdict",
}


def is_known(fact):
    if fact in F or fact in BUILTINS:
        return True
    return fact.startswith("event.") and fact[6:] in EVENT_PATHS


def tkey(v):
    return (type(v).__name__, v)


def mins_between(t_from, t_to):
    return int((t_to - t_from).total_seconds() // 60)


def compute_feature(name, cur, history):
    spec = F[name]
    k = get(cur, spec["key"])
    if k is None:
        return MISSING
    types, filt, field, win, agg = spec["types"], spec["filt"], spec["field"], spec["win"], spec["agg"]
    t = cur["_t"]
    lo = t - timedelta(minutes=win) if win is not None else None

    def qualifies(e):
        if e["type"] not in types:
            return False
        kv = get(e, spec["key"])
        if kv is None or tkey(kv) != tkey(k):
            return False
        if filt and not filt(e):
            return False
        if lo is not None and not (lo <= e["_t"] <= t):
            return False
        return True

    cands = [e for e in history if qualifies(e)]
    if spec["inc"] and qualifies(cur):
        cands.append(cur)

    if agg == "count":
        return len(cands)
    if agg == "sum":
        return sum(get(e, field) for e in cands if num(get(e, field)))
    if agg == "max":
        vals = [get(e, field) for e in cands if num(get(e, field))]
        return max(vals) if vals else MISSING
    if agg == "distinct":
        return len({tkey(v) for v in (get(e, field) for e in cands) if v is not None})
    if agg == "last":
        return get(cands[-1], field) if cands else MISSING
    if agg == "mins":
        return mins_between(cands[-1]["_t"], t) if cands else MISSING
    raise ValueError(agg)


def compute_fact(name, sess, cur, balance_before):
    """Value of one fact for the current (money-out) event. None = missing."""
    if name.startswith("event."):
        return get(cur, name[6:]) if name[6:] in EVENT_PATHS else MISSING
    if name in F:
        return compute_feature(name, cur, sess.history)
    t = cur["_t"]
    typ = cur["type"]
    if name == "account.balance":
        return balance_before
    if name == "txn.hour":
        return t.hour
    if name == "txn.geo_is_home":
        g = cur.get("geo")
        if g is None:
            return MISSING
        return g == get(cur, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        avg = get(cur, "customer.avg_monthly_out")
        return cur["amount"] * 100 // max(1, avg if num(avg) else 0)
    if typ != "TRANSFER":
        return MISSING
    cp = cur["counterparty"]
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        return (t.date() - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp["account_id"] in sess.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        cid = get(cur, "customer.id")
        last = None
        for e in sess.history:
            if (e["type"] == "BENEFICIARY_ADD" and get(e, "customer.id") == cid
                    and get(e, "beneficiary.account_id") == cp["account_id"]):
                last = e
        return mins_between(last["_t"], t) if last else MISSING
    return MISSING
