"""Rodrigo's "Titan Warm Leads" board (2026-10-28): agents who really answered, moved there by hand off the Email Approvals
board. Before this the engine never looked at it, so a comment on Lise's card sat unanswered for a day and Peter's card
never got its status (Rodrigo, 2026-10-29: "are we making sure the cron job is ... reading the needs me?").

`WarmBoard` wraps the Asana client for one round: the warm cards are read like lead cards on the approvals board (each
column stands in for its approvals twin), and every move the engine makes on one of them lands in the matching warm column
instead, so the card never jumps back to the approvals board. Reply cards stay on the approvals board (sending happens there)."""
from __future__ import annotations

from typing import Any


def warm_cfg(cfg: Any) -> dict[str, str]:
    return (cfg.get("outreach.asana", {}) or {}).get("warm_leads") or {}


APPROVED_NAME = "Approved · send"


def approved_section(cfg: Any, asana) -> str | None:
    """Rodrigo, 2026-12-10: "we don't have a place where my leads say approved in the warm leads area". The warm board's own
    Approved column (config `warm_leads.approved`, else created once next to Needs Revision). A card he drags there sends its
    NEXT EMAIL at the next send round, exactly like Approved on the MLS board, and comes back to Waiting on the agent."""
    w = warm_cfg(cfg)
    if w.get("approved"):
        return w["approved"]
    cached = getattr(asana, "_warm_approved_gid", None)
    if cached:
        return cached
    try:
        gid = asana.ensure_section(w["project"], APPROVED_NAME, insert_before=w.get("waiting"))
    except Exception:  # noqa: BLE001 — no column means "send it" comments still work as before
        return None
    try:
        asana._warm_approved_gid = gid
    except Exception:  # noqa: BLE001
        pass
    return gid


class WarmBoard:
    def __init__(self, asana, cfg: Any, nm: str, nr: str, sent: str | None, answered: str | None):
        w = dict(warm_cfg(cfg))
        w["approved"] = approved_section(cfg, asana)
        appr = (cfg.get("outreach.asana", {}) or {}).get("approved")
        self._a, self.w = asana, w
        self.to_warm = {k: v for k, v in {nm: w.get("needs_me"), nr: w.get("needs_revision"), sent: w.get("waiting"),
                                          answered: w.get("closed"), appr: w.get("approved")}.items() if k and v}
        self.from_warm = {k: v for k, v in {w.get("needs_me"): nm, w.get("needs_revision"): nr, w.get("waiting"): sent,
                                            w.get("offer_out"): sent, w.get("closed"): answered,
                                            w.get("approved"): appr}.items() if k and v}
        self.here: dict[str, str] = {}      # warm card gid -> the warm column it sits in
        self.loaded = False                 # lead_cards() read at least once this round (so is_warm / move know the warm cards)

    def __getattr__(self, name):
        return getattr(self._a, name)

    def lead_cards(self) -> list[tuple[dict[str, Any], str]]:
        """Every card on the warm board, paired with the approvals column it stands in for."""
        out = []
        self.loaded = True
        for sec, twin in self.from_warm.items():
            for t in self._a.section_tasks(sec):
                self.here[t["gid"]] = sec
                out.append((t, twin))
        return out

    def is_warm(self, task: str) -> bool:
        return task in self.here

    def in_approved(self, task: str) -> bool:
        """He dragged this warm card to the warm board's Approved column."""
        return bool(self.w.get("approved")) and self.here.get(task) == self.w["approved"]

    def move(self, task: str, section: str) -> None:
        if task not in self.here:
            return self._a.move(task, section)
        dest = self.to_warm.get(section, section)
        cur = self.here[task]
        if dest == cur or (cur == self.w.get("offer_out") and dest == self.w.get("waiting")):
            return None                      # already there; a card he put in "Offer out" stays there while we wait on the agent
        self._a.move(task, dest)
        if dest in self.from_warm:
            self.here[task] = dest
        else:
            self.here.pop(task, None)        # sent somewhere else on purpose (e.g. Approved): no longer a warm card

    def offer_out(self, task: str) -> bool:
        """Waiting on the agent with an offer on the table → the "Offer out" column."""
        dest = self.w.get("offer_out")
        if not dest or self.here.get(task) in (None, dest):
            return False
        self._a.move(task, dest)
        self.here[task] = dest
        return True


def wrap(cfg: Any, asana, nm: str, nr: str, sent: str | None, answered: str | None):
    """The client unchanged when no warm board is configured, else a WarmBoard (never wrapped twice)."""
    if isinstance(asana, WarmBoard) or not warm_cfg(cfg).get("project"):
        return asana
    return WarmBoard(asana, cfg, nm, nr, sent, answered)
