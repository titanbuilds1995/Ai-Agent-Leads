"""The comps picture on the card (Rodrigo, 2026-12-03): same sales as the NUMBERS comment, with photos; one sheet per house."""
import io
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from titan import comps_card  # noqa: E402


def _jpeg(url):
    b = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 120, 200)).save(b, "JPEG")
    return b.getvalue()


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


def test_sheet_is_drawn_with_photos_and_without(tmp_path):
    asked = []
    out = comps_card.render(tmp_path / "s.png", _snap(), lambda u: asked.append(u) or _jpeg(u))
    img = Image.open(out)
    assert img.width == comps_card.W and img.height > 500
    assert asked == ["https://x/front.jpg", "https://x/a.jpg"]          # the house and the one sale that has a photo
    # photos that do not load, or no sales at all, still give a sheet
    comps_card.render(tmp_path / "t.png", {**_snap(), "comps": []}, lambda u: None)


def test_one_sheet_per_house_older_one_goes(tmp_path):
    a = FakeAsana()
    assert comps_card.attach(Cfg(tmp_path), a, "card1", _snap(), _jpeg)
    assert a.attached[0][:2] == ("card1", "comps_7.png")
    assert a.deleted == ["old"]                                          # never the email picture, never his own file


def test_sold_pull_keeps_photo_and_link():
    from titan.ingest import realtor
    from titan.ingest.homeharvest_src import comp_details
    it = {"location": {"address": {"line": "2 Main St", "city": "Sunrise", "postal_code": "33323"}}, "href": "https://www.realtor.com/x",
          "primary_photo": {"href": "https://ap.rdcpix.com/abc-m1s.jpg"}, "description": {"sqft": 1790}}
    d = comp_details(it, realtor.map_item(it))
    assert d["photo"] == "https://ap.rdcpix.com/abc-m1s.jpg" and d["url"] == "https://www.realtor.com/x"
