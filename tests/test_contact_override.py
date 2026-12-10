"""Rodrigo, 2026-12-10 (Michael Fernandez): "override do not contact" on the card lifts the stop, nothing is sent."""
import sqlite3

from titan import contact_override as co, db


def _conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.init(c) if hasattr(db, "init") else None
    c.execute("CREATE TABLE IF NOT EXISTS do_not_contact (id INTEGER PRIMARY KEY, agent_id INTEGER, phone TEXT, email TEXT, reason TEXT, created_at TEXT NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS threads (id INTEGER PRIMARY KEY, agent_id INTEGER, state TEXT, updated_at TEXT)")
    return c


def test_reads_his_words():
    for yes in ["override do not contact, I talked to him on the phone", "Remove him from do not contact", "take him off DNC",
                "lift the stop on this one", "this lead is in do not contact, I need us to override this command"]:
        assert co.asks_override(yes), yes
    for no in ["do not contact him", "offer 490k", "stop", "don't send this"]:
        assert not co.asks_override(no), no


def test_lift_removes_dnc_and_reopens(tmp_path, monkeypatch):
    monkeypatch.setattr(co, "OVERRIDES_FILE", tmp_path / "o.json")
    c = _conn()
    db.add_dnc(c, 7, "786", "Mike@x.com", "STOP via email")
    c.execute("INSERT INTO threads(agent_id,state) VALUES(7,'STOPPED')")
    assert db.is_dnc(c, agent_id=7)
    assert co.lift(c, 7, "mike@x.com", "786", "g1", "override do not contact") == 1
    assert not db.is_dnc(c, agent_id=7, email="mike@x.com")
    assert c.execute("SELECT state FROM threads").fetchone()[0] == "OPEN"
    assert co.overridden_at("MIKE@x.com")


def test_send_guard_honors_override_but_not_a_new_stop(tmp_path, monkeypatch):
    from titan.outreach.gmail_client import _after
    from titan.contact_guard import told_us_to_stop
    monkeypatch.setattr(co, "OVERRIDES_FILE", tmp_path / "o.json")
    co.record("mike@x.com")
    lifted = co.overridden_at("mike@x.com")
    old = {"from": "mike@x.com", "body": "Please stop emailing me.", "internal_ts": 1000}
    new = {"from": "mike@x.com", "body": "Stop emailing me, I said.", "internal_ts": 4_000_000_000}
    assert told_us_to_stop([old], "titanrealtyinvestments.com")
    assert told_us_to_stop([m for m in [old] if _after(m, lifted)], "titanrealtyinvestments.com") is None
    assert told_us_to_stop([m for m in [old, new] if _after(m, lifted)], "titanrealtyinvestments.com")
