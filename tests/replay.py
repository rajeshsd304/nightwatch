"""Replay a Night file against a service and diff the answers.

usage: python -m tests.replay https://your-url tests/night0.json [--fresh]
--fresh  rewrites session_id with a random suffix so you can replay repeatedly.
"""
import asyncio
import json
import sys
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "explanation")


def diff(exp_status, exp_body, status, body):
    errs = []
    if status != exp_status:
        errs.append(f"status {status} != {exp_status}")
    if "error" in exp_body or "error" in body:
        if body.get("error") != exp_body.get("error"):
            errs.append(f"error {body.get('error')} != {exp_body.get('error')}")
        return errs
    for k in GRADED:
        if k in exp_body and body.get(k) != exp_body.get(k):
            errs.append(f"{k}: {body.get(k)!r} != {exp_body.get(k)!r}")
    for k, v in (exp_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k)
        if got != v or type(got) is not type(v):
            errs.append(f"facts.{k}: {got!r} != {v!r}")
    return errs


async def send(c, url, ev):
    r = await c.post(url + "/decide", content=json.dumps(ev, ensure_ascii=False).encode(),
                     headers={"content-type": "application/json"})
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"_raw": r.text}


async def replay(url, night, fresh=False, client=None):
    sfx = "-" + uuid.uuid4().hex[:6] if fresh else ""
    dels = night["deliveries"]
    for d in dels:
        d["event"]["session_id"] = d["event"]["session_id"] + sfx if fresh else d["event"]["session_id"]
    waves = night.get("waves", [])
    own = client is None
    c = client or httpx.AsyncClient(timeout=10)
    fails = 0
    i = 0
    try:
        while i < len(dels):
            d = dels[i]
            if d.get("wave") == "ooo":
                blk = d.get("block", 0)
                group = []
                while i < len(dels) and dels[i].get("wave") == "ooo" and dels[i].get("block", 0) == blk:
                    group.append(dels[i]); i += 1
                order = waves[blk]["order"] if blk < len(waves) else [g["event"]["seq"] for g in group]
                by_seq = {g["event"]["seq"]: g for g in group}
                seqd = [by_seq[s] for s in order if s in by_seq] + [g for g in group if g["event"]["seq"] not in order]

                async def fire(g, delay):
                    await asyncio.sleep(delay)
                    return g, await send(c, url, g["event"])
                res = await asyncio.gather(*(fire(g, 0.05 * k) for k, g in enumerate(seqd)))
            else:
                res = [(d, await send(c, url, d["event"]))]
                i += 1
            for g, (st, body) in res:
                e = diff(g["status"], g["body"], st, body)
                tag = f"seq {g['event']['seq']:>3} {g['event']['type']:<16}"
                if e:
                    fails += 1
                    print(f"FAIL {tag} " + "; ".join(e))
                else:
                    print(f"ok   {tag} {body.get('decision') or body.get('error')}")
    finally:
        if own:
            await c.aclose()
    print(f"\n{len(dels) - fails}/{len(dels)} deliveries matched")
    return fails


if __name__ == "__main__":
    url, path = sys.argv[1].rstrip("/"), sys.argv[2]
    with open(path) as f:
        night = json.load(f)
    sys.exit(1 if asyncio.run(replay(url, night, "--fresh" in sys.argv)) else 0)
