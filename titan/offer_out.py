"""A lead with an offer out goes to "Offer out" on Titan MLS Warm Leads (Rodrigo, 2026-12-03: "once I send an offer out on a
lead I want the property to transfer to my offer out column in my Titan MLS Warm Leads").

Two ways an offer goes out, both end in the same column:
  * the engine sent it (offer log, `offers`): the card moves once the ball is with the agent. A lead whose agent already wrote
    back after the offer needs Rodrigo first and stays where it is until that is answered;
  * he sent it from his own email and set "Offer sent?" (or the 2nd-house field) to Yes on the card: the card moves at the next
    pass, and stays in Offer out until the agent writes again (the engine cannot see his own mailbox).
The card is taken off the MLS board (one card, one place). Once per card: a card he drags back is not moved again by this step.
Never moved: a card in Skip / warm Closed, a completed or deleted card."""
from __future__ import annotations

import logging
from typing import Any

from .util import iso, now_utc, parse_iso
from .warm_leads import warm_cfg

log = logging.getLogger(__name__)
FIELD_SINCE = "2026-12-01T00:00:00Z"        # the "Offer sent?" fields did not exist before this


def _kv(conn, key: str, value: str | None = None) -> str | None:
    if value is None:
        r = conn.execute("SELECT value FROM commercial_kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else None
    conn.execute("INSERT INTO commercial_kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    return value


def _done(conn, gid: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM offer_out_moves WHERE card_gid=?", (gid,)).fetchone())


def _note(conn, gid: str, source: str, moved: bool, note: str = "") -> None:
    conn.execute("INSERT OR REPLACE INTO offer_out_moves(card_gid, source, moved, at, note) VALUES (?,?,?,?,?)",
                 (gid, source, 1 if moved else 0, iso(), note[:200]))


def _memberships(t: dict[str, Any]) -> tuple[set[str], set[str]]:
    ms = t.get("memberships") or []
    return ({str((m.get("section") or {}).get("gid")) for m in ms if m.get("section")},
            {str((m.get("project") or {}).get("gid")) for m in ms if m.get("project")})


def _state(asana, gid: str) -> dict[str, Any] | None:
    try:
        return asana.task(gid, fields="name,completed,memberships.section.gid,memberships.project.gid") or {}
    except TypeError:                           # a client whose task() takes no fields
        return asana.task(gid) or {}
    except Exception as e:  # noqa: BLE001
        if "404" in str(e) or isinstance(e, KeyError):
            return None
        raise


def _move(conn, cfg: Any, asana, gid: str, source: str, line: str, t: dict[str, Any] | None = None) -> str:
    """Put one card in warm "Offer out" and take it off the MLS board. Returns moved / there / left / gone."""
    a = cfg.get("outreach.asana", {}) or {}
    w = warm_cfg(cfg)
    dest, main = str(w["offer_out"]), str(a.get("project") or "")
    t = t if t is not None and t.get("memberships") is not None else _state(asana, gid)
    if t is None:
        _note(conn, gid, source, False, "card deleted")
        return "gone"
    secs, projs = _memberships(t)
    if dest in secs:
        _note(conn, gid, source, False, "already in Offer out")
        return "there"
    if t.get("completed") or secs & {str(x) for x in (a.get("skip"), w.get("closed")) if x}:
        _note(conn, gid, source, False, "in Skip / Closed / completed")
        return "left"
    asana.move(gid, dest)
    if main and main in projs and hasattr(asana, "remove_project"):
        try:
            asana.remove_project(gid, main)
        except Exception as e:  # noqa: BLE001 — the card is in Offer out; it only still shows on the MLS board too
            log.warning("offer out: card %s not taken off the MLS board: %s", gid, e)
    try:
        asana.comment(gid, line)
    except Exception as e:  # noqa: BLE001
        log.info("offer out: comment on %s: %s", gid, e)
    _note(conn, gid, source, True)
    return "moved"


def _engine_offers(conn, cfg: Any, asana, n: dict[str, int]) -> None:
    from .card_fields import card_for_house
    from .conversations import where_we_stand
    for r in conn.execute("SELECT id, property_id, agent_id, price FROM offers WHERE status IN ('SENT','COUNTERED') ORDER BY id").fetchall():
        card = card_for_house(conn, r[1]) if r[1] else None
        if not card or _done(conn, card[0]):
            continue
        st = where_we_stand(conn, r[2]) if r[2] else None
        if st and st["kind"] == "CLOSED":
            _note(conn, card[0], "engine", False, "the agent closed it")
            continue
        if st and st["kind"] != "WAITING":
            n["waiting_on_him"] += 1            # the agent wrote after the offer: his move first, looked at again next round
            continue
        res = _move(conn, cfg, asana, card[0], "engine",
                    f"Offer out (${int(r[3]):,}): moved to \"Offer out\" on Titan MLS Warm Leads.")
        n[res] = n.get(res, 0) + 1


def _marked_by_him(conn, cfg: Any, asana, n: dict[str, int]) -> None:
    from .card_fields import house_boards, offer_field_names
    if not hasattr(asana, "changed_tasks"):
        return
    names = {x.strip().lower() for x in offer_field_names(cfg)}
    engine_marked = {r[0] for r in conn.execute("SELECT card_gid FROM offer_marks WHERE card_gid IS NOT NULL")}
    for project in house_boards(cfg):
        key = f"offer_out_seen:{project}"
        started = iso(now_utc())
        for t in asana.changed_tasks(project, _kv(conn, key) or FIELD_SINCE):
            gid = t["gid"]
            yes = any((f.get("name") or "").strip().lower() in names and ((f.get("enum_value") or {}).get("name") or "").strip().lower() == "yes"
                      for f in t.get("custom_fields") or [])
            if not yes or gid in engine_marked or _done(conn, gid):
                continue                        # the engine's own Yes is handled from the offer log
            res = _move(conn, cfg, asana, gid, "field", "You marked Offer sent: moved to \"Offer out\" on Titan MLS Warm Leads.", t)
            n[res] = n.get(res, 0) + 1
        _kv(conn, key, started)


def work(conn, cfg: Any, asana) -> dict[str, int]:
    n = {"moved": 0, "waiting_on_him": 0}
    w = warm_cfg(cfg)
    if not w.get("offer_out") or not w.get("offer_out_auto", True):
        return n
    for step in (_engine_offers, _marked_by_him):
        try:
            step(conn, cfg, asana, n)
        except Exception as e:  # noqa: BLE001 — the other source still runs; retried next pass
            log.warning("offer out (%s): %s", step.__name__, e)
            n["error"] = str(e)[:200]
        conn.commit()
    return n


def holds(conn, asana, gid: str, last_in_at: str | None) -> bool:
    """True when the lead board must leave this card in warm "Offer out": he marked the offer himself (the engine never saw
    it go, so the thread still reads "our turn") and the agent has not written since the card went there."""
    here = getattr(asana, "here", None)
    w = getattr(asana, "w", None)
    if not here or not w or here.get(gid) != w.get("offer_out"):
        return False
    r = conn.execute("SELECT at FROM offer_out_moves WHERE card_gid=? AND source='field' AND moved=1", (gid,)).fetchone()
    if not r:
        return False
    moved, last = parse_iso(r[0]), parse_iso(last_in_at)
    return not (moved and last and last > moved)
