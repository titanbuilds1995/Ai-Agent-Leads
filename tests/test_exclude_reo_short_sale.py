"""Rodrigo, 2026-10-24: REO / bank-owned listings are never pursued. Short sales were excluded too until 2026-12-09 (Rodrigo: "we might
be able to work out on Short Sales"): they are flagged, kept and scored as distress."""
import json

from titan.ingest.normalize import Listing, detect_flags, exclude_flagged, finalize, passes_filters
from titan.scoring import run_scoring
from titan.valuation import run_valuation


def _l(remarks, status="for_sale"):
    return finalize(Listing(street="1 NW 1st St", city="Miami", state="FL", zip="33125", list_price=300000, source="t",
                            remarks=remarks, property_type="single_family", sqft=1200, days_on_market=10, listing_status=status))


def test_flags_catch_reo_and_short_sale_but_not_negations_or_pre_foreclosure():
    assert "short_sale" in detect_flags("Short sale, subject to lender approval")
    assert "short_sale" in detect_flags("SHORT-SALE. Bring offers")
    for t in ("Bank owned property, sold as-is", "REO. Fannie Mae HomePath", "Foreclosure, no seller disclosure", "HUD home"):
        assert "reo" in detect_flags(t), t
    for t in ("NOT a short sale or foreclosure!", "This is not bank owned", "No REO, no short sale, regular sale",
              "Pre-foreclosure, seller needs to sell before auction"):
        assert not {"reo", "short_sale"} & set(detect_flags(t)), t


def test_new_listings_are_filtered_out(cfg):
    assert passes_filters(_l("Short sale. Needs work, cash only."), cfg)[0]      # 2026-12-09: short sales are kept
    ok, why = passes_filters(_l("Bank owned. As-is."), cfg)
    assert not ok and why == "excluded reo"
    assert passes_filters(_l("Needs work. Not a short sale."), cfg)[0]


def test_already_stored_listings_are_removed_and_never_valued(loaded, cfg):
    pid = loaded.execute("SELECT id FROM properties LIMIT 1").fetchone()[0]
    loaded.execute("UPDATE properties SET remarks='Bank owned REO, lender approval required. Needs work.', status_flags='[]' WHERE id=?", (pid,))
    out = run_scoring(loaded, cfg, None, force=True)
    assert out["excluded_reo_short_sale"] >= 1
    assert loaded.execute("SELECT lead_status FROM properties WHERE id=?", (pid,)).fetchone()[0] == "EXCLUDED"
    run_valuation(loaded, cfg, None, min_score=0)
    assert loaded.execute("SELECT 1 FROM valuations WHERE property_id=?", (pid,)).fetchone() is None
    assert exclude_flagged(loaded, cfg) == 0        # idempotent


def test_things_that_are_not_homes_are_excluded(cfg):
    for t in ("Marina boat slip for sale, 40 ft wet slip", "Deeded parking space in the garage", "Timeshare week 32",
              "Mobile home, lot rent $900/month"):
        ok, why = passes_filters(_l(t), cfg)
        assert not ok and why == "excluded not_a_home", t
    assert passes_filters(_l("Waterfront home with private boat dock, needs work"), cfg)[0]


def test_no_assignment_and_no_inspection_listings_are_excluded():
    from titan.ingest.normalize import detect_flags
    assert "no_assignment" in detect_flags("Great flip. No assignments. Cash only.")
    assert "no_assignment" in detect_flags("Contract is not assignable, wholesalers please don't call")
    assert "no_inspection" in detect_flags("Seller wants 0 day inspection period")
    assert "no_inspection" in detect_flags("Sold as-is, no inspection contingency")
    assert not {"no_assignment", "no_inspection"} & set(detect_flags("Assignment of lease included; 7 day inspection period welcome"))


def test_bankruptcy_and_court_sales_count_as_auction():
    """Rodrigo 2026-10-26 (Jason Welt): a bankruptcy auction slipped through because the word 'auction' wasn't used."""
    from titan.ingest.normalize import detect_flags
    for text in ("Bankruptcy sale, subject to court approval.", "Sold by the trustee's sale process", "Highest and best bid by Friday",
                 "Sealed bids due 11/3", "Chapter 7 estate property"):
        assert "auction" in detect_flags(text), text
    for text in ("Listed by Trustee Realty Inc.", "Great family home, new roof", "Not an auction"):
        assert "auction" not in detect_flags(text), text


def test_short_sales_are_kept_and_scored_not_excluded(loaded, cfg):
    pid = loaded.execute("SELECT id FROM properties LIMIT 1").fetchone()[0]
    loaded.execute("UPDATE properties SET remarks='Short sale, subject to lender approval. Needs work.', status_flags='[\"short_sale\"]' WHERE id=?", (pid,))
    run_scoring(loaded, cfg, None, force=True)
    assert loaded.execute("SELECT lead_status FROM properties WHERE id=?", (pid,)).fetchone()[0] != "EXCLUDED"


def test_short_sale_cards_say_so():
    from titan.house_card import card_name, facts_html, is_short_sale
    ss = {"street": "1 NW 1st St", "city": "Miami", "list_price": 300000, "remarks": "Short sale, subject to lender approval.", "status_flags": "[]"}
    plain = {"street": "2 NW 1st St", "city": "Miami", "list_price": 300000, "remarks": "Needs work. Not a short sale.", "status_flags": "[]"}
    assert is_short_sale(ss) and not is_short_sale(plain) and is_short_sale({"status_flags": ["short_sale"]})
    assert card_name({"name": "Jane"}, [ss]).startswith("🏚 SHORT SALE · Jane")
    assert "SHORT SALE" not in card_name({"name": "Jane"}, [plain])
    assert any("SHORT SALE" in line for line in facts_html([ss], {"name": "Jane"}))
