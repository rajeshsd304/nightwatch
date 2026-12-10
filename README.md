# Night Watch: real-time rule engine (Byte City AI Hackathon, Mission 01)

One HTTPS service: `GET /health`, `POST /decide`. Python 3.12, FastAPI, a single uvicorn worker, all state in memory.

## Architecture

```
POST /decide
  -> parse + stateless validation (validate.py)        400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE
  -> session lookup + account checks (session.py)       400 UNKNOWN_SESSION / UNKNOWN_ACCOUNT
  -> Sequencer (session.py, one per session_id)
       done      -> replay stored response, or 409 PAYLOAD_MISMATCH
       skipped / seq < next -> 409 STALE_SEQ
       pending   -> share the same future
       future    -> buffer; missing seqs get deadline = now + gap_timeout_ms
     drain(): under a per-session asyncio.Lock, process next_seq or give it up when its deadline passes
  -> pipeline.process (pipeline.py), strictly in seq order
       money in -> credit | frozen -> DECLINE | funds -> DECLINE
       -> rules (evaluator.py + features.py) -> hold capacity -> freeze -> apply + store
```

* **Ordering and idempotency.** Every response is stored under its seq. Duplicates replay the first answer byte for byte, even after a rules change; `received_at` is ignored when comparing payloads. A lost event is given up after `gap_timeout_ms`, and when several are lost they are given up together. Requests for different sessions never block each other.
* **Concurrency.** Events in a session are processed one at a time, in seq order, under a lock, so a burst of 30 withdrawals can never overdraw an account.
* **Ledger.** Available balance = opening balance + credits − approved debits − open holds. A HOLD reserves the amount; an analyst verdict FRAUD releases it and LEGIT captures it (and credits the receiving account on an INTERNAL transfer). A FRAUD verdict on a transfer marks its payee as `confirmed_fraud`. Hold capacity is counted per Dhaka clock hour of the event's `ts`.
* **Features.** Table-driven (`features.py`): one line per keyword of the Rule Language table, giving event types, key, window, aggregation, whether the current event counts, and filter. History is every processed event of the night, in seq order.
* **Evaluator.** Strict JSON types: booleans are not numbers. Every operator except `is_missing` is false on a missing fact, `contains_any` uses NFC normalization and lower-casing, and anything the table does not define counts as missing. The `facts` in a response are every table fact read by any enabled rule.
* **Rule compiler** (`compiler.py`). Each English rule text is sent to an LLM (Gemini `gemini-3.5-flash` by default, or Claude) with a system prompt holding the keyword table, the desk's conventions and a few-shot example). The output is validated: unknown facts become `undefined.*`, which always reads as missing. The outcome (decision, reason, freeze, stop) is cross-checked against the fixed outcome phrases with regex. Compiling starts as soon as a SESSION_START or RULES_UPDATE arrives, rules are compiled in parallel, results are cached by text hash, and the event is always answered with ACK (a 422 is never the expected answer). When the LLM starts returning 429 (rate limited), the remaining rules of a ruleset are compiled together in one call, and rules that still failed are retried in the background for later events.
* **Restart safety** (`store.py`). After every processed event the night's state (stored responses, balances, holds, frozen accounts, confirmed-fraud payees, hold capacity used, history, ruleset) is written to `NW_STATE_DIR`. It is written atomically, at most every 250 ms, and again on shutdown. On startup every saved night is reloaded, so a host restart doesn't turn running nights into `UNKNOWN_SESSION`, and duplicates still replay their first answer.
* **Console.** `GET /` serves a small request/response console for manual testing. The grader only uses `/health` and `/decide`.

## Run and test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q                              # offline suite (LLM stubbed)
set -a; source .env; set +a                                # GEMINI_API_KEY=...
.venv/bin/python -m tests.compile_check                    # live compiler check
.venv/bin/uvicorn app.main:app --port 8080 --workers 1
.venv/bin/python -m tests.replay http://localhost:8080 tests/night0.json --fresh
```

Environment: `GEMINI_API_KEY` (uses Gemini, default model `gemini-3.5-flash`) or `ANTHROPIC_API_KEY` (uses Claude, default `claude-opus-5-5`); `NW_MODEL` overrides the model, `NW_THINKING` sets the Gemini thinking budget (default 1024); `NW_STATE_DIR` turns on state persistence; `NW_CACHE` is where compiled rules are cached.

## Deploy (Fly.io, Singapore, always on)

```bash
fly launch --no-deploy --copy-config --name <app> --region sin
fly secrets set GEMINI_API_KEY=...
fly deploy
```
