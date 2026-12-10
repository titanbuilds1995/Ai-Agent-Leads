"""Rodrigo lifts a do-not-contact himself (2026-12-10, Michael Fernandez / 1000 SW 136th Pl: "this lead is in do not contact, I need
us to override this command, because I talked with him on the phone").

The reply reader puts an agent on do-not-contact when they say stop, and `GmailClient.send` refuses any email into a thread where
they told us to stop (contact_guard.told_us_to_stop). Both were "no override". Now ONE explicit comment from Rodrigo on the lead's
card lifts both for that agent:

    "override do not contact"  /  "remove him from do not contact"  /  "take her off DNC"  /  "lift the stop"

What happens (Mac, comments pass / approvals round): the agent's do-not-contact rows are deleted, the override is recorded
(table `contact_overrides` + data/contact_overrides.json, which the send guard reads), the conversation is reopened (thread state
STOPPED -> OPEN) and the card gets one ✅ comment and goes to Needs Me. NOTHING is sent: the next email still needs his drag to
Approved. The rest of the same comment (e.g. an offer at a price) is handled as usual in the same round.

Only his own comment does it. An agent who says stop AGAIN after the override is stopped again (the override only covers what
was said before it).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger(__name__)

OVERRIDE_RE = re.compile(
    r"\b(?:override|overwrite|remove|lift|clear|undo|take (?:him|her|them|it|this|the agent) off|take off|get (?:him|her|them) off)\b"
    r"[^.?!\n]{0,40}?\b(?:do[- ]?not[- ]?contact|dnc|the stop|stop list|this (?:block|command))\b|"
    r"\b(?:do[- ]?not[- ]?contact|dnc)\b[^.?!\n]{0,20}?\b(?:override|overridden|lifted|removed|off)\b", re.I)

# The send guard reads this file; cli sets the real path (cfg.root / "data").
OVERRIDES_FILE = Path(__file__).resolve().parents[1] / "data" / "contact_overrides.json"

SCHEMA = """CREATE TABLE IF NOT EXISTS contact_overrides (
  id INTEGER PRIMARY KEY, agent_id INTEGER, email TEXT, phone TEXT, card_gid TEXT, said TEXT, created_at TEXT NOT NULL)"""


def asks_override(text: str) -> bool:
    return bool(OVERRIDE_RE.search(text or ""))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load() -> dict[str, str]:
    try:
        return json.loads(OVERRIDES_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def overridden_at(email: str | None) -> str | None:
    """When Rodrigo lifted the stop for this address (ISO, UTC), or None."""
    return _load().get((email or "").strip().lower()) if email else None


def record(email: str | None) -> None:
    if not email:
        return
    data = _load()
    data[email.strip().lower()] = _now()
    try:
        OVERRIDES_FILE.parent.mkdir(parents=True, exist_ok=True)
        OVERRIDES_FILE.write_text(json.dumps(data, indent=1, sort_keys=True))
    except OSError as e:
        log.warning("contact override file not written (%s): %s", OVERRIDES_FILE, e)


def lift(conn, agent_id: int | None, email: str | None, phone: str | None, card_gid: str | None = None, said: str = "") -> int:
    """Delete the do-not-contact rows for this agent, reopen their stopped threads, record the override. Returns rows removed."""
    conn.execute(SCHEMA)
    em = (email or "").strip().lower() or None
    q, args = [], []
    if agent_id:
        q.append("agent_id=?"); args.append(agent_id)
    if em:
        q.append("email=?"); args.append(em)
    if phone:
        q.append("phone=?"); args.append(phone)
    removed = 0
    if q:
        removed = conn.execute(f"DELETE FROM do_not_contact WHERE {' OR '.join(q)}", args).rowcount or 0
    if agent_id:
        try:
            conn.execute("UPDATE threads SET state='OPEN', updated_at=? WHERE agent_id=? AND state='STOPPED'", (_now(), agent_id))
        except Exception as e:  # noqa: BLE001  (older databases name the column differently)
            log.warning("contact override: thread not reopened for agent %s: %s", agent_id, e)
    conn.execute("INSERT INTO contact_overrides(agent_id,email,phone,card_gid,said,created_at) VALUES(?,?,?,?,?,?)",
                 (agent_id, em, phone, card_gid, (said or "")[:500], _now()))
    record(em)
    return removed


def handle(conn, asana, gid: str, card: dict[str, Any], feedback: list[str], needs_me: str | None) -> bool:
    """His comment asks to lift the stop: lift it, one comment, card to Needs Me. True when it did (the rest of the comment
    is still handled by the caller)."""
    text = " ".join(feedback or [])
    if not asks_override(text):
        return False
    row = db.row_to_dict(conn.execute("SELECT agent_id, to_address FROM outreach WHERE id=?", (card.get("outreach_id"),)).fetchone()) or {}
    agent = db.row_to_dict(conn.execute("SELECT * FROM agents WHERE id=?", (row.get("agent_id"),)).fetchone()) or {} if row.get("agent_id") else {}
    email = card.get("to") or row.get("to_address") or agent.get("email")
    with db.tx(conn):
        removed = lift(conn, row.get("agent_id"), email, agent.get("phone"), gid, text)
    name = (agent.get("name") or "this agent").split()[0]
    asana.comment(gid, f"🤖 ✅ Do-not-contact lifted for {name} ({email or 'no email on file'}), on your word that you talked to them. "
                       f"{'Removed from the do-not-contact list. ' if removed else ''}Nothing was sent. Charles can write to them again: "
                       "the next email still waits for your drag to Approved. If they tell us to stop again, they are stopped again.")
    if needs_me:
        try:
            asana.move(gid, needs_me)
        except Exception as e:  # noqa: BLE001
            log.warning("contact override: card %s not moved: %s", gid, e)
    return True
