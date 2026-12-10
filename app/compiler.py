"""English rule text -> compiled rule JSON, via Claude, with validation and caching."""
import asyncio
import time
import hashlib
import json
import logging
import os
import re

import anthropic

from .features import is_known

log = logging.getLogger("nightwatch")

PROVIDER = os.environ.get("NW_PROVIDER") or ("groq" if os.environ.get("GROQ_API_KEY") else
                                            "gemini" if os.environ.get("GEMINI_API_KEY") else "anthropic")
MODEL = os.environ.get("NW_MODEL") or {"groq": "openai/gpt-oss-120b", "gemini": "gemini-3.5-flash"}.get(PROVIDER, "claude-opus-5-5")
GROQ_MODELS = os.environ.get("NW_GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",")
GEMINI_THINKING = os.environ.get("NW_THINKING", "1024")  # thinking budget tokens, or a level name
EFFORT = os.environ.get("NW_EFFORT", "low")
CHUNK = int(os.environ.get("NW_CHUNK", "12" if os.environ.get("GROQ_API_KEY") else "1"))  # rules per LLM call; 1 = one parallel call per rule (fastest)
CACHE_FILE = os.environ.get("NW_CACHE", "cache/compiled.json")

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

SYSTEM = r"""You translate one fraud rule, spoken in English by a bank's risk desk, into an exact JSON rule. Output ONLY one JSON object, no prose, no code fences:
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false, "stop": true|false}
condition := {"fact": <keyword>, "op": <op>, "value": <json value>} | {"all": [condition,...]} | {"any": [condition,...]} | {"not": condition}
ops: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing (value null).

WORDING CONVENTIONS (always followed by the desk)
- gte: "X or more", "at least X". lte: "X or less", "no more than X". gt: "more than X". lt: "less than X".
- neq: "is not equal to", "is something other than". not: "it is not the case that ..." (wraps the whole group it covers). is_missing: "is missing or null".
- in: "is one of ..." ; not_in: "is none of ..." (even a one-element list). contains_any: "contains any of these, ignoring case: ...". An empty list is said explicitly ("one of an empty list of values, which is never true" -> {"op":"in","value":[]}); "all of an empty list of conditions are met, which is always true" -> {"all": []}; an empty "any" -> {"any": []}.
- Grouping: "both A and B" / "all of these" / "N things come together" -> all; "either A or B" / "any one of these" -> any. Respect nesting exactly.
- Numbers appear in digits exactly; copy them as JSON integers (may be negative). Quoted text values ("Cash", "GROCERY") are JSON strings copied exactly (case, spaces, Bangla kept).
- Types: booleans true/false, null is null. If the text names a type that differs from the fact ("the number 1", "the string \"7000\""), use exactly that JSON type: "the number 1" -> 1, "the string \"7000\"" -> "7000". Never convert.
- Enum values said in plain words map to the exact value: rails NPSB, BEFTN, RTGS, INTERNAL ("sent by RTGS" -> event.rail eq "RTGS"); segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL ("elderly customers" -> "ELDERLY", "expat family" -> "EXPAT_FAMILY"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> event.customer.age_band eq "60+"); entry modes ONLINE, POS; verdicts FRAUD, LEGIT; event types TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, LOGIN, ... (use event.type only when the text tests the kind of event).
- "a transfer to a payee they have never paid before" / "a payee this customer has never paid before" -> {"fact":"counterparty.is_new","op":"eq","value":true} ONLY (do not add an event.type check).
- Outcome words: decision "approve it"/"hold it (for the analysts)"/"decline it". reason: "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE. freeze true only if it says "freeze the account". stop true for "don't check any further rules", false for "keep checking the rest".
- Every part of the condition is said, nothing extra. Do not add checks of your own.
- If the text refers to something NOT defined below (a risk score, a feature with a window that is not listed, e.g. failed logins in 15 minutes, outgoing count in 45 minutes), use the fact "undefined.<short_name>" with the operator and value as said. Never approximate with a nearby window.

KEYWORDS (fact names)
Event fields of the current event: event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days (days since last active before tonight), event.customer.avg_monthly_out, event.customer.home_geo, event.geo (where this event was made), event.device_id, event.rail, event.memo (free text on transfer / MFS cash-out), event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source, event.source_country, event.success, event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.
Built-in facts:
- account.balance: what the customer could still spend from the account just before this event.
- txn.hour: hour on a Dhaka clock when the event happened, 0-23.
- txn.geo_is_home: whether the event's place is exactly the customer's home city/district (boolean).
- txn.amount_pct_of_monthly_avg: amount as a whole percentage of the customer's average monthly outgoing amount.
- counterparty.is_new: payee never paid before (boolean).
- counterparty.first_seen_days: how many days ago the customer first paid this payee.
- counterparty.confirmed_fraud: analysts have confirmed this payee as a fraudster (boolean).
- counterparty.mins_since_beneficiary_add: minutes since this customer last added this payee as a beneficiary.
Features ("outgoing payments" always = transfers, MFS cash-outs, card payments or bill payments; "before this one" = current event NOT counted; "including this one" = current event counted; windows include both ends):
- f.agents_90m: number of different MFS agents among MFS cash-outs of the same account in the 90 minutes before this event, INCLUDING this one.
- f.bills_20m: number of earlier bill payments of the same account in the 20 minutes before this event.
- f.card_30m / f.card_cnt_5m / f.card_count_10m / f.card_txn_15m: number of earlier card payments of the same card in the 30 / 5 / 10 / 15 minutes before this event (pick by window).
- f.card_max_120m: largest amount among card payments of the same card in the 120 minutes before, INCLUDING this one.
- f.card_max_30m: largest amount among earlier card payments of the same card in the 30 minutes before (not this one).
- f.cash_count_60m: number of earlier MFS cash-outs of the same CUSTOMER in the 60 minutes before.
- f.cash_max_45m: largest amount among earlier MFS cash-outs of the same account in the 45 minutes before.
- f.cashouts_10m: number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before.
- f.cp_senders_30m: number of different sending accounts among transfers to the same payee account in the 30 minutes before, INCLUDING this one.
- f.cust_amt_60m: sum of amounts over earlier transfers or logins of the same customer in the 60 minutes before.
- f.dev_big_60m: number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 minutes before.
- f.dev_fail_30m: number of earlier failed logins from the same DEVICE in the 30 minutes before.
- f.dev_people_60m: number of different customers among earlier logins or transfers from the same device in the 60 minutes before.
- f.devices_60m: number of different devices among earlier logins of the same customer in the 60 minutes before.
- f.failed_25m: number of earlier failed logins of the same customer in the 25 minutes before.
- f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m: number of earlier failed logins of the same customer in the 20 / 30 / 45 / 60 minutes before. (No other window exists.)
- f.last_memo: memo of the latest earlier transfer of the same account.
- f.last_out_memo: memo of the latest earlier transfer or MFS cash-out of the same account.
- f.last_reset_method: method of the customer's latest earlier password reset.
- f.mins_since_device_change: minutes since the customer's latest device change.
- f.mins_since_fail: minutes since the customer's latest failed login.
- f.mins_since_login: minutes since the customer's latest successful login.
- f.mins_since_out: minutes since the account's latest outgoing payment.
- f.mins_since_reset: minutes since the customer's latest password reset.
- f.mins_since_sim_swap: minutes since the customer's latest SIM swap ("SIM was swapped X minutes ago or less" -> lte X).
- f.new_device: the new device of the customer's latest device change.
- f.out_cnt_60m: number of earlier outgoing payments of the same account in the 60 minutes before.
- f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m: number of earlier outgoing payments of the same account in the N minutes before this one.
- f.out_new_sum_90m: sum of amounts of earlier transfers of the same account to never-paid-before payees in the 90 minutes before.
- f.out_sum_30m_inc: sum of amounts of outgoing payments of the same account in the 30 minutes before, INCLUDING this one.
- f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m: sum of amounts of earlier outgoing payments of the same account in the N minutes before (not this one).
- f.payers_60m: number of different sending accounts among earlier transfers to the same payee account in the 60 minutes before (NOT this one).
- f.senders_15m: number of different sending accounts among transfers to the same payee account in the 15 minutes before, INCLUDING this one.
- f.senders_to_cp_60m: number of different sending accounts among transfers to the same payee account in the 60 minutes before, INCLUDING this one.
- f.small_card_10m: number of earlier card payments of the same card with amount at most 100 in the 10 minutes before.
- f.tr_max_60m: largest amount among earlier transfers of the same account in the 60 minutes before.

EXAMPLE
Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}
"""

_client = None
_cache: dict = {}
_inflight: dict = {}
_rulesets: dict = {}


def client():
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(timeout=20.0, max_retries=1)
    return _client


def _load_cache():
    try:
        with open(os.path.join(os.path.dirname(__file__), "seed_cache.json")) as f:
            _cache.update(json.load(f))
    except Exception:
        log.exception("seed cache load failed")
    try:
        with open(CACHE_FILE) as f:
            _cache.update(json.load(f))
    except Exception:
        pass


def _save_cache():
    try:
        os.makedirs(os.path.dirname(CACHE_FILE) or ".", exist_ok=True)
        with open(CACHE_FILE, "w") as f:
            json.dump(_cache, f)
    except Exception:
        log.exception("cache save failed")


_load_cache()


def h(s):
    return hashlib.sha256(s.encode()).hexdigest()


# ---------- validation of LLM output ----------------------------------------
def clean_cond(c, depth=0):
    if type(c) is not dict or depth > 12:
        raise ValueError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if type(c[k]) is not list:
            raise ValueError("bad group")
        return {k: [clean_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": clean_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if type(fact) is not str or op not in OPS:
        raise ValueError(f"bad leaf {c}")
    if not is_known(fact) and not fact.startswith("undefined."):
        fact = "undefined." + fact
    return {"fact": fact, "op": op, "value": _ints(c.get("value"))}


def _ints(v):
    """Rule numbers are whole: turn 50000.0 from the model into 50000 (bools untouched)."""
    if type(v) is float and v.is_integer():
        return int(v)
    if type(v) is list:
        return [_ints(x) for x in v]
    return v


# outcome cross-check from the fixed outcome words
RE_DEC = {"DECLINE": re.compile(r"\bdecline", re.I), "HOLD": re.compile(r"\bhold\b", re.I),
          "APPROVE": re.compile(r"\bapprove", re.I)}
RE_REASON = [("ACCOUNT_TAKEOVER", r"account takeover"), ("MULE_ACTIVITY", r"mule activity"),
             ("SOCIAL_ENGINEERING_SCAM", r"social engineering scam"), ("CARD_TESTING", r"card testing"),
             ("DORMANT_REACTIVATION", r"dormant reactivation"), ("NONE", r"no fraud reason")]
RE_STOP = re.compile(r"(don'?t|do not|never)\s+check\s+any\s+further\s+rules", re.I)
RE_CONT = re.compile(r"keep\s+checking\s+the\s+rest", re.I)
RE_FREEZE = re.compile(r"freeze\s+the\s+account", re.I)


def outcome_from_text(text):
    out = {}
    decs = [d for d, r in RE_DEC.items() if r.search(text)]
    if len(decs) == 1:
        out["decision"] = decs[0]
    reasons = [c for c, p in RE_REASON if re.search(p, text, re.I)]
    if len(reasons) == 1:
        out["reason"] = reasons[0]
    s, k = bool(RE_STOP.search(text)), bool(RE_CONT.search(text))
    if s != k:
        out["stop"] = s
    out["freeze"] = bool(RE_FREEZE.search(text))
    return out


def finalize(obj, text):
    when = clean_cond(obj["when"])
    o = outcome_from_text(text)
    decision = o.get("decision", obj.get("decision"))
    reason = o.get("reason", obj.get("reason"))
    stop = o.get("stop", obj.get("stop"))
    if decision not in DECISIONS or reason not in REASONS or type(stop) is not bool:
        raise ValueError(f"bad outcome {obj}")
    freeze = bool(o["freeze"]) and decision == "DECLINE"
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def extract_json(s):
    s = s.strip()
    a, b = s.find("{"), s.rfind("}")
    return json.loads(s[a:b + 1])


_gclient = None


def _single_prompt(text):
    return "Text: " + json.dumps(text, ensure_ascii=False) + "\nOutput:"


def _batch_prompt(texts):
    lines = "\n".join(f"{i + 1}. " + json.dumps(t, ensure_ascii=False) for i, t in enumerate(texts))
    return (f"Translate each of these {len(texts)} rule texts independently, exactly as for a single text. "
            "Return ONLY {\"rules\": [object_1, ..., object_" + str(len(texts)) + "]} in the same order.\n" + lines)


async def _llm(text):
    return await _call(_single_prompt(text))


_limited_until = 0.0  # while rate limited, compile a whole ruleset in one call to save quota


def rate_limited():
    return time.monotonic() < _limited_until


_dead_until: dict = {}  # provider/model -> monotonic time; skipped while its daily quota is gone


def _chain():
    out = []
    if os.environ.get("GROQ_API_KEY"):
        out += [("groq", m.strip()) for m in GROQ_MODELS if m.strip()]
    if os.environ.get("GEMINI_API_KEY"):
        out.append(("gemini", MODEL if PROVIDER == "gemini" else "gemini-3.5-flash"))
    if os.environ.get("ANTHROPIC_API_KEY"):
        out.append(("anthropic", MODEL if PROVIDER == "anthropic" else "claude-opus-5-5"))
    return out


async def _call(prompt):
    """Try each configured provider in turn; a provider out of daily quota is skipped for a while."""
    last = None
    for prov, model in _chain():
        if time.monotonic() < _dead_until.get((prov, model), 0):
            continue
        try:
            return await _call_one(prov, model, prompt)
        except Exception as e:
            msg = str(e)
            last = e
            low = msg.lower()
            if "per day" in low or "PerDay" in msg or "(tpd)" in low or "(rpd)" in low:
                _dead_until[(prov, model)] = time.monotonic() + 3600
            elif "per minute" in low or "(tpm)" in low or "(rpm)" in low:
                _dead_until[(prov, model)] = time.monotonic() + 20
            log.warning("provider %s/%s failed: %s", prov, model, msg[:160])
    raise last or RuntimeError("no LLM provider configured")


async def _call_one(prov, model, prompt):
    global _limited_until
    for attempt in range(2):
        try:
            if prov == "groq":
                return await _llm_groq(prompt, model)
            if prov == "gemini":
                return await _llm_gemini(prompt, model)
            return await _llm_anthropic(prompt, model)
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                _limited_until = time.monotonic() + 180
            daily = "per day" in msg.lower() or "PerDay" in msg or prov == "groq"
            if ("429" in msg or "RESOURCE_EXHAUSTED" in msg or "overloaded" in msg.lower()) and attempt < 1 and not daily:
                log.warning("rate limited, retrying: %s", msg[:120])
                await asyncio.sleep(1.0)
                continue
            raise


_http = None


async def _llm_groq(prompt, model):
    global _http
    import httpx
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
    body = {"model": model, "temperature": 0, "max_completion_tokens": 6000,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]}
    if "gpt-oss" in model:
        body["reasoning_effort"] = os.environ.get("NW_REASONING", "medium")
    elif "qwen" in model:
        body["reasoning_format"] = "hidden"
    r = await _http.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                         headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]})
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code} {r.text[:300]}")
    return extract_json(r.json()["choices"][0]["message"]["content"] or "")


