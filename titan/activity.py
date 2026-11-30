"""THE LIVE BOARD (Rodrigo, 2026-11-30: "a live board on Vercel ... how many emails we've sent, how many we've approved, how
many we've skipped ... how many offers we've sent out on any given day ... if a lead is moved, that means a lead has been
worked on ... tracked on an hourly basis").

Two halves:
- `track_moves`: reads Asana's own "moved this task from X to Y" history for every card changed since the last look (house
  boards only: Email Approvals + Warm Leads) into `card_moves`, each with who moved it. The engine and Rodrigo are the same
  Asana user, so the engine writes its own moves down (`asana.MOVE_LOG`); a move that is not in that log is his.
- `build`: per Eastern-time day and hour: emails sent, approved, skipped, offers sent, leads worked on, replies in. Pure
  reads of the database.
`sync` uploads the result to the dashboard's Blob store (titan/activity.json) only when a number changed. It runs with the
5-minute comments pass, the approvals round and check-replies, so the page is at most a few minutes behind. Sends nothing."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

from . import asana as asana_mod
from . import db
from .asana import BOT
from .util import ET, et_day_bounds, iso, log, now_utc, parse_iso

BLOB_PATH = "titan/activity.json"
ENGINE_WINDOW_S = 150       # a story this close to a logged engine move into the same column is the engine's
GUESS_WINDOW_S = 20         # before the move log existed: a move with an engine comment this close is read as the engine's


def _cfg(cfg: Any) -> dict[str, Any]:
    return cfg.get("report.live_board", {}) or {}


def _a(cfg: Any) -> dict[str, Any]:
    return cfg.get("outreach.asana", {}) or {}


def _kv(conn, key: str, value: str | None = None) -> str | None:
    if value is None:
        r = conn.execute("SELECT value FROM activity_kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else None
    conn.execute("INSERT INTO activity_kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    return value


def boards(cfg: Any) -> list[tuple[str, str]]:
    a = _a(cfg)
    out = [("approvals", a["project"])] if a.get("project") else []
    if (a.get("warm_leads") or {}).get("project"):
        out.append(("warm", a["warm_leads"]["project"]))
    return out


def kind_of(to_section: str | None) -> str:
    """What a move INTO this column means on the house boards."""
    n = (to_section or "").strip().lower()
    if n.startswith("approved"):
        return "approved"
    if n.startswith("skip") or n == "closed":
        return "skipped"
    return "moved"


def engine_moves(since: datetime | None = None) -> tuple[list[dict[str, Any]], datetime | None]:
    """The engine's own moves from the move log, and when that log starts (None = no log yet)."""
    path = asana_mod.MOVE_LOG
    rows: list[dict[str, Any]] = []
    first: datetime | None = None
    if path is None or not path.exists():
        return rows, None
    for line in path.read_text().splitlines():
        try:
            r = json.loads(line)
            at = parse_iso(r["at"])
        except Exception:  # noqa: BLE001
            continue
        if at is None:
            continue
        first = first or at
        if since is None or at >= since - timedelta(minutes=10):
            rows.append({"t": r.get("t"), "s": r.get("s"), "at": at})
    return rows, first


def _mover(card: str, story: dict[str, Any], stories: list[dict[str, Any]], logged: list[dict[str, Any]], log_start: datetime | None) -> str:
    at = parse_iso(story.get("created_at"))
    if at is None:
        return "him"
    new_gid = (story.get("new_section") or {}).get("gid")
    for m in logged:
        if m["t"] == card and abs((m["at"] - at).total_seconds()) <= ENGINE_WINDOW_S and (not new_gid or not m["s"] or m["s"] == new_gid):
            return "engine"
    if log_start is None or at < log_start:      # before the log: the engine comments when it moves, he rarely does in the same seconds
        for s in stories:
            if (s.get("text") or "").startswith(BOT) and (s.get("type") == "comment" or s.get("resource_subtype") == "comment_added"):
                t = parse_iso(s.get("created_at"))
                if t and abs((t - at).total_seconds()) <= GUESS_WINDOW_S:
                    return "engine"
    return "him"


