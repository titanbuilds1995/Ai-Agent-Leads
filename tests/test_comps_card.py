"""The comps picture on the card (Rodrigo, 2026-12-03): tiles + one bar per sale, the ask and our numbers; one sheet per house."""
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from titan import comps_card  # noqa: E402


def _snap():
    return {"p": {"id": 7, "street": "1 Main St", "city": "Sunrise", "zip": "33323", "list_price": 450000, "sqft": 1800, "beds": 3,
                  "baths": 2, "year_built": 1993, "days_on_market": 90, "property_type": "single_family",
                  "raw": '{"photos":[{"href":"https://x/front.jpg"}]}'},
            "numbers": {"arv": 520000, "arv_low": 480000, "repairs": 60000, "repair_tier": "moderate", "flipper": 320000, "ours": 305000},
            "comps": [{"address": "2 Main St, Sunrise", "sold_price": 505000, "sqft": 1790, "ppsf": 282, "sold_date": "2026-09-10",
                       "distance_mi": 0.2, "condition": "renovated", "photo": "https://x/a.jpg"},
                      {"address": "3 Main St, Sunrise", "sold_price": 462000, "sqft": 1900, "ppsf": 243, "sold_date": "2026-06-02", "photo": None}],
            "grade": "B", "area": "within 0.5 mi", "period": "last 12 months", "date": "2026-12-03", "source": "test"}


class Cfg:
    def __init__(self, root):
        self.root = root

    def get(self, key, default=None):
        return default

    def path(self, key):
        return self.root / key


class FakeAsana:
    def __init__(self):
        self.files = [{"gid": "old", "name": "comps_7.png"}, {"gid": "mail", "name": "email_12.png"}, {"gid": "his", "name": "roof.jpg"}]
        self.deleted, self.attached = [], []

    def attachments(self, task):
        return list(self.files)

    def attach(self, task, path, name=None):
        self.attached.append((task, name, Path(path).stat().st_size))

    def delete_attachment(self, gid):
        self.deleted.append(gid)


def test_sheet_is_tiles_and_bars(tmp_path):
    s = _snap()
    out = comps_card.render(tmp_path / "s.png", s)
    img = Image.open(out)
    assert img.width == comps_card.W and img.height > 400
    assert comps_card.anchor(s)["address"].startswith("2 Main")          # the renovated sale, with no drivers given
    rows = comps_card.bars(s)
    assert [r["kind"] for r in rows] == ["anchor", "sale", "ask", "ours", "ours"]      # sales high to low, the ask, then ours
    assert comps_card.tiles(s)[0][0].startswith("Engine screen") and comps_card.tiles(s)[2][1] == "$505K"
    # with a bottom line the numbers are ITS numbers; a spread that is not there is never drawn
    s["numbers"]["ratio"] = 0.75
    v = {"offer": 290000, "max_price": 310000, "arv_low": 490000, "arv_high": 500000, "as_is_low": 380000, "as_is_high": 400000, "repairs": 50000}
    o = comps_card.ours(s, v)
    assert (o["offer"], o["ceiling"], o["dispo"], o["fee"]) == (290000, 310000, 325000, 35000)
    assert comps_card.ours(s, {**v, "offer": 330000, "max_price": 330000})["dispo"] is None
    assert comps_card.tiles(s, v)[0][:2] == ("Our offer", "$290K")
    comps_card.render(tmp_path / "v.png", s, v)
    # no sales at all still gives a sheet
    comps_card.render(tmp_path / "t.png", {**_snap(), "comps": []})


def test_one_sheet_per_house_older_one_goes(tmp_path):
    a = FakeAsana()
    assert comps_card.attach(Cfg(tmp_path), a, "card1", _snap())
    assert a.attached[0][:2] == ("card1", "comps_7.png")
    assert a.deleted == ["old"]                                          # never the email picture, never his own file


def test_numbers_comment_marks_the_anchor_and_ends_with_the_house():
    from titan import comps_report
    s = {**_snap(), "active": "No other active listings.", "averages": [], "extra": [], "screen": [], "still_open": [], "comp_check": []}
    s["numbers"].update(ratio=0.75, ratio_source="ZIP 33323", ratio_n=14, fee=15000)
    table = comps_report.text_table(s)
    assert "* 2 Main St" in table and "THIS HOUSE, not sold" in table.splitlines()[-2] and "$450,000" in table
    st = dict(comps_report.story(s))
    assert "2 Main St sold for $505,000" in st["The anchor"] and "75% of resale" in st["What investors pay here"]
    assert "unsold for 90 days" in st["What the seller will point to"]


def test_sold_pull_keeps_photo_and_link():
    from titan.ingest import realtor
    from titan.ingest.homeharvest_src import comp_details
    it = {"location": {"address": {"line": "2 Main St", "city": "Sunrise", "postal_code": "33323"}}, "href": "https://www.realtor.com/x",
          "primary_photo": {"href": "https://ap.rdcpix.com/abc-m1s.jpg"}, "description": {"sqft": 1790}}
    d = comp_details(it, realtor.map_item(it))
    assert d["photo"] == "https://ap.rdcpix.com/abc-m1s.jpg" and d["url"] == "https://www.realtor.com/x"
