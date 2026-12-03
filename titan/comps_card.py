"""The comps as a PICTURE on the card (Rodrigo, 2026-12-03, with two screenshots: "something like this").

One sheet per house, the layout he showed: three tiles (our price · the resale and what it is worth as it sits · the anchor
sale), a legend, then one horizontal bar per sale, highest first (the anchor in green, the other closed sales in gray), the
house's own asking price as a hollow bar (listed, not sold), and OUR numbers in blue (what an investor pays, the ceiling, the
offer). Built from the SAME snapshot the NUMBERS comment is written from (`comps_report.build`) and, once it exists, the
bottom line (`verdict.build`), so the picture and the comments never disagree. Attached to the card as
`comps_<property id>.png`; the older sheet for that house is deleted (one sheet per house, never a stack)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .util import log

SHEET_RE = re.compile(r"^comps_(\d+)\.png$", re.I)
W, PAD, BAR, ROW = 1200, 36, 20, 38
INK, INK2, GRID, AXIS = "#191919", "#666666", "#ececec", "#c2c2c2"
GREEN, GRAY, BLUE = "#008a17", "#8a8a8a", "#257de0"       # anchor · other closed sales (neutral) · our numbers


def money(n: Any) -> str:
    return f"${int(n):,}" if n else "?"


def short(n: Any) -> str:
    """$509K / $1.25M: what fits on a tile and at the end of a bar."""
    if not n:
        return "?"
    n = int(n)
    return f"${n / 1_000_000:.2f}M".replace("0M", "M") if n >= 1_000_000 else f"${round(n / 1000):,}K"


def span(lo: Any, hi: Any) -> str:
    return f"{short(lo)[:-1]}–{short(hi)[1:]}" if lo and hi and lo != hi and max(lo, hi) < 1_000_000 else short(hi or lo)


def mmyy(d: Any, full: bool = False) -> str:
    m = re.match(r"(\d{4})-(\d{2})", str(d or ""))
    return (f"{m.group(2)}/{m.group(1) if full else m.group(1)[2:]}") if m else ""


def street(addr: Any, n: int = 30) -> str:
    return str(addr or "?").split(",")[0].strip()[:n]


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return street(a.get("address"), 60).lower() == street(b.get("address"), 60).lower() and a.get("sold_price") == b.get("sold_price")


def anchor(s: dict[str, Any]) -> dict[str, Any] | None:
    """The one sale the resale number leans on: the most similar sale behind the ARV (`comps_engine.arv` drivers), else the most
    similar renovated sale, else the most similar sale."""
    comps = [c for c in (s.get("comps") or []) if c.get("sold_price")]
    if not comps:
        return None
    for d in s.get("drivers") or []:
        for c in comps:
            if _same(c, d):
                return c
    reno = [c for c in comps if c.get("condition") == "renovated"]
    return max(reno or comps, key=lambda c: c.get("similarity") or 0)


def tag(s: dict[str, Any], c: dict[str, Any]) -> str:
    """The short note beside a sale: "anchor, renovated" / "renovated" / "as-is" / "condition unknown"."""
    a = anchor(s)
    cond = {"renovated": "renovated", "as-is": "as-is"}.get(c.get("condition") or "", "condition unknown")
    return f"anchor, {cond}" if a is not None and _same(a, c) else cond


def ours(s: dict[str, Any], v: dict[str, Any] | None = None) -> dict[str, Any]:
    """Our numbers in one place → {offer, ceiling, dispo, fee, arv_low, arv_high, as_is_low, as_is_high, ratio, final}. With a
    bottom line `v` they are ITS numbers (dispo = the engine's own formula on the bottom line's resale and repairs); before it,
    the engine's screen."""
    n = s.get("numbers") or {}
    ratio = n.get("ratio")
    if v and v.get("offer"):
        dispo = None
        if ratio and v.get("arv_high"):
            dispo = max(int(round(v["arv_high"] * ratio - (v.get("repairs") or 0), -3)), 0)
        elif n.get("flipper"):
            dispo = n["flipper"]
        if dispo is not None and dispo <= v["offer"]:
            dispo = None                                   # no room at that price: never draw a spread that is not there
        return {"offer": v["offer"], "ceiling": v.get("max_price") if (v.get("max_price") or 0) > v["offer"] else None, "dispo": dispo,
                "fee": dispo - v["offer"] if dispo else None, "arv_low": v.get("arv_low"), "arv_high": v.get("arv_high"),
                "as_is_low": v.get("as_is_low"), "as_is_high": v.get("as_is_high"), "ratio": ratio, "final": True}
    return {"offer": n.get("ours"), "ceiling": None, "dispo": n.get("flipper"), "fee": n.get("fee") if n.get("ours") else None,
            "arv_low": n.get("arv_low"), "arv_high": n.get("arv"), "as_is_low": None, "as_is_high": None, "ratio": ratio, "final": False}


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    for name in (("Arial Bold.ttf", "DejaVuSans-Bold.ttf") if bold else ("Arial.ttf", "DejaVuSans.ttf")):
        for d in ("/System/Library/Fonts/Supplemental/", "/Library/Fonts/", "/usr/share/fonts/truetype/dejavu/", ""):
            try:
                return ImageFont.truetype(d + name, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _fit(d, text: str, font, width: int) -> str:
    while text and d.textlength(text, font=font) > width:
        text = text[:-2].rstrip(" ·,") + "…" if len(text) > 2 else ""
    return text


def tiles(s: dict[str, Any], v: dict[str, Any] | None = None) -> list[tuple[str, str, str]]:
    """(label, big number, small line) x 3."""
    o, a, p = ours(s, v), anchor(s), s["p"]
    sub1 = " · ".join(b for b in (f"walk away above {short(o['ceiling'])}" if o.get("ceiling") else "",
                                  f"an investor pays {short(o['dispo'])}" if o.get("dispo") else "") if b)
    t1 = ("Our offer" if o["final"] else "Engine screen (before the bottom line)", short(o["offer"]) if o.get("offer") else "no number yet",
          sub1 or "not enough sales to set a price")
    if o.get("as_is_high"):
        t2 = ("Resale after the work / worth as it sits", f"{short(o['arv_high'])} / {span(o.get('as_is_low'), o['as_is_high'])}", "")
    else:
        t2 = ("Resale after the work", span(o.get("arv_low"), o.get("arv_high")) if o.get("arv_high") else "can't say", "")
    sub2 = f"investors here pay about {o['ratio']:.0%} of resale" if o.get("ratio") else f"comps grade {s.get('grade') or '?'}"
    t2 = (t2[0], t2[1], sub2)
    if a:
        t3 = ("Anchor sale", short(a["sold_price"]), " · ".join(b for b in (street(a.get("address"), 26), mmyy(a.get("sold_date"), True),
                                                                           tag(s, a).replace("anchor, ", "")) if b))
    else:
        t3 = ("Anchor sale", "none", "no matching sale in the last 12 months")
    lp = p.get("list_price")
    if not a and lp:
        t3 = ("Asking", short(lp), f"{p.get('days_on_market') or '?'} days on the market")
    return [t1, t2, t3]


def bars(s: dict[str, Any], v: dict[str, Any] | None = None, max_comps: int = 10) -> list[dict[str, Any]]:
    """The rows of the chart, top to bottom: sales high to low, the asking price, then our numbers."""
    a, p, o = anchor(s), s["p"], ours(s, v)
    comps = sorted([c for c in (s.get("comps") or []) if c.get("sold_price")], key=lambda c: -c["sold_price"])
    if len(comps) > max_comps:                       # the anchor always stays
        keep = comps[:max_comps]
        if a is not None and not any(_same(a, c) for c in keep):
            keep[-1] = a
        comps = sorted(keep, key=lambda c: -c["sold_price"])
    rows = [{"label": " · ".join(b for b in (street(c.get("address")), mmyy(c.get("sold_date"))) if b), "value": int(c["sold_price"]),
             "kind": "anchor" if a is not None and _same(a, c) else "sale"} for c in comps]
    if p.get("list_price"):
        dom = p.get("days_on_market")
        rows.append({"label": "Asking, not sold" + (f" · {dom} days" if dom else ""), "value": int(p["list_price"]), "kind": "ask"})
    for label, key in (("An investor pays", "dispo"), ("Walk away above", "ceiling"), ("Our offer" if o["final"] else "Engine screen", "offer")):
        if o.get(key):
            rows.append({"label": label, "value": int(o[key]), "kind": "ours"})
    return rows


def _step(top: float) -> int:
    for st in (25_000, 50_000, 100_000, 200_000, 250_000, 500_000, 1_000_000, 2_000_000):
        if top / st <= 7:
            return st
    return 5_000_000


def render(path: Path, s: dict[str, Any], v: dict[str, Any] | None = None, max_comps: int = 10) -> Path:
    """Draw the sheet for one snapshot `s` (comps_report.build) and, when there is one, its bottom line `v`."""
    from PIL import Image, ImageDraw
    p, rows, tl = s["p"], bars(s, v, max_comps), tiles(s, v)
    f_h, f_lab, f_big, f_s, f_b, f_sm = _font(26, True), _font(15), _font(30, True), _font(15), _font(15, True), _font(13)
    tile_y, tile_h = PAD + 78, 118
    leg_y = tile_y + tile_h + 26
    plot_y = leg_y + 40
    h = plot_y + ROW * max(len(rows), 1) + 34 + 60 + PAD
    img = Image.new("RGB", (W, h), "#ffffff")
    d = ImageDraw.Draw(img)
    # title
    d.text((PAD, PAD), _fit(d, f"{p.get('street')}, {p.get('city')}", f_h, W - 2 * PAD), font=f_h, fill=INK)
    lp, sf = p.get("list_price"), p.get("sqft")
    facts = " · ".join(b for b in (f"Asking {money(lp)}" if lp else "", f"{int(sf):,} sf" if sf else "", f"${lp / sf:,.0f}/sf" if lp and sf else "",
                                   f"{p['beds']:g} bd" if p.get("beds") else "", f"{p['baths']:g} ba" if p.get("baths") else "",
                                   f"built {p['year_built']}" if p.get("year_built") else "",
                                   f"{p['days_on_market']} days on the market" if p.get("days_on_market") else "") if b)
    d.text((PAD, PAD + 40), _fit(d, facts, f_s, W - 2 * PAD), font=f_s, fill=INK2)
    # tiles
    gap = 16
    tw = (W - 2 * PAD - 2 * gap) // 3
    for i, (label, big, sub) in enumerate(tl):
        x = PAD + i * (tw + gap)
        d.rounded_rectangle([x, tile_y, x + tw, tile_y + tile_h], radius=10, fill="#f6f6f4")
        d.text((x + 18, tile_y + 14), _fit(d, label, f_sm, tw - 36), font=f_sm, fill=INK2)
        d.text((x + 18, tile_y + 38), _fit(d, big, f_big, tw - 36), font=f_big, fill=INK)
        d.text((x + 18, tile_y + 84), _fit(d, sub, f_sm, tw - 36), font=f_sm, fill=INK2)
    # legend (identity is never color alone: every bar also carries its own label)
    x = PAD
    for kind, text in (("anchor", "Anchor sale"), ("sale", "Other closed sales"), ("ask", "This house, asking (not sold)"),
                       ("ours", "Our numbers")):
        if not any(r["kind"] == kind for r in rows):
            continue
        box = [x, leg_y + 2, x + 14, leg_y + 16]
        if kind == "ask":
            d.rounded_rectangle(box, radius=3, outline=INK2, width=2)
        else:
            d.rounded_rectangle(box, radius=3, fill={"anchor": GREEN, "sale": GRAY, "ours": BLUE}[kind])
        d.text((x + 22, leg_y), text, font=f_s, fill=INK2)
        x += 22 + int(d.textlength(text, font=f_s)) + 28
    # the plot: one axis, from zero (a bar's length is its price)
    if not rows:
        d.text((PAD, plot_y + 6), "No matching sales in the last 12 months and no asking price: nothing to draw.", font=f_b, fill=INK)
    else:
        lab_w = min(max(int(d.textlength(r["label"], font=f_b)) for r in rows) + 28, 380)
        x0, x1 = PAD + lab_w, W - PAD - 84
        top = max(r["value"] for r in rows)
        st = _step(top)
        top = (int(top / st) + 1) * st
        px = lambda val: x0 + (x1 - x0) * val / top  # noqa: E731
        bottom = plot_y + ROW * len(rows)
        for k in range(0, int(top / st) + 1):
            gx = px(k * st)
            d.line([gx, plot_y, gx, bottom], fill=GRID if k else AXIS, width=1)
            t = "$0" if not k else short(k * st)
            d.text((gx - d.textlength(t, font=f_sm) / 2, bottom + 8), t, font=f_sm, fill=INK2)
        first_ours = next((i for i, r in enumerate(rows) if r["kind"] == "ours"), None)
        for i, r in enumerate(rows):
            cy = plot_y + i * ROW + ROW // 2
            if i == first_ours and i:
                d.line([PAD, cy - ROW // 2, x1, cy - ROW // 2], fill=GRID, width=1)
            f = f_b if r["kind"] in ("anchor", "ours") else f_lab
            lab = _fit(d, r["label"], f, lab_w - 16)
            d.text((x0 - 12 - d.textlength(lab, font=f), cy - 9), lab, font=f, fill=INK2 if r["kind"] == "sale" else INK)
            end = max(px(r["value"]), x0 + 8)
            box = [x0, cy - BAR // 2, end, cy + BAR // 2]
            if r["kind"] == "ask":
                d.rounded_rectangle(box, radius=4, outline=INK2, width=2, fill="#ffffff")
            else:
                d.rounded_rectangle(box, radius=4, fill={"anchor": GREEN, "sale": GRAY, "ours": BLUE}[r["kind"]])
                d.rectangle([x0, cy - BAR // 2, x0 + 4, cy + BAR // 2], fill={"anchor": GREEN, "sale": GRAY, "ours": BLUE}[r["kind"]])  # square at the baseline
            d.text((end + 8, cy - 9), short(r["value"]), font=f_b, fill=INK)
        d.line([x0, plot_y, x0, bottom], fill=AXIS, width=1)
    # footer
    fy = h - PAD - 40
    o = ours(s, v)
    note = ("Our numbers are the bottom line's." if o["final"] else
            "Our number here is the engine's first screen; the bottom line replaces this picture when it is ready.")
    d.text((PAD, fy), _fit(d, f"Comps grade {s.get('grade') or '?'} · {len(s.get('comps') or [])} sales · {s.get('area') or ''} · "
                               f"{s.get('period') or ''}. {note}", f_sm, W - 2 * PAD), font=f_sm, fill=INK2)
    d.text((PAD, fy + 20), _fit(d, f"Titan Realty Investments · internal, never sent · {s.get('date') or ''}", f_sm, W - 2 * PAD),
           font=f_sm, fill=INK2)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path


def attach(cfg: Any, asana, card_gid: str, s: dict[str, Any], v: dict[str, Any] | None = None) -> bool:
    """Make the sheet for one snapshot, put it on the card, take the older sheet for the same house off. Never raises: the
    NUMBERS comment is the source of truth, a missing picture is not fatal."""
    if not cfg.get("comps_report.sheet", True) or not hasattr(asana, "attach"):
        return False
    try:
        pid = s["p"]["id"]
        name = f"comps_{pid}.png"
        path = render(cfg.path("reports") / "comps" / name, s, v)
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
