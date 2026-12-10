"""Stateless request validation (Problem Statement 7, 8.4)."""
import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT


class VErr(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


# field kinds
S, I, POS, B, TS, OBJ, ANY = "str", "int", "posint", "bool", "ts", "obj", "any"


def enum(vals):
    return ("enum", vals)


CUSTOMER = {
    "id": S,
    "segment": enum(SEGMENTS),
    "age_band": enum(AGE_BANDS),
    "account_age_days": I,
    "last_active_days": I,
    "avg_monthly_out": I,
    "home_geo": S,
}
COUNTERPARTY = {"account_id": S, "bank": S, "name": S}  # first_seen handled specially
BENEFICIARY = {"account_id": S, "bank": S, "name": S}
MERCHANT = {"id": S, "category": S, "country": S}

C = {"customer": ("block", CUSTOMER)}
M = {**C, "account_id": S, "amount": POS}

REQ = {
    "ANALYST_VERDICT": {"ref_seq": I, "verdict": enum(VERDICTS)},
    "BENEFICIARY_ADD": {**C, "beneficiary": ("block", BENEFICIARY)},
    "BILL_PAY": {**M, "biller_category": S},
    "CARD_TXN": {**M, "card_id": S, "merchant": ("block", MERCHANT), "entry_mode": enum(ENTRY_MODES)},
    "DEVICE_CHANGE": {**C, "old_device_id": S, "new_device_id": S},
    "LOGIN": {**C, "device_id": S, "geo": S, "success": B},
    "MFS_CASHOUT": {**M, "agent_id": S, "geo": S},
    "PASSWORD_RESET": {**C, "device_id": S, "method": S},
    "REMITTANCE_IN": {**M, "source_country": S},
    "RULES_UPDATE": {"rules": OBJ},
    "SALARY_CREDIT": {**M, "source": S},
    "SESSION_END": {},
    "SESSION_START": {"config": OBJ},
    "SIM_SWAP": {**C},
    "TRANSFER": {**M, "rail": enum(RAILS), "device_id": S, "geo": S, "counterparty": ("block", COUNTERPARTY)},
}
OPTIONAL_MEMO = {"TRANSFER", "MFS_CASHOUT"}
ENVELOPE = ("session_id", "seq", "type", "ts", "received_at")


def is_int(x):
    return type(x) is int


def valid_ts(x):
    if type(x) is not str or not TS_RE.match(x):
        return False
    try:
        datetime.fromisoformat(x)
        return True
    except ValueError:
        return False


def valid_date(x):
    if type(x) is not str or not DATE_RE.match(x):
        return False
    try:
        date.fromisoformat(x)
        return True
    except ValueError:
        return False


def check(kind, v):
    """Return None if ok, else error code. v is known to be non-null."""
    if kind == S:
        return None if type(v) is str else "INVALID_FIELD"
    if kind == I:
        return None if is_int(v) else "INVALID_FIELD"
    if kind == POS:
        return None if is_int(v) and v > 0 else "INVALID_FIELD"
    if kind == B:
        return None if type(v) is bool else "INVALID_FIELD"
    if kind == TS:
        return None if valid_ts(v) else "INVALID_FIELD"
    if kind == OBJ:
        return None if type(v) is dict else "INVALID_FIELD"
    if kind == ANY:
        return None
    if isinstance(kind, tuple) and kind[0] == "enum":
        return None if type(v) is str and v in kind[1] else "INVALID_FIELD"
    raise ValueError(kind)


def check_fields(obj, spec, out):
    """Validate obj against spec; copy listed fields into out. Missing beats invalid."""
    # pass 1: presence
    for name, kind in spec.items():
        if obj.get(name) is None:
            raise VErr("MISSING_FIELD")
        if isinstance(kind, tuple) and kind[0] == "block":
            if type(obj[name]) is not dict:
                raise VErr("INVALID_FIELD")
            for sub in kind[1]:
                if obj[name].get(sub) is None:
                    raise VErr("MISSING_FIELD")
    # pass 2: types
    for name, kind in spec.items():
        v = obj[name]
        if isinstance(kind, tuple) and kind[0] == "block":
            blk = {}
            for sub, sk in kind[1].items():
                err = check(sk, v[sub])
                if err:
                    raise VErr(err)
                blk[sub] = v[sub]
            out[name] = blk
        else:
            err = check(kind, v)
            if err:
                raise VErr(err)
            out[name] = v


def validate_config(cfg):
    spec = {
        "night_start": TS,
        "night_end": TS,
        "hold_capacity_per_hour": I,
        "gap_timeout_ms": I,
        "accounts": ANY,
        "rules": OBJ,
    }
    out = {}
    check_fields(cfg, spec, out)
    if type(cfg["accounts"]) is not list:
        raise VErr("INVALID_FIELD")
    accs = []
    for a in cfg["accounts"]:
        if type(a) is not dict:
            raise VErr("INVALID_FIELD")
        o = {}
        check_fields(a, {"account_id": S, "customer_id": S, "balance": I}, o)
        accs.append(o)
    out["accounts"] = accs
    return out


def validate(ev):
    """Validate a parsed JSON value. Returns the stripped event. Raises VErr."""
    if type(ev) is not dict:
        raise VErr("MALFORMED_JSON")
    for f in ENVELOPE:
        if ev.get(f) is None:
            raise VErr("MISSING_FIELD")
    if type(ev["session_id"]) is not str:
        raise VErr("INVALID_FIELD")
    if not is_int(ev["seq"]) or ev["seq"] <= 0:
        raise VErr("INVALID_FIELD")
    if type(ev["type"]) is not str:
        raise VErr("INVALID_FIELD")
    t = ev["type"]
    if t not in REQ:
        raise VErr("UNKNOWN_TYPE")
    if not valid_ts(ev["ts"]) or not valid_ts(ev["received_at"]):
        raise VErr("INVALID_FIELD")

    out = {f: ev[f] for f in ENVELOPE}
    check_fields(ev, REQ[t], out)

    if t == "TRANSFER":
        cp = ev["counterparty"]
        if "first_seen" not in cp:
            raise VErr("MISSING_FIELD")
        fs = cp["first_seen"]
        if fs is not None and not valid_date(fs):
            raise VErr("INVALID_FIELD")
        out["counterparty"]["first_seen"] = fs
    if t in OPTIONAL_MEMO:
        memo = ev.get("memo")
        if memo is not None:
            if type(memo) is not str:
                raise VErr("INVALID_FIELD")
            out["memo"] = memo
    if t == "SESSION_START":
        out["config"] = validate_config(ev["config"])
    return out
