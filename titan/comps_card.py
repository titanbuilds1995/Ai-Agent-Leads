"""The comps as a PICTURE on the card (Rodrigo, 2026-12-03: "really good comps ... with images and everything into our Asana").

One sheet per house: the house itself on top (its front photo, asking, size, $/sf), then one row per sale the snapshot used
(photo, address, sold date, price, size, $/sf, beds / baths, year, distance, pool / water, condition), then the resale range and
the comps grade. Built from the SAME snapshot the NUMBERS comment is written from (`comps_report.build`), so the picture and
the table never disagree. Photos are the listing's own front photo from realtor.com (Mac only; a photo that does not load is a
grey tile, the sheet is still made). Attached to the card as `comps_<property id>.png`; the older sheet for that house is deleted
(one sheet per house, never a stack)."""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, Callable

from .util import log

SHEET_RE = re.compile(r"^comps_(\d+)\.png$", re.I)
W, PAD, ROW_H, TH_W, TH_H = 1100, 32, 150, 190, 130
Fetch = Callable[[str], bytes | None]


def money(n: Any) -> str:
    return f"${int(n):,}" if n else "?"


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    for name in (("Arial Bold.ttf", "DejaVuSans-Bold.ttf") if bold else ("Arial.ttf", "DejaVuSans.ttf")):
        for d in ("/System/Library/Fonts/Supplemental/", "/Library/Fonts/", "/usr/share/fonts/truetype/dejavu/", ""):
            try:
                return ImageFont.truetype(d + name, size)
            except OSError:
                continue
    return ImageFont.load_default()


def default_fetch(url: str) -> bytes | None:
    from .condition import _download, _variants      # realtor.com stores a thumbnail link; the bigger size is tried first
    for u in _variants(url)[:1] + [url]:
        got = _download(u, timeout=12.0)
        if got:
            return got[0]
    return None


