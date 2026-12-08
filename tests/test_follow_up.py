import re
"""Rodrigo, 2026-11-02: a "Good morning" second email to every agent who never answered the first one."""
from datetime import datetime, timedelta, timezone

from titan.approvals import parse_card, send_approved
from titan.follow_up import candidates, post_follow_ups, validate_follow_up, write_follow_up
from titan.outreach.compose import signature
from titan.outreach.send import log_message
from titan.util import iso
from tests.test_approvals import SAT_10AM_ET, FakeGmail, _cards, _sections


def _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=5):
    asana, _ = _cards(loaded, cfg, tmp_path, monkeypatch)
    s = _sections(cfg)
    for gid in list(asana.tasks):
        asana.move(gid, s["approved"])
    cfg.raw["outreach"]["asana"]["per_tick"] = 50
    cfg.raw["outreach"]["daily_email_cap"] = 50
    send_approved(loaded, cfg, asana, FakeGmail(), now=SAT_10AM_ET)
    old = iso(datetime.now(timezone.utc) - timedelta(days=days_ago))
    loaded.execute("UPDATE outreach SET sent_at=? WHERE status='sent'", (old,))
    return asana, s


def test_only_unanswered_first_emails_get_a_follow_up_and_only_once(loaded, cfg, tmp_path, monkeypatch):
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch)
    rows = loaded.execute("SELECT id, agent_id FROM outreach WHERE status='sent'").fetchall()
    assert len(rows) >= 2
    answered, bounced = rows[0], rows[1]
    tid = loaded.execute("SELECT id FROM threads WHERE agent_id=?", (answered["agent_id"],)).fetchone()[0]
    log_message(loaded, tid, "in", "Roof is 2015, seller is flexible.", external_id="in-1", classification="INTERESTED")
    loaded.execute("UPDATE agents SET email_confidence='bounced' WHERE id=?", (bounced["agent_id"],))
    cands = candidates(loaded, cfg, asana)
    ids = {c["outreach"]["id"] for c in cands}
    assert answered["id"] not in ids and bounced["id"] not in ids and len(ids) == len(rows) - 2
    out = post_follow_ups(loaded, cfg, asana, None)
    assert out["posted"] == len(ids)
    from titan.answers import pending
    cards = [t for t in asana.tasks.values() if parse_card(t["notes"]) and pending(loaded, parse_card(t["notes"])["outreach_id"])]
    assert len(cards) == len(ids) and all(asana.where[t["gid"]] == asana.ensure_section(None, "Needs Me") for t in cards)
    assert not any(parse_card(t["notes"])["reply_to"] for t in asana.tasks.values() if parse_card(t["notes"]))   # on the lead card, no second card
    body = parse_card(cards[0]["notes"])["body"]
    assert body.startswith("Good morning ") and "\n\n" in body and "Titan Realty Investments" in body
    assert "FOLLOW-UP" in cards[0]["notes"] and "NEXT EMAIL" in cards[0]["notes"] and "Drag this card to Approved" in cards[0]["notes"]
    assert post_follow_ups(loaded, cfg, asana, None)["posted"] == 0          # never twice
    # approved → sent in the same thread, and the follow-up counts as an outbound so a third email isn't drafted
    asana.move(cards[0]["gid"], s["approved"])
    gm = FakeGmail()
    assert send_approved(loaded, cfg, asana, gm, now=SAT_10AM_ET)["sent"] == 1
    assert gm.sent[0][1].startswith("Re: ") and gm.sent[0][2] == body
    loaded.execute("DELETE FROM follow_ups")
    assert all(c["outreach"]["id"] != parse_card(cards[0]["notes"])["outreach_id"] for c in candidates(loaded, cfg, asana))