def track_moves(conn, cfg: Any, asana, now: datetime | None = None) -> dict[str, Any]:
    """Read the move history of every house card changed since the last look. Bounded per pass; the next pass goes on
    where this one stopped. Never raises."""
    now = now or now_utc()
    n: dict[str, Any] = {"cards": 0, "moves": 0, "left": 0}
    cap = int(_cfg(cfg).get("cards_per_pass", 100))
    backfill = now - timedelta(days=int(_cfg(cfg).get("backfill_days", 2)))
    logged, log_start = engine_moves(backfill)
    for board, project in boards(cfg):
        key = f"moves_seen:{project}"
        mark = _kv(conn, key) or iso(backfill)
        try:
            tasks = asana.project_tasks(project, completed_since=iso(backfill))
            names = {s.get("gid"): s.get("name") for s in asana.sections(project)} if hasattr(asana, "sections") else {}
        except Exception as e:  # noqa: BLE001
            log.warning("live board: listing %s failed: %s", board, e)
            n["error"] = str(e)[:200]
            continue
        todo = sorted((t for t in tasks if (t.get("modified_at") or "") > mark), key=lambda t: t.get("modified_at") or "")
        batch = todo[:cap]
        while len(batch) < len(todo) and todo[len(batch)].get("modified_at") == batch[-1].get("modified_at"):
            batch.append(todo[len(batch)])       # never split cards that share a timestamp across two passes
        n["left"] += len(todo) - len(batch)
        for t in batch:
            try:
                stories = asana.stories(t["gid"])
            except Exception as e:  # noqa: BLE001 — stop here; the next pass starts again from this card
                log.warning("live board: history of %s: %s", t["gid"], e)
                n["error"] = str(e)[:200]
                break
            for s in stories:
                if s.get("resource_subtype") != "section_changed" or (s.get("created_at") or "") < iso(backfill):
                    continue
                new = s.get("new_section") or {}
                proj = (new.get("project") or {}).get("gid")
                if proj and proj != project:
                    continue                      # a move on another board this card also sits on (1031, Claude Updates)
                if not proj and names and new.get("gid") and new["gid"] not in names:
                    continue
                gid = s.get("gid") or f"{t['gid']}:{s.get('created_at')}:{new.get('name')}"
                cur = conn.execute("INSERT OR IGNORE INTO card_moves(story_gid,card_gid,card_name,board,from_section,to_section,at,mover) "
                                   "VALUES(?,?,?,?,?,?,?,?)",
                                   (gid, t["gid"], t.get("name"), board, (s.get("old_section") or {}).get("name"), new.get("name"),
                                    iso(parse_iso(s["created_at"])), _mover(t["gid"], s, stories, logged, log_start)))
                n["moves"] += cur.rowcount
            n["cards"] += 1
            mark = t.get("modified_at") or mark
            _kv(conn, key, mark)
        conn.commit()
    return n


# ---------- the numbers ----------

def _hour(ts: str | None) -> tuple[str, int] | None:
    d = parse_iso(ts)
    if d is None:
        return None
    e = d.astimezone(ET)
    return e.strftime("%Y-%m-%d"), e.hour


def _is_offer(conn, row) -> bool:
    if (row["variant"] or "").startswith("offer") or (row["kind"] or "").startswith("offer") or row["in_log"]:
        return True
    try:
        from .contact_guard import is_offer
        return is_offer(row["body"] or "")
    except Exception:  # noqa: BLE001
        return False


METRICS = ("emails", "approved", "skipped", "offers", "worked", "replies")


