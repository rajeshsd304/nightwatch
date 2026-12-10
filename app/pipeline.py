"""Bank mechanics and decision pipeline (Problem Statement 10). Stub; filled in next step."""
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def prepare(sess, ev):
    """Called on arrival of SESSION_START / RULES_UPDATE (before its turn)."""
    return None


async def process(sess, ev):
    sess.history.append(ev)
    sess.events_by_seq[ev["seq"]] = ev
    return 200, dict(ACK)