def test_too_fresh_waits_and_parked_leads_are_skipped(loaded, cfg, tmp_path, monkeypatch):
    asana, _ = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=1)
    assert candidates(loaded, cfg, asana) == []                       # after_days is 3
    assert candidates(loaded, cfg, asana, after_days=0)
    aid = loaded.execute("SELECT agent_id FROM outreach WHERE status='sent' LIMIT 1").fetchone()[0]
    loaded.execute("INSERT INTO lead_notes(agent_id, text, created_at) VALUES(?,?,?)", (aid, "too fresh, wait 45 days before contacting them", iso()))
    assert aid not in {c["agent"]["id"] for c in candidates(loaded, cfg, asana, after_days=0)}


def test_approve_flag_puts_cards_in_approved(loaded, cfg, tmp_path, monkeypatch):
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch)
    out = post_follow_ups(loaded, cfg, asana, None, approve=True, limit=2)
    assert out["posted"] == 2 and all(asana.where[c["card"]] == s["approved"] for c in out["cards"])


def test_validator_and_claude_path(cfg):
    props = [{"street": "671 SW 10th St", "city": "Florida City", "photos_count": 19}]
    sig = signature(cfg)
    good = "Good morning Veronica,\n\nCharles with Titan Realty Investments. I sent you an email a while back about SW 10th St and I'm following up.\n\nIs the seller still open to a conversation on it?\n\n" + sig
    assert validate_follow_up(good, props) == []
    # Rodrigo, 2026-12-08 (James Miller): never state or ask what we can verify ourselves
    assert validate_follow_up(good.replace("following up.", "following up. I see it's still active."), props)
    assert validate_follow_up(good.replace("Is the seller still open to a conversation on it?", "Is the house still available?"), props)
    assert validate_follow_up("Hey Veronica,\n\nJust following up on SW 10th St. We could do $200k.\n\n" + sig, props)
    assert validate_follow_up(good.replace("open to a conversation on it", "flexible, and how much work does it need"), props)

    class LLM:
        available = True
        def structured(self, *a, **k): return {"body": good}
    body, source = write_follow_up(LLM(), cfg, {"name": "Veronica Zavaleta"}, props, "first email")
    assert source == "claude" and body == good

    class Bad(LLM):
        def structured(self, *a, **k): return {"body": "Hey,\n\nJust bumping this. $300k?\n\n" + sig}
    body, source = write_follow_up(Bad(), cfg, {"name": "Veronica Zavaleta"}, props, "first email", seed=1)
    assert source == "template" and body.startswith("Good morning Veronica,") and validate_follow_up(body, props) == []


def test_needs_revision_without_a_comment_goes_straight_back_to_needs_me(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-11-02: Needs Revision holds only cards he commented on; a bare drag returns to Needs Me at the next round."""
    from titan.approvals import sync_feedback
    asana, _ = _cards(loaded, cfg, tmp_path, monkeypatch)
    gid = next(iter(asana.tasks))
    before = parse_card(asana.tasks[gid]["notes"])["body"]
    asana.move(gid, asana.ensure_section(None, "Needs Revision"))
    out = sync_feedback(loaded, cfg, asana, None)
    assert out.get("back_to_needs_me") == 1 and asana.where[gid] == asana.ensure_section(None, "Needs Me")
    assert parse_card(asana.tasks[gid]["notes"])["body"] == before        # text untouched
    # a commented card that could not be rewritten yet stays in Needs Revision
    asana.move(gid, asana.ensure_section(None, "Needs Revision")); asana.stories[gid].append("mention the pool")
    sync_feedback(loaded, cfg, asana, None)
    assert asana.where[gid] == asana.ensure_section(None, "Needs Revision")


def _age_sends(loaded, days):
    loaded.execute("UPDATE outreach SET sent_at=? WHERE status='sent' AND kind!='first_touch'",
                   (iso(datetime.now(timezone.utc) - timedelta(days=days)),))


def test_sequence_three_steps_spaced_then_stops(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-11-16: 3 to 4 emails inside ~15 days to anybody who doesn't answer, then stop."""
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=20)
    oid = loaded.execute("SELECT id FROM outreach WHERE status='sent' ORDER BY id LIMIT 1").fetchone()[0]
    bodies = []
    for step in (1, 2, 3):
        due = {c["outreach"]["id"]: c["step"] for c in candidates(loaded, cfg, asana)}
        assert due.get(oid) == step
        out = post_follow_ups(loaded, cfg, asana, None, approve=True)
        assert out["by_step"].get(step)
        card = next(c["card"] for c in out["cards"] if parse_card(asana.tasks[c["card"]]["notes"])["outreach_id"] == oid)
        assert asana.where[card] == s["approved"]
        gm = FakeGmail()
        send_approved(loaded, cfg, asana, gm, now=SAT_10AM_ET)
        bodies.append(next(b for _, _, b, *_ in gm.sent if True))
        assert oid not in {c["outreach"]["id"] for c in candidates(loaded, cfg, asana)}   # not again the same day
        _age_sends(loaded, 7)
    assert oid not in {c["outreach"]["id"] for c in candidates(loaded, cfg, asana)}       # three follow-ups, then done
    assert len(set(bodies)) == 3 and "last note" in bodies[2]
    assert "a while back" in bodies[0] and not any("last week" in b or "weeks ago" in b for b in bodies)   # never says when


