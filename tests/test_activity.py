"""The live board (Rodrigo, 2026-11-30): emails, approved, skipped, offers and leads worked on, per Eastern-time hour."""
import json
from datetime import datetime, timezone

from titan import activity, asana as asana_mod
from titan.offers import sync_offers

PROJECT = "1219847112999805"
FRESH, SKIP, NEEDS_ME, APPROVED = "1219847260413153", "1219846985445292", "nm1", "1219847113107056"
NAMES = {FRESH: "Fresh Leads", SKIP: "Skip", NEEDS_ME: "Needs Me", APPROVED: "Approved"}
NOW = datetime(2026, 11, 30, 20, 30, tzinfo=timezone.utc)     # 3:30pm ET
T = "2026-11-30T{}:00.000Z"


class FakeAsana:
    def __init__(self):
        self.cards, self.history, self.n, self.reads = {}, {}, 0, 0

    def add(self, gid, name, modified):
        self.cards[gid] = {"gid": gid, "name": name, "modified_at": modified, "sec": FRESH}

    def moved(self, gid, to, at, project=PROJECT):
        self.n += 1
        self.history.setdefault(gid, []).append({"gid": f"s{self.n}", "resource_subtype": "section_changed", "created_at": at,
            "old_section": {"gid": self.cards[gid]["sec"], "name": NAMES.get(self.cards[gid]["sec"], "X")},
            "new_section": {"gid": to, "name": NAMES.get(to, "X"), "project": {"gid": project}}})
        self.cards[gid]["sec"] = to

    def said(self, gid, text, at):
        self.history.setdefault(gid, []).append({"gid": f"c{at}", "type": "comment", "resource_subtype": "comment_added", "text": text, "created_at": at})

    def project_tasks(self, project, completed_since="now"):
        return [dict(c) for c in self.cards.values()] if project == PROJECT else []

    def sections(self, project):
        return [{"gid": g, "name": n} for g, n in NAMES.items()] if project == PROJECT else []

    def stories(self, gid):
        self.reads += 1
        return self.history.get(gid, [])


