"""Per-night state and the sequencer (ordering, idempotency, gaps)."""
import asyncio
import logging
import time

import orjson

from . import pipeline, store
from .validate import MONEY, VErr

log = logging.getLogger("nightwatch")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
AWAIT_CAP = 6.8
IDLE_TTL = 2 * 3600

SESSIONS: dict = {}


def payload_key(raw):
    d = {k: v for k, v in raw.items() if k != "received_at"}
    return orjson.dumps(d, option=orjson.OPT_SORT_KEYS)


class Session:
    def __init__(self, sid, config):
        self.sid = sid
        self.config = config
        self.gap = config["gap_timeout_ms"] / 1000.0
        self.next_seq = 1
        self.done = {}          # seq -> (key, status, body)
        self.skipped = set()
        self.pending = {}       # seq -> (key, event, future)
        self.gap_deadline = {}  # seq -> monotonic deadline
        self.lock = asyncio.Lock()
        self.timer = None
        self.last_active = time.monotonic()
        # bank state
        self.accounts = {a["account_id"]: a for a in config["accounts"]}
        self.balances = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.holds = {}          # seq -> dict(acc, amount, to, open)
        self.frozen = set()
        self.fraud_payees = set()
        self.hold_used = {}      # (date, hour) -> int
        self.history = []        # processed events, seq order
        self.events_by_seq = {}  # seq -> processed event
        self.ruleset = None      # compiled ruleset object (see compiler)

    # ---- sequencing ----------------------------------------------------
    async def submit(self, seq, key, ev):
        self.last_active = time.monotonic()
        if seq in self.done:
            k, st, body = self.done[seq]
            return (st, body) if k == key else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq in self.skipped or seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        if seq in self.pending:
            k, _, fut = self.pending[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
        else:
            fut = asyncio.get_running_loop().create_future()
            self.pending[seq] = (key, ev, fut)
            now = time.monotonic()
            for m in range(self.next_seq, seq):
                if m not in self.pending and m not in self.gap_deadline:
                    self.gap_deadline[m] = now + self.gap
            await self.drain()
        try:
            return await asyncio.wait_for(asyncio.shield(fut), AWAIT_CAP)
        except asyncio.TimeoutError:
            log.error("timeout waiting sid=%s seq=%s", self.sid, seq)
            return 200, dict(ACK)

    async def drain(self):
        async with self.lock:
            while True:
                s = self.next_seq
                if s in self.pending:
                    key, ev, fut = self.pending.pop(s)
                    self.gap_deadline.pop(s, None)
                    st, body = await self._process(ev)
                    self.done[s] = (key, st, body)
                    if not fut.done():
                        fut.set_result((st, body))
                    self.next_seq += 1
                elif s in self.gap_deadline and time.monotonic() >= self.gap_deadline[s]:
                    del self.gap_deadline[s]
                    self.skipped.add(s)
                    log.info("gave up sid=%s seq=%s", self.sid, s)
                    self.next_seq += 1
                else:
                    break
            store.mark(self)
            self._schedule()

    def _schedule(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if not self.pending:
            return
        dl = self.gap_deadline.get(self.next_seq)
        if dl is None:
            # should not happen; make sure we never hang
            dl = time.monotonic() + self.gap
            self.gap_deadline[self.next_seq] = dl
        loop = asyncio.get_running_loop()
        delay = max(0.0, dl - time.monotonic()) + 0.002
        self.timer = loop.call_later(delay, lambda: asyncio.ensure_future(self.drain()))

    async def _process(self, ev):
        try:
            return await pipeline.process(self, ev)
        except Exception:
            log.exception("process failed sid=%s seq=%s", self.sid, ev.get("seq"))
            if ev["type"] in MONEY:
                acc = ev.get("account_id")
                return 200, {"decision": "APPROVE" if ev["type"] in ("SALARY_CREDIT", "REMITTANCE_IN") else "DECLINE",
                             "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                             "balance_after": self.balances.get(acc), "facts": {},
                             "explanation": "internal error"}
            return 200, dict(ACK)


async def handle(raw, ev):
    """ev is validated+stripped, raw is the original dict. Returns (status, body)."""
    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
    sess = SESSIONS.get(sid)
    if sess is None:
        if typ != "SESSION_START":
            raise VErr("UNKNOWN_SESSION")
        sess = Session(sid, ev["config"])
        SESSIONS[sid] = sess
        pipeline.prepare(sess, ev)  # starts rule compilation early
        return await sess.submit(seq, payload_key(raw), ev)

    if typ in MONEY:
        if ev["account_id"] not in sess.accounts:
            raise VErr("UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in sess.accounts:
            raise VErr("UNKNOWN_ACCOUNT")
    if typ in ("RULES_UPDATE", "SESSION_START"):
        pipeline.prepare(sess, ev)
    return await sess.submit(seq, payload_key(raw), ev)


async def janitor():
    while True:
        await asyncio.sleep(300)
        now = time.monotonic()
        for sid in [s for s, x in SESSIONS.items() if now - x.last_active > IDLE_TTL]:
            SESSIONS.pop(sid, None)
            store.remove(sid)