def test_sequence_stops_on_answer_and_for_houses_no_longer_for_sale(loaded, cfg, tmp_path, monkeypatch):
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=10)
    rows = loaded.execute("SELECT id, agent_id, property_ids FROM outreach WHERE status='sent' ORDER BY id").fetchall()
    assert len(rows) >= 2
    import json as _j
    pend, gone = rows[0], rows[1]
    states = {}
    for pid in _j.loads(pend["property_ids"]):
        states[pid] = "pending"
    for pid in _j.loads(gone["property_ids"]):
        states[pid] = "sold"
    out = post_follow_ups(loaded, cfg, asana, None, approve=True, lookup=lambda p: states.get(p["id"], "active"))
    assert out["pending"] == 1 and out["gone"] == 1
    assert loaded.execute("SELECT COUNT(*) FROM backup_leads").fetchone()[0] >= 1
    sold_pid = _j.loads(gone["property_ids"])[0]
    assert loaded.execute("SELECT lead_status FROM properties WHERE id=?", (sold_pid,)).fetchone()[0] == "EXCLUDED"
    ids = {c["outreach"]["id"] for c in candidates(loaded, cfg, asana)}
    assert pend["id"] not in ids and gone["id"] not in ids


def test_unclear_status_sends_nothing(loaded, cfg, tmp_path, monkeypatch):
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=10)
    out = post_follow_ups(loaded, cfg, asana, None, approve=True, lookup=lambda p: None)
    assert out["posted"] == 0 and out["unknown"] >= 2


def test_second_reader_hold_keeps_it_in_needs_me(loaded, cfg, tmp_path, monkeypatch):
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=5)
    cfg.raw["outreach"].setdefault("second_read", {})["enabled"] = True
    sig = signature(cfg)

    class LLM:
        available = True
        def structured(self, purpose, *a, **k):
            if purpose == "second_read":
                return {"verdict": "HOLD", "problems": ["x"], "fix": "", "why": "test hold"}
            return {"body": "Good morning Ann,\n\nCharles with Titan Realty Investments. I sent you an email a while back about your listing "
                            "and wanted to check back.\n\nIs the seller still open to a conversation on it?\n\n" + sig}
    out = post_follow_ups(loaded, cfg, asana, LLM(), approve=True, limit=1)
    assert out["posted"] == 1 and out["needs_me"] == 1 and asana.where[out["cards"][0]["card"]] == asana.ensure_section(None, "Needs Me")


