"""A lead with an offer out goes to "Offer out" on Titan MLS Warm Leads (Rodrigo, 2026-12-03)."""
import json

from tests.test_approvals import FakeAsana, _cards

from titan import offer_out
from titan.util import iso
from titan.warm_leads import WarmBoard


class Board(FakeAsana):
    def __init__(self, base):
        super().__init__()
        self.__dict__.update(base.__dict__)
        self.removed, self.changed = [], []

    def remove_project(self, task, project): self.removed.append((task, str(project)))
    def changed_tasks(self, project, since): return [dict(t) for t in self.changed]


def _setup(loaded, cfg, tmp_path, monkeypatch):
    asana, _ = _cards(loaded, cfg, tmp_path, monkeypatch)
    gid, pids, aid, oid = loaded.execute(
        "SELECT asana_task_id, property_ids, agent_id, id FROM outreach WHERE asana_task_id<>'' ORDER BY id LIMIT 1").fetchone()
    return Board(asana), gid, json.loads(pids)[0], aid, oid


def test_engine_offer_moves_the_card_once_and_off_the_mls_board(loaded, cfg, tmp_path, monkeypatch):
    b, gid, pid, aid, oid = _setup(loaded, cfg, tmp_path, monkeypatch)
    a = cfg["outreach"]["asana"]
    b.task = lambda task, fields="": {**b.tasks[task], "memberships": [{"section": {"gid": b.where[task]}, "project": {"gid": str(a["project"])}}]}
    loaded.execute("INSERT INTO offers(property_id, agent_id, outreach_id, price, status, sent_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                   (pid, aid, oid, 250000, "SENT", iso(), iso()))
    assert offer_out.work(loaded, cfg, b)["moved"] == 1
    assert b.where[gid] == a["warm_leads"]["offer_out"] and b.removed == [(gid, str(a["project"]))]
    assert "Offer out ($250,000)" in b.stories[gid][-1]
    b.where[gid] = a["warm_leads"]["needs_me"]                  # he drags it back: this step never moves it again
    assert offer_out.work(loaded, cfg, b)["moved"] == 0 and b.where[gid] == a["warm_leads"]["needs_me"]


def test_a_card_in_skip_or_an_offer_the_agent_answered_stays(loaded, cfg, tmp_path, monkeypatch):
    b, gid, pid, aid, oid = _setup(loaded, cfg, tmp_path, monkeypatch)
    a = cfg["outreach"]["asana"]
    loaded.execute("INSERT INTO offers(property_id, agent_id, outreach_id, price, status, sent_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                   (pid, aid, oid, 250000, "SENT", iso(), iso()))
    monkeypatch.setattr("titan.conversations.where_we_stand", lambda conn, agent, pending=False: {"kind": "NEEDS YOU"})
    out = offer_out.work(loaded, cfg, b)
    assert out["moved"] == 0 and out["waiting_on_him"] == 1     # the agent wrote back: his move first, retried next round
    monkeypatch.setattr("titan.conversations.where_we_stand", lambda conn, agent, pending=False: {"kind": "WAITING"})
    b.task = lambda task, fields="": {**b.tasks[task], "memberships": [{"section": {"gid": str(a["skip"])}, "project": {"gid": str(a["project"])}}]}
    assert offer_out.work(loaded, cfg, b)["moved"] == 0 and b.removed == []


def test_offer_sent_yes_on_the_card_moves_it_and_it_stays_until_the_agent_writes(loaded, cfg, tmp_path, monkeypatch):
    b, gid, pid, aid, oid = _setup(loaded, cfg, tmp_path, monkeypatch)
    a = cfg["outreach"]["asana"]
    w = a["warm_leads"]
    card = {"gid": gid, "memberships": [{"section": {"gid": b.where[gid]}, "project": {"gid": str(a["project"])}}],
            "custom_fields": [{"name": "Offer sent?", "enum_value": {"name": "No"}}]}
    b.changed = [card]
    assert offer_out.work(loaded, cfg, b)["moved"] == 0         # No is not an offer
    card["custom_fields"] = [{"name": "Offer sent · 2nd house?", "enum_value": {"name": "Yes"}}]
    assert offer_out.work(loaded, cfg, b)["moved"] == 1 and b.where[gid] == w["offer_out"]
    assert "You marked Offer sent" in b.stories[gid][-1]
    wb = WarmBoard(b, cfg, "nm", "nr", "sent", "answered")
    wb.here[gid] = w["offer_out"]
    assert offer_out.holds(loaded, wb, gid, "2026-11-01T10:00:00Z")           # the agent's last words are older: stays
    assert not offer_out.holds(loaded, wb, gid, "2099-01-01T10:00:00Z")       # the agent wrote after: Needs Me
    assert not offer_out.holds(loaded, wb, "other", None)
