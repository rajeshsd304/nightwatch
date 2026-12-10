import asyncio
import logging

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import Response

from . import session
from .validate import VErr, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI()


def jresp(body, status=200):
    return Response(content=orjson.dumps(body), status_code=status, media_type="application/json")


@app.on_event("startup")
async def _startup():
    asyncio.create_task(session.janitor())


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