def test_step_templates_pass_the_rules(cfg):
    from titan.follow_up import SEQ_TEMPLATES
    props = [{"street": "671 SW 10th St", "city": "Florida City", "photos_count": 19}]
    for step in (1, 2, 3):
        body, src = write_follow_up(None, cfg, {"name": "Veronica Zavaleta"}, props, "first", step=step, sent_at=iso())
        assert src == "template" and validate_follow_up(body, props) == [], (step, body, validate_follow_up(body, props))
    assert SEQ_TEMPLATES[3][0].count("?") == 1


def test_blast_held_on_its_own_switch(conn, cfg):
    from titan.commercial.blast import send_queue
    cfg.raw.setdefault("commercial", {}).setdefault("outreach", {})["blast_paused"] = True
    assert send_queue(conn, cfg, FakeGmail(), room=10)["sent"] == 0


def test_follow_up_never_says_when_and_stop_doing_is_a_rewrite():
    """Rodrigo, 2026-11-30 (Derrick Grant): no date / 'last week' in a follow-up; 'stop doing X ... remake the email' is a rewrite, not a hold."""
    from titan import approvals, comment_router as cr
    from titan.follow_up import WHEN_RE, when_phrase
    assert when_phrase("2026-11-19T22:51:00Z") == "a while back"
    for bad in ("My first email went out last week, on 2026-11-19.", "I emailed you the other day", "I wrote you a few weeks ago",
                "I emailed on Thursday", "I emailed you Nov 19"):
        assert WHEN_RE.search(bad), bad
    assert not WHEN_RE.search("I sent you an email a while back about 11041 SW 166th Ter and I'm following up. I see it's still active.")
    t = ("Hey what what we need to stop doing is uh mentioning uh when our first email was sent out and uh just send a follow-up like "
         "hey we sent you an email a while back so remake the email and show it to me")
    assert cr.classify([t]) == {"rewrite"} and not approvals.HOLD_WORDS_RE.search(t)
    assert approvals.HOLD_WORDS_RE.search("stop") and approvals.HOLD_WORDS_RE.search("stop, don't send this")


def test_claude_reads_the_comment_before_the_keywords(cfg):
    """Rodrigo, 2026-11-30: his comment is read in full by Claude; the keyword sort is only the backup."""
    from titan import comment_router as cr

    class LLM:
        available = True
        def __init__(self, out): self.out, self.calls = out, 0
        def structured(self, purpose, *a, **k):
            assert purpose == "comment_read"
            self.calls += 1
            return self.out
    base = {"change_email": False, "question": False, "numbers": False, "call": False, "double_check": False, "hold": False, "read_as": "You want X."}
    cr._reads.clear()
    # a voice note with "stop" and "send" in it: a rewrite he wants to SEE, never a hold and never a send
    llm = LLM({**base, "send": "no", "change_email": True})
    rd = cr.read(llm, cfg, ["what we need to stop doing is mentioning the date, just send a follow-up like hey, remake it and show it to me"])
    assert rd["want"] == {"rewrite"} and rd["no_send"] and rd["change"] and "You want X." in cr.understood(rd)
    cr.read(llm, cfg, ["what we need to stop doing is mentioning the date, just send a follow-up like hey, remake it and show it to me"])
    assert llm.calls == 1                                                    # one reading per comment per round
    assert cr.read(LLM({**base, "send": "after_rewrite", "change_email": True}), cfg, ["ask about the roof and send it"])["want"] == {"rewrite", "send_after"}
    # guards the model cannot talk past: a price never goes straight out, "don't send" never sends
    assert cr.read(LLM({**base, "send": "after_rewrite", "change_email": True}), cfg, ["tell him 250k works and send it"])["want"] == {"rewrite"}
    assert cr.read(LLM({**base, "send": "as_written"}), cfg, ["this reads fine but don't send it until I call him"])["want"] == {"hold"}
    assert cr.read(LLM({**base, "send": "as_written"}), cfg, ["yeah that one is fine with me, let it go out"])["want"] == {"send"}
    assert cr.read(LLM({**base, "send": "not_said", "question": True}), cfg, ["what did we send this guy last time"])["want"] == {"hold"}
    assert cr.read(LLM({**base, "send": "not_said", "numbers": True}), cfg, ["where do we need to be on this one"])["want"] == {"numbers"}
    # no reading → keywords: a bare go-ahead, an unusable answer, Claude unreachable
    assert cr.read(LLM({**base, "send": "no"}), cfg, ["send it"]) is None
    assert cr.read(LLM({"body": "x"}), cfg, ["make it shorter please"]) is None
    assert cr.read(None, cfg, ["make it shorter please"]) is None


