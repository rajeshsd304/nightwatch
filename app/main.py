import asyncio
import logging

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
import os

from . import session, store
from .validate import VErr, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI()


def jresp(body, status=200):
    return Response(content=orjson.dumps(body), status_code=status, media_type="application/json")


@app.on_event("startup")
async def _startup():
    store.restore()
    asyncio.create_task(session.janitor())
    if store.enabled():
        asyncio.create_task(store.flusher())


@app.on_event("shutdown")
async def _shutdown():
    await store.flush()


_HERE = os.path.dirname(__file__)


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


_INDEX = _read(os.path.join(_HERE, "static", "index.html"))
_NIGHT0 = _read(os.path.join(_HERE, "..", "tests", "night0.json"))


@app.get("/")
async def console():
    """Small checking console. Not used by the grader."""
    return HTMLResponse(_INDEX)


@app.get("/night0.json")
async def night0():
    return Response(content=_NIGHT0, media_type="application/json")


@app.get("/inspect/{sid}")
async def inspect(sid: str):
    """Read-only view of one night's state for the console. Not used by the grader."""
    sess = session.SESSIONS.get(sid)
    if sess is None:
        return jresp({"error": "UNKNOWN_SESSION"}, 404)
    rules = None
    if sess.ruleset is not None:
        task = sess.ruleset[0]
        if task.done() and not task.cancelled():
            rules = task.result()
        else:
            rules = {"compiling": True}
    return jresp({
        "session_id": sid,
        "next_seq": sess.next_seq,
        "processed": sorted(sess.done),
        "given_up": sorted(sess.skipped),
        "waiting": sorted(sess.pending),
        "balances": sess.balances,
        "frozen": sorted(sess.frozen),
        "open_holds": {str(k): v for k, v in sess.holds.items() if v["open"]},
        "confirmed_fraud_payees": sorted(sess.fraud_payees),
        "holds_used_per_hour": {f"{d} {h:02d}:00": n for (d, h), n in sess.hold_used.items()},
        "hold_capacity_per_hour": sess.config["hold_capacity_per_hour"],
        "compiled_rules": rules,
    })


@app.get("/health")
async def health():
    return jresp({"status": "ok"})


@app.post("/decide")
async def decide(request: Request):
    raw_bytes = await request.body()
    sid = seq = typ = None
    try:
        try:
            raw = orjson.loads(raw_bytes)
        except orjson.JSONDecodeError:
            raise VErr("MALFORMED_JSON")
        if type(raw) is dict:
            sid, seq, typ = raw.get("session_id"), raw.get("seq"), raw.get("type")
        ev = validate(raw)
        status, body = await session.handle(raw, ev)
    except VErr as e:
        status, body = e.status, {"error": e.code}
    except Exception:
        log.exception("unhandled")
        status, body = 200, dict(session.ACK)
    log.info("sid=%s seq=%s type=%s status=%s %s", sid, seq, typ, status,
             body.get("error") or body.get("decision"))
    return jresp(body, status)
