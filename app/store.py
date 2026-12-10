"""Crash/restart safety: each night's state is written to disk and reloaded on startup.

Hosting may stop and restart the process (Fly trial machines stop every few minutes; deploys
restart it). Without this every running night would be lost and answer UNKNOWN_SESSION.
Enabled when NW_STATE_DIR is set (a persistent volume in production).
"""
import asyncio
import hashlib
import logging
import os
from datetime import datetime

import orjson

log = logging.getLogger("nightwatch")

STATE_DIR = os.environ.get("NW_STATE_DIR", "")
FLUSH_EVERY = 0.25  # seconds

_dirty: set = set()


def enabled():
    return bool(STATE_DIR)


def _path(sid):
    return os.path.join(STATE_DIR, "sessions", hashlib.sha1(sid.encode()).hexdigest() + ".json")


def mark(sess):
    if STATE_DIR:
        _dirty.add(sess.sid)


def _plain(ev):
    return {k: v for k, v in ev.items() if k != "_t"}


def dump(sess):
    return orjson.dumps({
        "sid": sess.sid,
        "config": sess.config,
        "next_seq": sess.next_seq,
        "done": [[s, k.decode(), st, body] for s, (k, st, body) in sess.done.items()],
        "skipped": sorted(sess.skipped),
        "balances": sess.balances,
        "holds": [[s, h] for s, h in sess.holds.items()],
        "frozen": sorted(sess.frozen),
        "fraud_payees": sorted(sess.fraud_payees),
        "hold_used": [[d, h, n] for (d, h), n in sess.hold_used.items()],
        "history": [_plain(e) for e in sess.history],
        "rules": sess.ruleset[2] if sess.ruleset else None,
    })


def load_into(sess, d):
    sess.next_seq = d["next_seq"]
    sess.done = {s: (k.encode(), st, body) for s, k, st, body in d["done"]}
    sess.skipped = set(d["skipped"])
    sess.balances = d["balances"]
    sess.holds = {s: h for s, h in d["holds"]}
    sess.frozen = set(d["frozen"])
    sess.fraud_payees = set(d["fraud_payees"])
    sess.hold_used = {(dd, h): n for dd, h, n in d["hold_used"]}
    sess.history = []
    for e in d["history"]:
        e["_t"] = datetime.fromisoformat(e["ts"])
        sess.history.append(e)
    sess.events_by_seq = {e["seq"]: e for e in sess.history}


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


async def flush():
    from .session import SESSIONS
    if not _dirty:
        return
    sids = list(_dirty)
    _dirty.clear()
    jobs = []
    for sid in sids:
        sess = SESSIONS.get(sid)
        if sess is not None:
            jobs.append((_path(sid), dump(sess)))
    if jobs:
        await asyncio.to_thread(lambda: [_write(p, b) for p, b in jobs])


async def flusher():
    while True:
        await asyncio.sleep(FLUSH_EVERY)
        try:
            await flush()
        except Exception:
            log.exception("state flush failed")


def remove(sid):
    if STATE_DIR:
        try:
            os.remove(_path(sid))
        except OSError:
            pass


def restore():
    """Load every saved night. Returns how many were restored."""
    from . import pipeline
    from .session import SESSIONS, Session
    if not STATE_DIR:
        return 0
    d = os.path.join(STATE_DIR, "sessions")
    os.makedirs(d, exist_ok=True)
    n = 0
    for name in os.listdir(d):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), "rb") as f:
                data = orjson.loads(f.read())
            sess = Session(data["sid"], data["config"])
            load_into(sess, data)
            if data.get("rules") is not None:
                pipeline._set_ruleset(sess, data["rules"])
            SESSIONS[sess.sid] = sess
            n += 1
        except Exception:
            log.exception("could not restore %s", name)
    log.info("restored %d nights from %s", n, d)
    return n
