"""Distress gate (Rodrigo, 2026-12-10: "we are looking for distress properties ... we are getting a lot of good properties. Like
they are in good shape").

The leak: a listing that only SAT (60+ days, a price cut, back on market) was rated HOT / WARM and got a first-email card with no
distress in it at all, and since the photo gate went off (2026-12-09, API-only, no credit) nothing looked at "renovated / move-in
ready" either. This gate is FREE: it reads what scoring already cited (Claude on the plan, or the rules) plus the remarks.

A house gets a first-email card only when
  - the listing shows the house needs work (needs work / damage / code violations / cash only), whatever else it says; or
  - it shows seller distress (estate, pre-foreclosure / short sale, motivated, bring all offers, life event), "as is" or
    "investor", AND nothing in it reads renovated / updated / move-in ready; or
  - it is a FRESH_DEAL (new listing, asking at or near our MAO on real comps): the layup, always carded.
Sitting, price cuts, vacant, tenant: not distress on their own.

`gate()` filters outreach candidates (config `distress.gate_outreach`). `run()` is the one-off board clean-up by hand
(`make distress-list` prints, `make distress-clean` moves): Fresh Leads cards whose houses all fail go to Skip with one
"Distress check" comment; a card he drags back is kept for good (`distress_keeps`). Houses are NOT excluded: a listing that later
says "as is, bring offers" passes again.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from . import db

log = logging.getLogger(__name__)

HARD = {"needs_work": "needs work", "damage": "damage", "code_violations": "code violations / permits", "cash_only": "cash only"}
SOFT = {"estate_probate": "estate / probate", "distress_status": "pre-foreclosure / short sale", "motivated_seller": "motivated seller",
        "bring_all_offers": "bring all offers", "life_event": "life event", "as_is": "as is", "investor_special": "pitched to investors"}
GOOD_NEGATIVES = ("fully_renovated", "turnkey")
NOTE = "Distress check:"

# Wording that says the house is already done. Checked on top of scoring's negatives, which only catch the loudest phrases.
GOOD_RE = re.compile(
    r"\b(renovated|remodeled|remodelled|refurbished)\b|\b(updated|upgraded|new|newer|modern|redone) (kitchen|bath\w*|floor\w*|cabinet\w*|appliances)\b|"
    r"\bmove[\s-]in (ready|condition)\b|\bturn[\s-]?key\b|\b(quartz|granite) counter\w*\b|\b(meticulously|impeccably|beautifully|well|lovingly) "
    r"(maintained|kept|cared for)\b|\bpride of ownership\b|\bimmaculate\b|\bpristine\b|\bnew construction\b|\bnothing to do\b", re.I)
NOT_RE = re.compile(r"(\bnot|\bnever|\bneeds?( to be)?|\bto be|\bbe|\bun|\bpartially|\bcould be|\bcan be|\bready (to|for)|\bwaiting to be)[\s-]*$", re.I)


def _names(raw: Any) -> list[str]:
    try:
        items = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        items = []
    out = []
    for c in items:
        s = c.get("signal") if isinstance(c, dict) else c
        if s:
            out.append(re.sub(r"[\s-]+", "_", str(s).strip().lower()))
    return out


def good_words(remarks: str | None) -> str | None:
    """The phrase that says the house is already in good shape, or None. "Needs to be renovated" is not it."""
    text = remarks or ""
    for m in GOOD_RE.finditer(text):
        if not NOT_RE.search(text[max(0, m.start() - 25):m.start()]):
            return " ".join(m.group(0).split())
    return None


def judge(p: dict[str, Any], cited: Any = None, negatives: Any = None, lane: str | None = None) -> dict[str, Any]:
    """→ {"ok": bool, "why": one plain line, "signals": [words]}. `cited` / `negatives` as stored in `scores`."""
    sig = set(_names(cited))
    flags = _names(p.get("status_flags"))
    if {"short_sale", "pre_foreclosure"} & set(flags):
        sig.add("distress_status")
    if {"probate", "estate"} & set(flags):
        sig.add("estate_probate")
    if "short_sale" in flags:      # short sales go on the board tagged, he handles them himself (2026-12-09)
        return {"ok": True, "why": "short sale", "signals": ["short sale"]}
    if lane == "FRESH_DEAL":       # the layup: a new listing priced at or near our number gets a card whatever the remarks say
        return {"ok": True, "why": "new listing priced at or near our number", "signals": []}
    hard = [w for k, w in HARD.items() if k in sig]
    soft = [w for k, w in SOFT.items() if k in sig]
    good = good_words(p.get("remarks"))
    if not good:
        neg = [n for n in _names(negatives) if n in GOOD_NEGATIVES]
        good = neg[0].replace("_", " ") if neg else None
    if hard:
        return {"ok": True, "why": "the listing says: " + ", ".join(hard + soft), "signals": hard + soft}
    if good:
        return {"ok": False, "why": f'the listing reads as a house in good shape ("{good}") and nothing in it says it needs work',
                "signals": soft}
    if soft:
        return {"ok": True, "why": "the listing says: " + ", ".join(soft), "signals": soft}
    only = []
    if (p.get("days_on_market") or 0) >= 60:
        only.append(f"sitting {p['days_on_market']} days")
    if (p.get("price_cuts") or 0) > 0:
        only.append("price cut")
    if p.get("back_on_market"):
        only.append("back on market")
    return {"ok": False, "why": "no distress in the listing" + (f" (only: {', '.join(only)})" if only else ""), "signals": []}


def _scores(conn) -> dict[int, tuple[Any, Any]]:
    return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT property_id, cited, negatives FROM scores").fetchall()}


def _lanes(conn) -> dict[int, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT property_id, lane FROM valuations").fetchall()}


def _kept(conn) -> set[int]:
    try:
        return {r[0] for r in conn.execute("SELECT property_id FROM distress_keeps").fetchall()}
    except Exception:  # noqa: BLE001 — a database made before the table existed
        return set()


def gate(conn, cfg: Any, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Outreach candidates that show distress. Off switch: `distress.gate_outreach: false`."""
    if not (cfg.get("distress", {}) or {}).get("gate_outreach", False):
        return candidates
    scores, kept = _scores(conn), _kept(conn)
    out = []
    for p in candidates:
        cited, neg = scores.get(p["id"], (p.get("cited"), None))
        if p["id"] in kept or judge(p, cited, neg, p.get("lane"))["ok"]:
            out.append(p)
    return out