def _tile(url: str | None, fetch: Fetch, w: int, h: int):
    from PIL import Image, ImageDraw, ImageOps
    if url:
        try:
            data = fetch(url)
            if data:
                return ImageOps.fit(Image.open(io.BytesIO(data)).convert("RGB"), (w, h))
        except Exception as e:  # noqa: BLE001 — a photo that will not open is a grey tile
            log.debug("comps sheet: photo %s: %s", url, e)
    img = Image.new("RGB", (w, h), "#eceff1")
    ImageDraw.Draw(img).text((w // 2 - 30, h // 2 - 8), "no photo", font=_font(14), fill="#90a4ae")
    return img


def subject_photo(p: dict[str, Any]) -> str | None:
    from .condition import photo_urls
    try:
        return (photo_urls(p, 1) or [None])[0]
    except Exception:  # noqa: BLE001
        return None


def _facts(c: dict[str, Any]) -> str:
    bits = []
    if c.get("beds"):
        bits.append(f"{c['beds']:g} bd")
    if c.get("baths"):
        bits.append(f"{c['baths']:g} ba")
    if c.get("sqft"):
        bits.append(f"{int(c['sqft']):,} sf")
    if c.get("year_built"):
        bits.append(f"built {c['year_built']}")
    return " · ".join(bits) or "size not on the record"


def render(path: Path, s: dict[str, Any], fetch: Fetch | None = None, max_comps: int = 10) -> Path:
    """Draw the sheet for one snapshot `s` (comps_report.build)."""
    from PIL import Image, ImageDraw
    fetch = fetch or default_fetch
    p, n, comps = s["p"], s.get("numbers") or {}, list(s.get("comps") or [])[:max_comps]
    f_h, f_b, f_s, f_big, f_sm = _font(24, True), _font(17, True), _font(15), _font(20, True), _font(13)
    head_h, foot_h = 210, 150
    h = PAD + head_h + 40 + ROW_H * max(len(comps), 1) + foot_h + PAD
    img = Image.new("RGB", (W, h), "#ffffff")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 8], fill="#0b3d2e")
    # the house
    y = PAD
    img.paste(_tile(subject_photo(p), fetch, 250, 180), (PAD, y))
    x = PAD + 270
    d.text((x, y), "THE HOUSE", font=f_sm, fill="#0b3d2e")
    d.text((x, y + 20), f"{p.get('street')}, {p.get('city')}", font=f_h, fill="#202124")
    lp, sf = p.get("list_price"), p.get("sqft")
    d.text((x, y + 60), f"Asking {money(lp)}" + (f" · ${lp / sf:,.0f}/sf" if lp and sf else ""), font=f_big, fill="#202124")
    d.text((x, y + 94), _facts(p) + (f" · lot {int(p['lot_sqft']):,} sf" if p.get("lot_sqft") else ""), font=f_s, fill="#5f6368")
    dom = p.get("days_on_market")
    d.text((x, y + 118), " · ".join(b for b in (f"{dom} days on market" if dom else "", f"ZIP {p.get('zip')}" if p.get("zip") else "",
                                                    str(p.get("property_type") or "")) if b), font=f_s, fill="#5f6368")
    d.text((x, y + 150), f"Comps grade {s.get('grade') or '?'} · {len(s.get('comps') or [])} sales · {s.get('area') or ''} · {s.get('period') or ''}",
           font=f_s, fill="#0b3d2e")
    y += head_h
    d.text((PAD, y), "THE SALES IT IS COMPARED TO", font=f_sm, fill="#0b3d2e")
    y += 28
    d.line([PAD, y, W - PAD, y], fill="#e0e0e0", width=1)
    if not comps:
        d.text((PAD, y + 20), "No matching sales in the last 12 months. The number on the card is a guess.", font=f_b, fill="#b71c1c")
    for i, c in enumerate(comps):
        ry = y + 10 + i * ROW_H
        img.paste(_tile(c.get("photo"), fetch, TH_W, TH_H), (PAD, ry))
        cx = PAD + TH_W + 20
        d.text((cx, ry), f"{i + 1}. {str(c.get('address') or '?')[:52]}", font=f_b, fill="#202124")
        d.text((cx, ry + 28), _facts(c), font=f_s, fill="#5f6368")
        feat = " · ".join(b for b in ("pool" if c.get("pool") else "", "water" if c.get("water") else "",
                                        f"condition: {c['condition']}" if c.get("condition") else "",
                                        f"{c['distance_mi']} mi away" if c.get("distance_mi") is not None else "",
                                        f"MLS {c['mls']}" if c.get("mls") else "") if b)
        d.text((cx, ry + 52), feat, font=f_s, fill="#5f6368")
        if sf and c.get("sqft"):
            diff = (c["sqft"] - sf) / sf * 100
            d.text((cx, ry + 76), "same size" if abs(diff) < 5 else f"{abs(diff):.0f}% {'bigger' if diff > 0 else 'smaller'} than the house",
                   font=f_sm, fill="#80868b")
        rx = W - PAD - 230
        d.text((rx, ry), money(c.get("sold_price")), font=f_h, fill="#0b3d2e")
        d.text((rx, ry + 34), f"${c['ppsf']:,.0f}/sf" if c.get("ppsf") else "$/sf ?", font=f_b, fill="#202124")
        d.text((rx, ry + 60), f"sold {str(c.get('sold_date') or '?')[:10]}", font=f_s, fill="#5f6368")
        d.line([PAD, ry + ROW_H - 10, W - PAD, ry + ROW_H - 10], fill="#eeeeee", width=1)
    # the numbers
    fy = y + 10 + ROW_H * max(len(comps), 1) + 10
    d.rectangle([PAD, fy, W - PAD, fy + foot_h - 20], fill="#f1f8f4")
    lo, hi = n.get("arv_low"), n.get("arv")
    line1 = (f"Resale after the work: {money(lo)} to {money(hi)}" if lo and hi and lo != hi else f"Resale after the work: {money(hi)}") if hi else \
        "Resale after the work: not enough sales to say"
    d.text((PAD + 16, fy + 14), line1, font=f_big, fill="#202124")
    bits = []
    if n.get("repairs") is not None and not n.get("land"):
        bits.append(f"Repairs about {money(n['repairs'])} ({n.get('repair_tier')})")
    if n.get("flipper") is not None:
        bits.append(f"an investor pays about {money(n['flipper'])}")
    if n.get("ours") is not None:
        bits.append(f"engine screen {money(n['ours'])}")
    d.text((PAD + 16, fy + 48), " · ".join(bits), font=f_s, fill="#202124")
    d.text((PAD + 16, fy + 76), "Engine numbers before the bottom line. The offer and the ceiling are in the BOTTOM LINE comment.",
           font=f_sm, fill="#5f6368")
    d.text((PAD + 16, fy + 98), f"Titan Realty Investments · internal · {s.get('date') or ''} · {s.get('source') or ''}"[:140], font=f_sm, fill="#80868b")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path


def attach(cfg: Any, asana, card_gid: str, s: dict[str, Any], fetch: Fetch | None = None) -> bool:
    """Make the sheet for one snapshot, put it on the card, take the older sheet for the same house off. Never raises: the
    NUMBERS comment is the source of truth, a missing picture is not fatal."""
    if not cfg.get("comps_report.sheet", True) or not hasattr(asana, "attach"):
        return False
    try:
        pid = s["p"]["id"]
        name = f"comps_{pid}.png"
        path = render(cfg.path("reports") / "comps" / name, s, fetch)
        old = [a["gid"] for a in (asana.attachments(card_gid) or []) if a.get("gid") and (a.get("name") or "").lower() == name] \
            if hasattr(asana, "attachments") else []
        asana.attach(card_gid, path, name)
        for gid in old:
            if hasattr(asana, "delete_attachment"):
                asana.delete_attachment(gid)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("comps sheet for card %s failed: %s", card_gid, e)
        return False