async def _llm_gemini(prompt, model=None):
    global _gclient
    from google import genai
    from google.genai import types
    if _gclient is None:
        _gclient = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    th = GEMINI_THINKING
    thinking = (types.ThinkingConfig(thinking_budget=int(th)) if th.lstrip("-").isdigit()
                else types.ThinkingConfig(thinking_level=th))
    cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM, temperature=0, response_mime_type="application/json",
        max_output_tokens=8000, thinking_config=thinking)
    try:
        resp = await asyncio.wait_for(
            _gclient.aio.models.generate_content(model=model or MODEL, contents=prompt, config=cfg), 12)
    except Exception as e:
        if "thinking" not in str(e).lower():
            raise
        cfg.thinking_config = None  # model without thinking controls
        resp = await asyncio.wait_for(
            _gclient.aio.models.generate_content(model=model or MODEL, contents=prompt, config=cfg), 12)
    return extract_json(resp.text or "")


async def _llm_anthropic(prompt, model=None):
    resp = await client().beta.messages.create(
        model=model or MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": EFFORT},
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": prompt}],
    )
    if resp.stop_reason == "refusal":
        raise ValueError("refusal")
    out = "".join(b.text for b in resp.content if b.type == "text")
    return extract_json(out)


async def compile_text(text):
    key = h(text)
    if key in _cache:
        return _cache[key]
    if key in _inflight:
        return await _inflight[key]

    async def go():
        last = None
        for attempt in range(2):
            try:
                rule = finalize(await _llm(text), text)
                _cache[key] = rule
                _save_cache()
                log.info("compiled %s", json.dumps(rule))
                return rule
            except Exception as e:  # noqa
                last = e
                log.warning("compile attempt %d failed: %r", attempt, e)
        log.error("compile failed for %r: %r", text, last)
        return None

    task = asyncio.ensure_future(go())
    _inflight[key] = task
    try:
        return await task
    finally:
        _inflight.pop(key, None)