def build(conn, cfg: Any, now: datetime | None = None, days: int | None = None) -> dict[str, Any]:
    now = now or now_utc()
    days = days or int(_cfg(cfg).get("days", 14))
    today = now.astimezone(ET).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    lo, hi = et_day_bounds(dates[0])[0], et_day_bounds(dates[-1])[1]
    day: dict[str, dict[str, Any]] = {d: {
        "date": d, "hours": [{"h": h, **{m: 0 for m in METRICS}} for h in range(24)],
        "totals": {**{m: 0 for m in METRICS}, "first_emails": 0, "follow_ups": 0, "approved_by_you": 0, "approved_by_engine": 0,
                   "skipped_by_you": 0, "skipped_by_engine": 0, "moves": 0, "deleted": 0, "agents_emailed": 0, "offer_dollars": 0},
        "_worked": set(), "_worked_h": [set() for _ in range(24)], "_agents": set()} for d in dates}
    feed: list[dict[str, Any]] = []

    def slot(ts):
        k = _hour(ts)
        return (day[k[0]], k[1]) if k and k[0] in day else None

    # emails out (house leads only: 1031 broker mail is another pipeline)
    for r in conn.execute(
            "SELECT o.id, o.kind, o.variant, o.body, o.sent_at, o.agent_id, o.to_address, a.name AS agent, f.id AS in_log, f.price AS price, "
            "f.street AS street FROM outreach o LEFT JOIN agents a ON a.id=o.agent_id LEFT JOIN offers f ON f.outreach_id=o.id "
            "WHERE o.status='sent' AND o.channel='email' AND o.sent_at>=? AND o.sent_at<? AND COALESCE(o.kind,'') NOT LIKE 'om\\_%' ESCAPE '\\' "
            "ORDER BY o.sent_at", (lo, hi)).fetchall():
        s = slot(r["sent_at"])
        if not s:
            continue
        d, h = s
        who = r["agent"] or r["to_address"] or "agent"
        offer = _is_offer(conn, r)
        first = (r["kind"] or "first_touch") in ("first_touch", "backup_touch")
        d["hours"][h]["emails"] += 1
        d["totals"]["emails"] += 1
        d["totals"]["first_emails" if first else "follow_ups"] += 1
        d["_agents"].add(r["agent_id"] or r["to_address"])
        if offer:
            d["hours"][h]["offers"] += 1
            d["totals"]["offers"] += 1
            d["totals"]["offer_dollars"] += r["price"] or 0
        feed.append({"at": r["sent_at"], "type": "offer" if offer else "email",
                     "text": (f"Offer{' $' + format(r['price'], ',') if r['price'] else ''} sent to {who}" if offer
                              else f"{'First email' if first else 'Follow-up / answer'} sent to {who}")})

    # column moves
    for r in conn.execute("SELECT * FROM card_moves WHERE at>=? AND at<? ORDER BY at", (lo, hi)).fetchall():
        s = slot(r["at"])
        if not s:
            continue
        d, h = s
        k, his = kind_of(r["to_section"]), r["mover"] == "him"
        if k in ("approved", "skipped"):
            d["hours"][h][k] += 1
            d["totals"][k] += 1
            d["totals"][f"{k}_by_{'you' if his else 'engine'}"] += 1
        if his:
            d["totals"]["moves"] += 1
            d["_worked"].add(r["card_gid"])
            d["_worked_h"][h].add(r["card_gid"])
        if his or k != "moved":
            feed.append({"at": r["at"], "type": k, "by": "you" if his else "engine",
                         "text": f"{r['card_name'] or 'card'}: {r['from_section'] or '?'} → {r['to_section'] or '?'}"})

    # cards he deleted (noticed at the next look, so the hour is when the engine saw it gone)
    try:
        gone = conn.execute("SELECT gid, name, section_name, gone_at FROM board_cards WHERE gone_how='deleted' AND gone_at>=? AND gone_at<?", (lo, hi)).fetchall()
    except Exception:  # noqa: BLE001
        gone = []
    for r in gone:
        s = slot(r["gone_at"])
        if s:
            d, h = s
            d["totals"]["deleted"] += 1
            d["_worked"].add(r["gid"])
            d["_worked_h"][h].add(r["gid"])
            feed.append({"at": r["gone_at"], "type": "skipped", "by": "you", "text": f"{r['name'] or 'card'}: deleted from {r['section_name'] or '?'}"})

    # replies in (bounces and auto-replies are not answers)
    try:
        from .conversations import NOT_AN_ANSWER
    except Exception:  # noqa: BLE001
        NOT_AN_ANSWER = ("BOUNCE",)
    for r in conn.execute("SELECT m.created_at, m.classification, a.name AS agent FROM messages m JOIN threads t ON t.id=m.thread_id "
                          "LEFT JOIN agents a ON a.id=t.agent_id WHERE m.direction='in' AND m.created_at>=? AND m.created_at<? ORDER BY m.created_at",
                          (lo, hi)).fetchall():
        s = slot(r["created_at"])
        if s and (r["classification"] or "") not in NOT_AN_ANSWER:
            s[0]["hours"][s[1]]["replies"] += 1
            s[0]["totals"]["replies"] += 1
            feed.append({"at": r["created_at"], "type": "reply", "text": f"Reply from {r['agent'] or 'agent'}"})

    out_days = []
    for d in day.values():
        for h in range(24):
            d["hours"][h]["worked"] = len(d["_worked_h"][h])
        d["totals"]["worked"] = len(d["_worked"])          # distinct leads in the day: a lead moved in two hours counts once
        d["totals"]["agents_emailed"] = len(d["_agents"])
        out_days.append({"date": d["date"], "totals": d["totals"], "hours": d["hours"]})
    try:
        cols = [{"name": r[0] or "?", "cards": r[1]} for r in conn.execute(
            "SELECT section_name, COUNT(*) FROM board_cards WHERE gone_at IS NULL GROUP BY section_name ORDER BY COUNT(*) DESC").fetchall()]
    except Exception:  # noqa: BLE001
        cols = []
    since = _kv(conn, "tracking_since")
    feed.sort(key=lambda e: e["at"] or "", reverse=True)
    return {"generated_at": iso(now), "today": today.isoformat(), "hour_now": now.astimezone(ET).hour, "timezone": "Eastern",
            "goal": int((cfg.get("report.end_of_day", {}) or {}).get("daily_goal", 25)), "tracking_since": since,
            "days": out_days, "feed": feed[:int(_cfg(cfg).get("feed", 80))], "columns": cols}