def test_second_read_objections_are_one_per_line():
    from titan import second_read
    line = second_read.line({"verdict": "FIX", "rounds": 2, "problems": ["first thing " * 40, "second thing"]})
    assert "still objects after 2 rewrites:" in line and "\n   1. first thing" in line and "\n   2. second thing" in line and "…" in line


def test_a_dictated_email_after_an_earlier_pending_comment_is_still_the_email():
    from titan.answers import dictation
    d = dictation(["what we need to stop doing is mentioning the date so remake the email and show it to me",
                   "Answer with: Good morning Derrick,\n\nI sent you an email a while back and I'm following up. Is the house vacant right now?"])
    assert d and d[0].startswith("Good morning Derrick") and "stop doing" not in d[0]


def test_next_email_header_on_the_card_is_a_short_list():
    """Rodrigo, 2026-11-30: the NEXT EMAIL at the top of the description is a headline + short list, and still parses."""
    from titan.approvals import parse_card
    from titan.conversations import lead_card_html, note_lines, plain_from_html
    old = ("FOLLOW-UP 2 of 3 · the first email went out 2026-11-16 and Eddy never answered. Written by Charles (Claude). "
           "⚖️ Second read still objects after 2 rewrites: says last week Drag to Approved to send it.")
    assert note_lines(old)[1].startswith("⚖️ Second read") and "Drag to Approved" not in " ".join(note_lines(old))
    html = lead_card_html(None, "To: a@b.com\nSubject: Q\n-----EMAIL-----\nHey D,\n\nfirst\n-----END EMAIL-----\n(outreach #7)", "",
                          {"to": "a@b.com", "subject": "Re: Q", "body": "Good morning D,\n\nnew", "note": "FOLLOW-UP 2 of 3 to D\n• Why: x\n   1. y"},
                          {"id": 7, "body": "Hey D,\n\nfirst", "status": "sent"})
    assert "<strong>NEXT EMAIL · NOT SENT YET · waiting on you</strong>" in html and "<li>Why: x</li>" in html and "<li>↳ 1. y</li>" in html
    card = parse_card(plain_from_html(html))
    assert card["subject"] == "Re: Q" and card["body"].startswith("Good morning D") and card["outreach_id"] == 7