async def _batch_compile(texts):
    """One LLM call for all uncached texts; fills the cache. Failures fall back to per-rule calls."""
    todo = list(dict.fromkeys(t for t in texts if h(t) not in _cache))
    size = CHUNK if CHUNK > 1 else (12 if rate_limited() else 1)
    if size <= 1 or len(todo) < 2:
        return
    chunks = [todo[i:i + size] for i in range(0, len(todo), size)]
    await asyncio.gather(*(_batch_chunk(c) for c in chunks if len(c) > 1))


async def _batch_chunk(todo):
    try:
        out = await _call(_batch_prompt(todo))
        items = out.get("rules") if isinstance(out, dict) else out
        if not isinstance(items, list) or len(items) != len(todo):
            raise ValueError(f"batch size mismatch: {type(items)}")
        for t, obj in zip(todo, items):
            try:
                _cache[h(t)] = finalize(obj, t)
            except Exception as e:
                log.warning("batch item failed, will retry singly: %r", e)
        _save_cache()
    except Exception as e:
        log.warning("batch compile failed, falling back to single: %r", e)


def ruleset_key(rules):
    return h(json.dumps(rules, sort_keys=True, ensure_ascii=False))


def start(rules, retry=False):
    """Begin compiling a ruleset (idempotent). Returns the asyncio.Task.
    retry=True starts a new attempt if the previous one finished with failed rules."""
    k = ruleset_key(rules)
    t = _rulesets.get(k)
    if t is not None and retry and t.done() and not t.cancelled() and t.result().get("failed"):
        t = None
    if t is None:
        t = asyncio.ensure_future(_compile_ruleset(rules))
        _rulesets[k] = t
        if len(_rulesets) > 2000:
            for old in list(_rulesets)[:500]:
                _rulesets.pop(old, None)
    return t


async def _compile_ruleset(rules):
    try:
        enabled = [r for r in rules.get("rules", []) if type(r) is dict and r.get("enabled") is True]
        enabled.sort(key=lambda r: (r["priority"], r["id"]))
        await _batch_compile([r["text"] for r in enabled])
        compiled = await asyncio.gather(*(compile_text(r["text"]) for r in enabled))
        out = []
        for r, c in zip(enabled, compiled):
            if c is not None:
                out.append({"id": r["id"], **c})
        return {"default": rules["default"], "rules": out,
                "failed": [r["id"] for r, c in zip(enabled, compiled) if c is None]}
    except Exception:
        log.exception("ruleset compile failed")
        return {"default": rules.get("default", {"decision": "APPROVE", "reason": "NONE"}), "rules": [],
                "failed": ["*"]}