def run(conn, cfg: Any, asana, dry_run: bool = False) -> dict[str, Any]:
    """The count for the houses outreach would card next, and the Fresh Leads clean-up. Never raises per card."""
    from .learning import OFF_MARKET as DECISION, record_decision
    n: dict[str, Any] = {"candidates": 0, "pass": 0, "fail": 0, "fail_good_shape": 0, "fail_no_signal": 0, "cards": 0, "to_skip": 0,
                         "partly": 0, "put_back_by_you": 0, "errors": 0, "moved": [], "sample": []}
    scores, lanes, kept = _scores(conn), _lanes(conn), _kept(conn)

    def verdict(p: dict[str, Any]) -> dict[str, Any]:
        if p["id"] in kept:
            return {"ok": True, "why": "you put it back", "signals": []}
        cited, neg = scores.get(p["id"], (None, None))
        return judge(p, cited, neg, lanes.get(p["id"]))

    try:
        from .outreach.send import _already_contacted_property, candidate_rows
        for p in candidate_rows(conn, cfg, gated=False):
            if _already_contacted_property(conn, p["id"]):
                continue
            v = verdict(p)
            n["candidates"] += 1
            n["pass" if v["ok"] else "fail"] += 1
            if not v["ok"]:
                n["fail_good_shape" if "good shape" in v["why"] else "fail_no_signal"] += 1
                if len(n["sample"]) < 25:
                    n["sample"].append(f"{p.get('rating')} {p.get('street')}, {p.get('city')}: {v['why']}")
    except Exception as e:  # noqa: BLE001
        log.warning("distress: candidates: %s", e)
        n["error"] = str(e)[:200]

    a = cfg.get("outreach.asana", {}) or {}
    if not (asana and a.get("to_review") and a.get("skip")):
        return {**n, "skipped": "no Asana board"}
    from .approvals import parse_card
    try:
        cards = asana.section_tasks(a["to_review"])
    except Exception as e:  # noqa: BLE001
        log.warning("distress: Fresh Leads unreadable: %s", e)
        return {**n, "skipped": f"Fresh Leads unreadable: {str(e)[:150]}"}
    for t in cards:
        try:
            card = parse_card(t.get("notes") or "")
            if not card or card.get("reply_to"):
                continue
            row = db.row_to_dict(conn.execute("SELECT * FROM outreach WHERE id=?", (card["outreach_id"],)).fetchone())
            if not row or (row.get("kind") or "").startswith("backup") or (row.get("variant") or "").startswith(("offer:", "backup:")):
                continue
            pids = json.loads(row.get("property_ids") or "[]")
            props = [db.row_to_dict(r) for r in conn.execute(
                f"SELECT * FROM properties WHERE id IN ({','.join('?' * len(pids)) or 'NULL'})", pids).fetchall()]
            if not props:
                continue
            said = any(NOTE in (c.get("text") or "") for c in asana.comments(t["gid"])) if row.get("status") == "skipped" else False
            if row.get("status") == "skipped":
                if said:      # we moved it to Skip and he dragged it back: he wants this house
                    n["put_back_by_you"] += 1
                    if not dry_run:
                        for p in props:
                            conn.execute("INSERT OR REPLACE INTO distress_keeps(property_id, kept_at) VALUES (?,?)", (p["id"], db.iso()))
                        conn.execute("UPDATE outreach SET status='pending_approval' WHERE id=? AND sent_at IS NULL", (row["id"],))
                        conn.execute("DELETE FROM card_decisions WHERE card_gid=? AND decision=?", (t["gid"], DECISION))
                continue
            if row.get("status") != "pending_approval":
                continue
            vs = [(p, verdict(p)) for p in props]
            bad = [(p, v) for p, v in vs if not v["ok"]]
            if not bad:
                continue
            n["cards"] += 1
            what = "; ".join(f"{p.get('street')}: {v['why']}" for p, v in bad)
            if len(bad) < len(vs):
                n["partly"] += 1
                n["moved"].append({"agent": row.get("to_address"), "houses": what, "action": "stays (other house shows distress)"})
                continue
            n["to_skip"] += 1
            n["moved"].append({"agent": row.get("to_address"), "houses": what, "action": "to Skip"})
            if dry_run:
                continue
            record_decision(conn, t["gid"], row["id"], "first_touch", DECISION, asana.comments(t["gid"]))    # not his vote on the email
            conn.execute("UPDATE outreach SET status='skipped' WHERE id=? AND status='pending_approval'", (row["id"],))
            asana.move(t["gid"], a["skip"])
            asana.comment(t["gid"], f"{NOTE} {what}. We only go after distress, so it moved to Skip; the email was never sent and won't "
                                    "be. Drag it back to Fresh Leads if that's wrong and I'll keep the house.")
        except Exception as e:  # noqa: BLE001 — one card failing changes nothing else
            log.warning("distress: card %s: %s", t.get("gid"), e)
            n["errors"] += 1
    return n


def plain(n: dict[str, Any]) -> str:
    out = [f"Distress check: {n.get('candidates', 0)} houses waiting for a first email · show distress {n.get('pass', 0)} · "
           f"do not {n.get('fail', 0)} (read as good shape {n.get('fail_good_shape', 0)}, no distress in the listing {n.get('fail_no_signal', 0)})"]
    for s in n.get("sample") or []:
        out.append(f"  no card: {s}")
    if n.get("skipped"):
        out.append(f"  board: {n['skipped']}")
    else:
        out.append(f"  Fresh Leads cards that fail: {n.get('cards', 0)} · to Skip: {n.get('to_skip', 0)} · one house of two (card stays): "
                   f"{n.get('partly', 0)} · put back by you (kept): {n.get('put_back_by_you', 0)} · errors: {n.get('errors', 0)}")
    for m in (n.get("moved") or [])[:150]:
        out.append(f"  {m['action']:<36} {m['agent']}: {m['houses']}")
    if n.get("error"):
        out.append(f"  WARNING: {n['error']}")
    return "\n".join(out)
