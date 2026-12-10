"""State survives a restart (store.dump -> restore)."""
import asyncio

from app import session, store
from tests.test_pipeline import BIG, post, rule, run, start, tr, ev


def test_restart_keeps_night(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STATE_DIR", str(tmp_path))

    async def go(c):
        await post(c, start("S", [rule("H", BIG, "HOLD", "MULE_ACTIVITY", freeze=False)], cap=5))
        st, b1 = await post(c, tr("S", 2, 100))       # HOLD, balance 900
        st, b2 = await post(c, tr("S", 3, 10, cp="X-2"))
        await store.flush()
        old = session.SESSIONS.pop("S")
        assert store.restore() == 1                    # "restart"
        new = session.SESSIONS["S"]
        assert new.balances == old.balances and new.next_seq == 4 and new.holds == old.holds
        # duplicate after restart replays the stored answer
        assert await post(c, tr("S", 2, 100)) == (200, b1)
        # changed payload still detected
        assert (await post(c, tr("S", 2, 101)))[1] == {"error": "PAYLOAD_MISMATCH"}
        # verdict on a hold made before the restart still releases the money
        await post(c, ev("S", 4, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        st, b = await post(c, tr("S", 5, 1, cp="X-2"))
        assert b["balance_after"] == 989, b
        # features still see pre-restart history
        assert [e["seq"] for e in session.SESSIONS["S"].history] == [1, 2, 3, 4, 5]
    run(go)
