import asyncio
import json

import httpx

from app import compiler, session
from app.main import app
from tests.replay import replay

R2 = {
  "Decline it as an account takeover": {"when": {"all": [
      {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
      {"fact": "counterparty.is_new", "op": "eq", "value": True},
      {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
               {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
      "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
  "If the customer's SIM was swapped": None,  # same as above
  "If the customer has failed to log in": {"when": {"all": [
      {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
      {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
      "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False},
}
R2["If the customer's SIM was swapped"] = R2["Decline it as an account takeover"]


async def fake_llm(text):
    for k, v in R2.items():
        if text.startswith(k):
            return json.loads(json.dumps(v))
    raise ValueError("unknown text")


def test_night0_offline():
    compiler._cache.clear(); compiler._rulesets.clear()
    compiler._llm = fake_llm
    compiler.CACHE_FILE = "/tmp/claude-501/nw_test_cache.json"
    session.SESSIONS.clear()
    with open("tests/night0.json") as f:
        night = json.load(f)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await replay("", night, client=c)
    assert asyncio.run(go()) == 0