def test_cards_already_on_the_board_are_redrawn_once_in_the_new_layout(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-11-30: "apply this to all of the active cards that are on right now"."""
    from titan.answers import pending, refresh_layout
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch)
    post_follow_ups(loaded, cfg, asana, None)
    cards = [t for t in asana.tasks.values() if parse_card(t["notes"]) and pending(loaded, parse_card(t["notes"])["outreach_id"])]
    assert cards
    old_note = "FOLLOW-UP 2 of 3 · the first email went out 2026-11-16 and Eddy never answered. ⚖️ Second read still objects: x Drag to Approved to send it."
    oid = parse_card(cards[0]["notes"])["outreach_id"]
    loaded.execute("UPDATE outreach SET answer_note=? WHERE id=?", (old_note, oid))
    edited = cards[0]["notes"].replace("Good morning", "Good afternoon", 1)       # his hand edit on the card
    asana.tasks[cards[0]["gid"]]["notes"] = edited
    where, stories = dict(asana.where), {g: list(v) for g, v in asana.stories.items()}
    out = refresh_layout(loaded, cfg, asana)
    assert out["redrawn"] == len(cards) and out["failed"] == 0
    notes = asana.tasks[cards[0]["gid"]]["notes"]
    assert "NEXT EMAIL · NOT SENT YET · waiting on you" in notes and "Drag to Approved to send it." not in notes
    assert parse_card(notes)["body"].startswith("Good afternoon") and parse_card(notes)["outreach_id"] == oid
    assert asana.where == where and {g: list(v) for g, v in asana.stories.items()} == stories      # nothing moved, no comment
    assert refresh_layout(loaded, cfg, asana)["redrawn"] == 0                                        # once per card


def test_old_email_pictures_and_old_draft_notices_are_removed(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-11-30: one picture per card (the current email), and only the newest notice about a drafted email."""
    from titan.asana import BOT
    from titan.tidy import prune_pictures, slim_cards, superseded

    class A:
        def __init__(self):
            self.files = [{"gid": "1", "name": "email_218.png", "created_at": "2026-10-29"}, {"gid": "2", "name": "email_218_v2.png", "created_at": "2026-11-19"},
                          {"gid": "3", "name": "email_218_v102.png", "created_at": "2026-11-30"}, {"gid": "4", "name": "roof estimate.png", "created_at": "2026-11-01"},
                          {"gid": "5", "name": "contract.pdf", "created_at": "2026-11-02"}]
        def attachments(self, task): return list(self.files)
        def delete_attachment(self, gid): self.files = [f for f in self.files if f["gid"] != gid]
    a = A()
    assert prune_pictures(a, "t") == 2 and [f["gid"] for f in a.files] == ["3", "4", "5"]      # his own files never touched
    assert prune_pictures(a, "t") == 0
    cm = [{"gid": "a", "text": f"{BOT} NEXT EMAIL is on this card · old"}, {"gid": "b", "text": "make it shorter"},
          {"gid": "c", "text": f"{BOT} 📤 Sent to x@y.com"}, {"gid": "d", "text": f"{BOT} NEXT EMAIL is on this card · new"},
          {"gid": "e", "text": f"{BOT} 💬 answer"}]
    assert [c["gid"] for c in superseded(cm)] == ["a"]                                          # his comment, 📤 and the newest stay
    _sent(loaded, cfg, tmp_path, monkeypatch)
    cards = loaded.execute("SELECT COUNT(DISTINCT asana_task_id) FROM outreach WHERE asana_task_id IS NOT NULL").fetchone()[0]
    b = A()
    out = slim_cards(loaded, cfg, b)
    assert out["cards"] == cards and out["pictures_removed"] == 2 and slim_cards(loaded, cfg, b)["cards"] == 0     # once per card


def test_audit_says_why_each_sent_email_is_or_is_not_getting_a_follow_up(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-11-30: "verify that we are sending follow ups to everyone we sent emails to if their properties are still active"."""
    from titan.answers import clear
    from titan.follow_up import audit
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch, days_ago=10)
    rows = loaded.execute("SELECT id, agent_id FROM outreach WHERE status='sent' ORDER BY id").fetchall()
    assert len(rows) >= 3
    answered, bounced, dropped = rows[0], rows[1], rows[2]
    tid = loaded.execute("SELECT id FROM threads WHERE agent_id=?", (answered["agent_id"],)).fetchone()[0]
    log_message(loaded, tid, "in", "Roof is 2015.", external_id="in-9", classification="INTERESTED")
    loaded.execute("UPDATE agents SET email_confidence='bounced' WHERE id=?", (bounced["agent_id"],))
    state = lambda: {c["outreach"]["id"]: c["state"] for c in audit(loaded, cfg, asana)}
    st = state()
    assert len(st) == len(rows)                                   # every sent first email is on the list, none silently missing
    assert st[answered["id"]] == "answered" and st[bounced["id"]] == "bounced" and st[dropped["id"]] == "due"
    assert {c["outreach"]["id"] for c in candidates(loaded, cfg, asana)} == {i for i, v in st.items() if v == "due"}
    post_follow_ups(loaded, cfg, asana, None)                     # drafted, lands in Needs Me
    assert state()[dropped["id"]] == "waiting"
    gid = loaded.execute("SELECT asana_task_id FROM outreach WHERE id=?", (dropped["id"],)).fetchone()[0]
    clear(loaded, cfg, asana, dropped["id"], gid)                 # the draft left the card without being sent
    assert state()[dropped["id"]] == "stuck"
    # a lookup that cannot tell, morning after morning, shows as stuck too
    other = next(i for i, v in st.items() if v == "due" and i != dropped["id"])
    loaded.execute("DELETE FROM follow_up_steps WHERE outreach_id=?", (other,))
    loaded.execute("DELETE FROM follow_ups WHERE outreach_id=?", (other,))
    loaded.execute("UPDATE outreach SET answer_draft=NULL, answer_state=NULL WHERE id=?", (other,))
    for _ in range(2):
        post_follow_ups(loaded, cfg, asana, None, lookup=lambda p: None)
    assert state()[other] == "unclear"


def test_template_follow_up_goes_on_its_own_when_the_reader_is_unreachable_and_parked_ones_are_released(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-12-07: "why am I having to approve the follow up emails ... I just want them to be approved by themselves"."""
    from titan.follow_up import release_waiting
    asana, s = _sent(loaded, cfg, tmp_path, monkeypatch)
    cfg.raw["outreach"].setdefault("second_read", {})["enabled"] = True
    nm = asana.ensure_section(None, "Needs Me")
    # the old behaviour, as it sits on the board today: parked in Needs Me, verdict 'unread'
    out = post_follow_ups(loaded, cfg, asana, None, approve=False, limit=1)
    gid = out["cards"][0]["card"]
    assert asana.where[gid] == nm
    assert loaded.execute("SELECT verdict FROM follow_up_steps WHERE card_gid=?", (gid,)).fetchone()[0] == "unread"
    assert release_waiting(loaded, cfg, asana, lookup=lambda p: None)["released"] == 1       # written today: no second lookup needed
    assert asana.where[gid] == s["approved"] and release_waiting(loaded, cfg, asana)["released"] == 0
    # from now on: reader unreachable + template = Approved straight away
    out = post_follow_ups(loaded, cfg, asana, None, approve=True, limit=1)
    assert out["approved"] == 1 and asana.where[out["cards"][0]["card"]] == s["approved"]
    # a parked one he edited, or whose agent answered, stays his
    out = post_follow_ups(loaded, cfg, asana, None, approve=False, limit=1)
    gid = out["cards"][0]["card"]
    loaded.execute("UPDATE outreach SET answer_draft=answer_draft || ' my edit' WHERE asana_task_id=?", (gid,))
    assert release_waiting(loaded, cfg, asana)["released"] == 0 and asana.where[gid] == nm


def test_old_drafts_lose_the_still_active_sentence_on_the_way_out(loaded, cfg, tmp_path, monkeypatch):
    """Rodrigo, 2026-12-08 (James Miller): a follow-up drafted earlier with "I see it's still active." never sends that sentence."""
    import inspect
    from titan import approvals
    src = inspect.getsource(approvals)
    m = re.search(r're\.sub\(r"(.+?)", "", card\["body"\]\)', src)
    body = "Good morning James,\n\nCharles again with Titan Realty Investments. I sent you an email a while back about 400 W Perry St and I'm following up. I see it's still active.\n\nIs it vacant right now?"
    out = re.sub(m.group(1), "", body)
    assert "still active" not in out and "following up.\n\nIs it vacant" in out