def _fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps({k: v for k, v in data.items() if k not in ("generated_at", "hour_now")},
                                   sort_keys=True, default=str).encode()).hexdigest()


def sync(conn, cfg: Any, asana=None, now: datetime | None = None, session=None, force: bool = False) -> dict[str, Any]:
    """Track the moves (when Asana is at hand), build the numbers, write reports/activity.json and upload it when something
    changed (or once an hour, so the page shows the engine is alive). Never raises into the caller."""
    res: dict[str, Any] = {"uploaded": False}
    if not _cfg(cfg).get("enabled", True):
        return {"skipped": "report.live_board.enabled is false"}
    try:
        now = now or now_utc()
        if not _kv(conn, "tracking_since"):
            _kv(conn, "tracking_since", iso(now))
        if asana is not None:
            res["tracked"] = track_moves(conn, cfg, asana, now)
        data = build(conn, cfg, now)
        path = cfg.path("reports") / "activity.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, default=str))
        t = data["days"][-1]["totals"]
        res["today"] = {k: t[k] for k in METRICS}
        token = cfg.secret("BLOB_READ_WRITE_TOKEN")
        if not token:
            res["skipped"] = "BLOB_READ_WRITE_TOKEN blank (dashboard not connected)"
            return res
        fp, hour = _fingerprint(data), now.strftime("%Y-%m-%dT%H")
        if not force and _kv(conn, "uploaded_fp") == fp and _kv(conn, "uploaded_hour") == hour:
            res["skipped"] = "nothing changed since the last upload"
            return res
        from .dashboard_sync import upload
        upload(data, token, session=session, pathname=BLOB_PATH)
        _kv(conn, "uploaded_fp", fp)
        _kv(conn, "uploaded_hour", hour)
        conn.commit()
        res["uploaded"] = True
    except Exception as e:  # noqa: BLE001 — the live board must never break a round
        log.warning("live board sync failed: %s", e)
        res["error"] = str(e)[:300]
    return res
