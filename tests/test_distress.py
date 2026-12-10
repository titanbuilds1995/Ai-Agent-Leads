"""Distress gate (Rodrigo, 2026-12-10): only houses whose listing shows distress get a first-email card."""
import json

from titan import distress
from titan.approvals import parse_card
from titan.outreach.send import candidate_rows
from tests.test_approvals import _cards, _sections


def test_judge():
    sitting = {"days_on_market": 90, "price_cuts": 1, "remarks": "Great family home near parks and schools."}
    assert not distress.judge(sitting, [{"signal": "dom_over_60", "phrase": "days_on_market=90"}])["ok"]       # sitting alone is not distress
    assert distress.judge({"remarks": "Needs TLC, cash only"}, [{"signal": "needs_work", "phrase": "Needs TLC"}])["ok"]
    assert distress.judge({"remarks": "Estate sale, bring all offers"}, ["estate_probate", "bring_all_offers"])["ok"]
    # seller distress on a house that reads done: not for us
    v = distress.judge({"remarks": "Estate sale. Fully renovated with a new kitchen."}, ["estate_probate"])
    assert not v["ok"] and "good shape" in v["why"]
    assert not distress.judge({"remarks": "Sold as is. Move-in ready!"}, ["as_is"])["ok"]
    assert not distress.judge({"remarks": "Lovely home"}, ["motivated_seller"], [{"signal": "turnkey", "phrase": "showcase"}])["ok"]
    # work wins over the agent's good words; "needs to be renovated" is not a renovation
    assert distress.judge({"remarks": "Partially renovated, needs work to finish. New kitchen."}, ["needs_work"])["ok"]
    assert distress.good_words("Needs to be renovated, bring your contractor") is None
    assert distress.good_words("Updated kitchen with quartz counters") == "Updated kitchen"
    assert distress.judge({"remarks": "Lender approval required", "status_flags": json.dumps(["short_sale"])})["ok"]
    assert distress.judge({"remarks": "3/2 with a garage"}, [], [], lane="FRESH_DEAL")["ok"]
    assert distress.judge({"remarks": "Remodeled 3/2"}, [], [], lane="FRESH_DEAL")["ok"]       # the layup: priced at our number


def test_fresh_listing_near_our_number_is_a_fresh_deal(cfg):
    from titan.targeting import lane
    p = {"days_on_market": 5, "list_price": 224_000}
    assert lane(p, cfg, 200_000, "comps", "B") == "FRESH_DEAL"          # 12% over our number, comps we can build on
    assert lane(p, cfg, 200_000, "comps", "D") == "WATCH"               # the comps are a guess
    assert lane(p, cfg, 200_000, "comps_suspect", "B") == "WATCH"
    assert lane({**p, "list_price": 240_000}, cfg, 200_000, "comps", "A") == "WATCH"     # 20% over
    assert lane({**p, "days_on_market": 30}, cfg, 200_000, "comps", "A") == "WATCH"
    assert lane({**p, "list_price": 205_000}, cfg, 200_000, "comps", None) == "FRESH_DEAL"   # within 5%: as before


def test_gate_and_board_clean(loaded, cfg, tmp_path, monkeypatch):
    asana, _ = _cards(loaded, cfg, tmp_path, monkeypatch)
    s = _sections(cfg)
    gids = list(asana.tasks)
    oid = parse_card(asana.tasks[gids[0]]["notes"])["outreach_id"]
    pids = json.loads(loaded.execute("SELECT property_ids FROM outreach WHERE id=?", (oid,)).fetchone()[0])
    q = ",".join("?" * len(pids))
    loaded.execute(f"UPDATE properties SET remarks='Beautifully maintained home, updated kitchen.' WHERE id IN ({q})", pids)
    loaded.execute(f"UPDATE scores SET cited='[]', negatives='[]' WHERE property_id IN ({q})", pids)
    # the gate: off = everyone, on = the good-shape house is not a candidate
    before = {p["id"] for p in candidate_rows(loaded, cfg)}
    cfg["distress"]["gate_outreach"] = True
    after = {p["id"] for p in candidate_rows(loaded, cfg)}
    assert after <= before and not (after & set(pids))
    # list only: nothing moves
    out = distress.run(loaded, cfg, asana, dry_run=True)
    assert out["to_skip"] >= 1 and asana.where[gids[0]] == s["to_review"]
    out = distress.run(loaded, cfg, asana)
    assert asana.where[gids[0]] == s["skip"] and any("Distress check" in c for c in asana.stories[gids[0]])
    assert loaded.execute("SELECT status FROM outreach WHERE id=?", (oid,)).fetchone()[0] == "skipped"
    assert loaded.execute(f"SELECT COUNT(*) FROM properties WHERE lead_status='EXCLUDED' AND id IN ({q})", pids).fetchone()[0] == 0
    # he drags it back: kept for good
    asana.move(gids[0], s["to_review"])
    out = distress.run(loaded, cfg, asana)
    assert out["put_back_by_you"] == 1
    assert loaded.execute("SELECT status FROM outreach WHERE id=?", (oid,)).fetchone()[0] == "pending_approval"
    distress.run(loaded, cfg, asana)
    assert asana.where[gids[0]] == s["to_review"]