def _sent(conn, at, kind="first_touch", body="Hey Ana,\n\nCharles with Titan Realty Investments.", variant=None, agent=1):
    conn.execute("INSERT OR IGNORE INTO agents(id,name,name_key,brokerage_key,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                 (agent, f"Agent {agent}", f"agent {agent}", "b", at, at))
    conn.execute("INSERT INTO outreach(agent_id,property_ids,channel,kind,status,subject,body,variant,to_address,run_date,created_at,sent_at) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (agent, "[]", "email", kind, "sent", "s", body, variant, "a@x.com", "2026-11-30", at, at))


def test_hourly_numbers_and_who_moved(conn, cfg, tmp_path, monkeypatch):
    log = tmp_path / "engine_moves.jsonl"
    monkeypatch.setattr(asana_mod, "MOVE_LOG", log)
    a = FakeAsana()
    for g in ("c1", "c2", "c3", "c4", "c5"):
        a.add(g, f"Agent · {g}", T.format("19:00"))
    a.moved("c1", APPROVED, T.format("14:05"))                 # 9am ET: his drag
    a.moved("c2", SKIP, T.format("14:20"))                     # 9am ET: his skip
    a.moved("c3", NEEDS_ME, T.format("15:10"))                 # 10am ET: worked, neither approved nor skipped
    a.moved("c3", APPROVED, T.format("18:40"))                 # 1pm ET: same lead again
    a.moved("c4", SKIP, T.format("15:30"))                     # 10am ET: the engine's clean-up (in the move log)
    log.write_text(json.dumps({"t": "c4", "s": SKIP, "at": "2026-11-30T15:30:20Z"}) + "\n")
    a.moved("c5", "other1", T.format("15:45"), project="999")  # a move on another board: not ours
    _sent(conn, "2026-11-30T14:10:00Z")
    _sent(conn, "2026-11-30T14:50:00Z", kind="reply:manual", agent=2)
    _sent(conn, "2026-11-30T18:45:00Z", kind="reply:manual", agent=3,
          body="Hey Bo,\n\nOur offer:\n• $260,000, cash\n• As is")
    _sent(conn, "2026-11-30T18:50:00Z", kind="om_request", agent=4)   # 1031 broker mail: another pipeline
    conn.commit()

    r = activity.track_moves(conn, cfg, a, NOW)
    assert r["moves"] == 5 and r["cards"] == 5
    assert activity.track_moves(conn, cfg, a, NOW)["cards"] == 0      # nothing changed since: no history read twice
    d = activity.build(conn, cfg, NOW)
    assert d["today"] == "2026-11-30" and d["hour_now"] == 15 and len(d["days"]) == 14
    today = d["days"][-1]
    t, hr = today["totals"], today["hours"]
    assert (t["emails"], t["first_emails"], t["follow_ups"], t["offers"], t["agents_emailed"]) == (3, 1, 2, 1, 3)
    assert (t["approved"], t["approved_by_you"], t["skipped"], t["skipped_by_you"], t["skipped_by_engine"]) == (2, 2, 2, 1, 1)
    assert t["worked"] == 3 and t["moves"] == 4                       # c1, c2, c3 (c3 once); the engine's c4 is not his work
    assert (hr[9]["emails"], hr[9]["approved"], hr[9]["skipped"], hr[9]["worked"]) == (2, 1, 1, 2)
    assert (hr[10]["skipped"], hr[10]["worked"]) == (1, 1)
    assert (hr[13]["approved"], hr[13]["offers"], hr[13]["emails"], hr[13]["worked"]) == (1, 1, 1, 1)
    assert any(e["type"] == "skipped" and e["by"] == "engine" for e in d["feed"])
    assert "a@x.com" not in json.dumps(d)


def test_before_the_move_log_an_engine_comment_marks_the_engines_move(conn, cfg, monkeypatch):
    monkeypatch.setattr(asana_mod, "MOVE_LOG", None)
    a = FakeAsana()
    a.add("c1", "Agent · c1", T.format("19:00"))
    a.moved("c1", SKIP, T.format("15:30"))
    a.said("c1", "🤖 Board clean-up: the house went pending.", "2026-11-30T15:30:04.000Z")
    activity.track_moves(conn, cfg, a, NOW)
    t = activity.build(conn, cfg, NOW)["days"][-1]["totals"]
    assert (t["skipped"], t["skipped_by_engine"], t["worked"]) == (1, 1, 0)


def test_sync_uploads_only_when_a_number_changed(conn, cfg, tmp_path, monkeypatch):
    cfg["paths"]["reports"] = str(tmp_path)
    cfg.secrets["BLOB_READ_WRITE_TOKEN"] = "t"
    puts = []
    monkeypatch.setattr("titan.dashboard_sync.upload", lambda data, token, session=None, pathname=None: puts.append(pathname) or {})
    assert activity.sync(conn, cfg, None, NOW)["uploaded"] is True
    assert activity.sync(conn, cfg, None, NOW).get("skipped")
    _sent(conn, "2026-11-30T14:10:00Z")
    assert activity.sync(conn, cfg, None, NOW)["uploaded"] is True
    assert puts == ["titan/activity.json"] * 2


def test_offer_on_a_first_email_card_reaches_the_offer_log(conn, cfg):
    conn.execute("INSERT INTO properties(id,address_key,source_id,street,city,county,zip,list_price,first_seen,last_seen) "
                 "VALUES(1,'t','1','1 Oak St','Miami','Miami-Dade','33101',395000,'x','x')")
    _sent(conn, "2026-11-30T14:10:00Z", variant="offer:verdict", body="Our offer:\n• $260,000, cash")
    conn.execute("UPDATE outreach SET property_ids='[1]'")
    assert sync_offers(conn, cfg) == 1
