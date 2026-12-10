import orjson
from fastapi import FastAPI, Request
from fastapi.responses import Response

app = FastAPI()

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def jresp(body, status=200):
    return Response(content=orjson.dumps(body), status_code=status, media_type="application/json")


@app.get("/health")
async def health():
    return jresp({"status": "ok"})


@app.post("/decide")
async def decide(request: Request):
    return jresp(ACK)
