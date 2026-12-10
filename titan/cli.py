"""Command line: init-db | run-daily | check-replies | report | status | install-cron | webhook | gmail-auth | doctor | score | value | enrich | outreach"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import config, db
from .llm import LLM, LLMUnavailable
from .util import log, setup_logging, today_et


def build_clients(cfg, conn, need=("apify", "llm", "gmail", "twilio"), interactive: bool = False) -> dict[str, Any]:
    """Construct whichever external clients have credentials. Missing ones are None and get reported, never fatal."""
    out: dict[str, Any] = {"apify": None, "llm": None, "gmail": None, "twilio": None, "missing": []}
    if "apify" in need:
        from .ingest.apify import ApifyClient
        client = ApifyClient(cfg.secret("APIFY_TOKEN"), cfg.get("ingest.apify.timeout_seconds", 900), cfg.path("raw"))
        if cfg.secret("APIFY_TOKEN"):
            out["apify"] = client
        else:
            ok, _ = client.auth_ok()      # a network-layer secret (cloud environment) authenticates without the variable
            if ok:
                out["apify"] = client
            else:
                out["missing"].append("APIFY_TOKEN")
    if "llm" in need:
        try:
            out["llm"] = LLM(cfg, conn)
            if not out["llm"].available:
                out["missing"].append("Claude (no `claude` CLI or API key: using rules fallback)")
        except LLMUnavailable as e:
            out["missing"].append(f"ANTHROPIC_API_KEY ({e})")
    if "gmail" in need:
        token_path = cfg.root / (cfg.secret("GMAIL_TOKEN_JSON") or "secrets/gmail_token.json")
        if cfg.secret("GMAIL_TOKEN_JSON_CONTENT") and not token_path.exists():
            # cloud sessions: the token file's contents live in an environment variable, not on disk
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(cfg.secret("GMAIL_TOKEN_JSON_CONTENT"))
        if (cfg.secret("GMAIL_OAUTH_JSON") or token_path.exists()) and cfg.secret("GMAIL_SENDER"):
            from .outreach.gmail_client import GmailClient, GmailUnavailable
            try:
                out["gmail"] = GmailClient(cfg.root / (cfg.secret("GMAIL_OAUTH_JSON") or "secrets/gmail_oauth_client.json"), token_path,
                                           cfg.secret("GMAIL_SENDER"), cfg.get("operator.sender_name"), interactive=interactive)
            except GmailUnavailable as e:
                out["missing"].append(f"Gmail ({e})")
            except Exception as e:  # noqa: BLE001
                out["missing"].append(f"Gmail ({type(e).__name__}: {e})")
        else:
            out["missing"].append("GMAIL_OAUTH_JSON/GMAIL_SENDER")
    if "twilio" in need:
        if cfg.has("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_MESSAGING_SERVICE_SID"):
            from .outreach.twilio_client import TwilioClient
            cb = (cfg.secret("WEBHOOK_PUBLIC_URL") or "").rstrip("/")
            out["twilio"] = TwilioClient(cfg.secret("TWILIO_ACCOUNT_SID"), cfg.secret("TWILIO_AUTH_TOKEN"), cfg.secret("TWILIO_MESSAGING_SERVICE_SID"),
                                         status_callback=f"{cb}/twilio/status" if cb else None)
        else:
            out["missing"].append("TWILIO_*")
    if out["missing"]:
        log.warning("missing credentials: %s", ", ".join(out["missing"]))
    return out


def _open(cfg):
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    return conn


def cmd_init_db(cfg, args):
    _open(cfg).close()
    print(f"schema ready at {cfg.db_path}")


def cmd_run_daily(cfg, args):
    """A full run (no --steps, no fixture) runs one at a time and leaves a run_daily row: how catch-up knows today ran."""
    if args.steps or args.fixture:
        return _run_daily(cfg, args)
    import fcntl
    from .catch_up import RUN_STEP
    lock_path = cfg.root / "logs" / "run_daily.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"skipped": "a daily run is already going"}))
        return
    conn = _open(cfg)
    rid = db.start_run(conn, RUN_STEP, today_et())
    status = "error"
    try:
        _run_daily(cfg, args)
        status = "ok"
    finally:
        db.finish_run(conn, rid, status)


def cmd_catch_up(cfg, args):
    """What the schedule missed while the Mac slept, in order: the daily run, then the morning report."""
    from .catch_up import due
    todo = due(_open(cfg), cfg)
    print(json.dumps({"catch_up": todo}))
    if "run_daily" in todo:
        cmd_run_daily(cfg, argparse.Namespace(steps=None, fixture=None, comps_fixture=None, offline=False, force=False))
        todo = due(_open(cfg), cfg)
    if "report" in todo:
        cmd_report(cfg, argparse.Namespace(no_email=False, print=False))


def _run_daily(cfg, args):
    from .enrich import Enricher
    from .ingest.pipeline import ingest
    from .outreach.send import run_outreach
    from .ranking import rerank
    from .scoring import run_scoring
    from .valuation import apify_comps_fn, run_valuation
    conn = _open(cfg)
    c = build_clients(cfg, conn)
    summary: dict[str, Any] = {"date": today_et(), "missing": c["missing"]}
    steps = args.steps.split(",") if args.steps else ["ingest", "board_clean", "product_clean", "condition", "score", "value", "comps", "learn", "enrich", "backup", "follow_ups", "outreach"]
    fixture = Path(args.fixture) if args.fixture else None
    try:
        if "ingest" in steps and cfg.get("ingest.paused") and not fixture:
            # Rodrigo, 2026-10-26: no new listings for the agent-email strategy until we've worked the ones we have
            summary["ingest"] = {"paused": "ingest.paused is on in config.yaml: no new listings; working the ones we have"}
        elif "ingest" in steps:
            summary["ingest"] = ingest(conn, cfg, c["apify"], fixture=fixture)
    except Exception as e:  # noqa: BLE001 — a dead scrape must not block scoring of what we already have
        log.exception("ingest failed: %s", e)
        summary["ingest"] = {"error": str(e)}
    if "board_clean" in steps and not args.offline and not fixture:
        # Rodrigo, 2026-11-12: Fresh Leads houses that went under contract / sold / off market leave the board every morning
        from .board_clean import run as board_clean
        try:
            summary["board_clean"] = {k: v for k, v in board_clean(conn, cfg, _asana(cfg)).items() if k != "gone"}
        except Exception as e:  # noqa: BLE001 — a clean-up must never stop the run
            log.exception("board clean failed: %s", e)
            summary["board_clean"] = {"error": str(e)}
    if "product_clean" in steps and not args.offline and not fixture:
        # Rodrigo, 2026-11-18: no 55+ communities, no townhouses: their cards leave the board
        from .product_clean import run as product_clean
        try:
            summary["product_clean"] = {k: v for k, v in product_clean(conn, cfg, _asana(cfg)).items() if k != "moved"}
        except Exception as e:  # noqa: BLE001 — a clean-up must never stop the run
            log.exception("product clean failed: %s", e)
            summary["product_clean"] = {"error": str(e)}
    if "condition" in steps and not args.offline and not fixture and cfg.get("condition.daily", True):
        # Rodrigo, 2026-11-18: Claude looks at the listing photos; freshly renovated / really good houses never reach Fresh Leads
        from .condition import run as condition_check
        try:
            summary["condition"] = {k: v for k, v in condition_check(conn, cfg, _asana(cfg), c["llm"]).items() if k != "dropped"}
        except Exception as e:  # noqa: BLE001 — a check must never stop the run
            log.exception("condition check failed: %s", e)
            summary["condition"] = {"error": str(e)}
    if "score" in steps:
        summary["score"] = run_scoring(conn, cfg, c["llm"], force=args.force)
    comps_fn = None
    if "value" in steps or "comps" in steps:
        if args.comps_fixture:
            comps = json.loads(Path(args.comps_fixture).read_text())
            comps_fn = lambda p: comps  # noqa: E731
        elif cfg.get("valuation.comps_source", "homeharvest") == "homeharvest":
            from .ingest.homeharvest_src import comps_fn as hh_comps_fn
            comps_fn = hh_comps_fn(cfg, conn)
        elif c["apify"]:
            comps_fn = apify_comps_fn(cfg, c["apify"], conn)
    if "value" in steps:
        summary["value"] = run_valuation(conn, cfg, comps_fn)
        summary["rank"] = rerank(conn, cfg)
    if "comps" in steps:
        # the daily comp-quality loop (Rodrigo, 2026-10-28): back-test on real sales, tune, re-value his houses, Claude review
        from .comps_loop import run as comps_loop
        try:
            summary["comps"] = {k: v for k, v in comps_loop(conn, cfg, comps_fn, c["llm"], asana=_asana(cfg)).items()
                                if k in ("pools", "baseline", "tuned", "adopted", "working_set", "claude_reviews", "posted", "grades")}
        except Exception as e:  # noqa: BLE001 — the loop improves numbers; it must never stop the run
            log.exception("comps loop failed: %s", e)
            summary["comps"] = {"error": str(e)}
    if "learn" in steps and not fixture:
        # the daily learning loop (Rodrigo, 2026-11-12): his skips / edits / approvals, the answers and the offers → order + playbook
        from .learn_loop import run as learn_loop
        try:
            out = learn_loop(conn, cfg, c["llm"], asana=None if args.offline else _asana(cfg))
            summary["learn"] = {k: out.get(k) for k in ("skipped", "emails_studied", "weights", "rules_added", "rules_active", "proposals_posted",
                                                        "applied", "claude") if out.get(k) not in (None, [], "")}
        except Exception as e:  # noqa: BLE001 — the loop improves the engine; it must never stop the run
            log.exception("learn loop failed: %s", e)
            summary["learn"] = {"error": str(e)}
    if "enrich" in steps:
        if args.offline:
            summary["enrich"] = {"skipped": "offline"}
        else:
            summary["enrich"] = Enricher(cfg, conn).run()
    if "backup" in steps and not args.offline and not fixture:
        # the backup lane (Rodrigo, 2026-11-12): houses that fit and are under contract → backup email, check-ins, back-on-market watch
        from .backup_lane import run as backup_lane
        try:
            out = backup_lane(conn, cfg, _asana(cfg), c["llm"])
            (out.get("emails") or {}).pop("list", None)
            summary["backup"] = out
        except Exception as e:  # noqa: BLE001 — the lane must never stop the run
            log.exception("backup lane failed: %s", e)
            summary["backup"] = {"error": str(e)}
    if "follow_ups" in steps and not args.offline and not fixture and cfg.get("outreach.follow_up.auto_send"):
        # the follow-up sequence (Rodrigo, 2026-11-16): the next due follow-up to every silent agent whose house is still for sale
        from .board_clean import homeharvest_lookup
        from .follow_up import post_follow_ups
        try:
            out = post_follow_ups(conn, cfg, _asana(cfg), c["llm"], limit=int(cfg.get("outreach.follow_up.max_per_run", 25)),
                                  approve=True, lookup=homeharvest_lookup(cfg))
            out.pop("cards", None)
            summary["follow_ups"] = out
        except Exception as e:  # noqa: BLE001 — never stops the run
            log.exception("follow-ups failed: %s", e)
            summary["follow_ups"] = {"error": str(e)}
    if "outreach" in steps:
        summary["outreach"] = run_outreach(conn, cfg, c["llm"], c["gmail"], c["twilio"], asana=_asana(cfg))
    sched = str(cfg.get("commercial.schedule") or "manual")
    # "daily" = every morning; a date ("2026-11-19") = that one morning only (Rodrigo, 2026-11-18: "do another search … tomorrow")
    due = sched == "daily" or (sched == today_et() and not conn.execute(
        "SELECT 1 FROM commercial_runs WHERE run_date=? AND kind='full'", (today_et(),)).fetchone())
    if "commercial" in steps or (not args.steps and due and cfg.get("commercial.enabled")):
        # the 1031 buyer screen (2026-11-08): only when Rodrigo scheduled it (it spends Apify credit)
        from .commercial.run import run as commercial_run
        try:
            out = commercial_run(conn, cfg, c["apify"], asana=_asana(cfg), gmail=c["gmail"], full_pull=True, email=True)
            out.pop("ranked", None)
            summary["commercial"] = out
            if cfg.get("commercial.outreach.build_queue_after_pull", True):
                # the no-cap question for every new in-box broker; the approvals rounds send it at the commercial pace
                from .commercial.blast import build_queue
                q = build_queue(conn, cfg)
                summary["commercial"]["queued"] = {"brokers": len(q), "listings": sum(len(e["listing_ids"]) for e in q)}
        except Exception as e:  # noqa: BLE001
            log.exception("commercial screen failed: %s", e)
            summary["commercial"] = {"error": str(e)}
    from .dashboard_sync import sync as sync_dashboard
    summary["dashboard"] = sync_dashboard(conn, cfg, include_connections=True)
    print(json.dumps(summary, indent=2, default=str))
    print(plain_summary(conn, summary))


def plain_summary(conn, summary: dict[str, Any], top: int = 10) -> str:
    """The last lines of every run, in plain words: what came in, and the best leads with the offer and the agent."""
    out = ["", "=" * 70, f"RUN SUMMARY {summary.get('date', '')}"]
    ing = summary.get("ingest") or {}
    if ing.get("paused"):
        out.append("New listings PAUSED (ingest.paused in config.yaml): emailing and offering on the listings we already have")
    elif ing.get("error"):
        out.append(f"Scrape failed: {ing['error'][:200]}")
    elif ing:
        for name, st in (ing.get("sources") or {}).items():
            out.append(f"  {name:<12} " + (f"{st.get('count', ing.get('seen', 0))} listings" if st.get("ok") else f"FAILED: {str(st.get('error'))[:120]}"))
        out.append(f"  kept {ing.get('kept', 0)} of {ing.get('seen', 0)} (new {ing.get('new', 0)}), filtered out {ing.get('filtered', 0)}")
    bc = summary.get("board_clean") or {}
    if bc.get("cards"):
        out.append(f"  Fresh Leads clean-up: {bc.get('to_skip', 0)} card(s) moved to Skip (house under contract / sold / off market), "
                   f"{bc.get('checked', 0)} houses looked up" + (f" · {bc['warning']}" if bc.get("warning") else ""))
    sc = summary.get("score") or {}
    if sc:
        out.append(f"  scored {sc.get('scored', 0)} (Claude {sc.get('claude', 0)}, rules {sc.get('rules', 0)}), cost ${sc.get('llm_cost_usd', 0):.2f}")
        if sc.get("excluded_reo_short_sale"):
            out.append(f"  removed {sc['excluded_reo_short_sale']} REO / short sale listings")
        if sc.get("claude_failed"):
            out.append(f"  WARNING: {sc['claude_failed']} Claude scoring calls failed. " + (sc.get("warning") or "See logs/titan.log."))
    if sc.get("claude_cap_reached"):
        out.append("  Claude cap reached this run (scoring.max_claude_calls_per_run); the rest are scored on the next runs")
    counts = dict(conn.execute("SELECT rating, COUNT(*) FROM valuations GROUP BY rating").fetchall())
    lanes = dict(conn.execute("SELECT COALESCE(lane,'?'), COUNT(*) FROM valuations GROUP BY lane").fetchall())
    ideal_n = conn.execute("SELECT COUNT(*) FROM valuations v JOIN properties p ON p.id=v.property_id WHERE v.lane='SITTING' "
                           "AND (p.price_cuts > 0 OR p.back_on_market)").fetchone()[0]
    out.append(f"  targets: sitting 60+ days {lanes.get('SITTING', 0)} (with price drops / back on market: {ideal_n}) · "
               f"fresh deals {lanes.get('FRESH_DEAL', 0)} · watching {lanes.get('WATCH', 0)}")
    out.append(f"  ratings: HOT {counts.get('HOT', 0)} · WARM {counts.get('WARM', 0)} · COLD {counts.get('COLD', 0)}")
    rows = conn.execute(
        "SELECT p.street, p.city, v.rating, v.list_price, v.offer_price, v.arv, s.score, a.name, a.email, v.lane, p.days_on_market "
        "FROM valuations v JOIN properties p ON p.id=v.property_id JOIN scores s ON s.property_id=p.id "
        "LEFT JOIN agents a ON a.id=p.agent_id WHERE v.rating IN ('HOT','WARM') "
        "ORDER BY CASE v.rating WHEN 'HOT' THEN 0 ELSE 1 END, CASE v.lane WHEN 'FRESH_DEAL' THEN 0 WHEN 'SITTING' THEN 1 ELSE 2 END, "
        "s.score DESC LIMIT ?", (top,)).fetchall()
    if rows:
        out.append(f"  best {len(rows)}:")
        for r in rows:
            out.append(f"   {r[2]:<4} {(r[9] or ''):<10} {r[10] if r[10] is not None else '?'}d  {r[0]}, {r[1]}  list ${r[3] or 0:,}  ARV ${r[5] or 0:,}  score {r[6]}"
                       f"  agent {r[7] or '-'} {r[8] or '(no email yet)'}")
    else:
        out.append("  no HOT or WARM leads this run")
    out.append("Next: upload reports/dashboard.json to Claude so it can review these and write the Gmail drafts.")
    out.append("=" * 70)
    return "\n".join(out)


def cmd_check_replies(cfg, args):
    from .replies.inbox import check_replies
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("llm", "gmail", "twilio"))
    res = check_replies(conn, cfg, c["gmail"], c["llm"], c["twilio"])
    asana = _asana(cfg)
    if asana is not None:   # every reply shows up on the agent's Asana card (conversations mirror)
        from .end_of_day import track_board
        res["board_watch"] = track_board(conn, cfg, asana)      # where every card sits: how the evening report sees deletes
        from .conversations import mirror_replies
        res["asana_mirror"] = mirror_replies(conn, cfg, asana)
        from .replies.writer import draft_reply_cards
        res["reply_cards"] = draft_reply_cards(conn, cfg, asana, c["llm"])     # stage 3: Charles drafts his answer as a card
        from .conversations import lead_board
        res["lead_board"] = lead_board(conn, cfg, asana)
    if cfg.get("commercial.enabled") and cfg.get("commercial.asana.project"):   # 2026-11-09: brokers' answers + the books they send
        from .commercial.outreach import poll_om_replies
        from .commercial.working import wrap as working_board
        asana = working_board(cfg, asana)          # 2026-11-10: the 1031 board and Titan 1031 · Working Deals seen as one board
        try:
            res["om_replies"] = poll_om_replies(conn, cfg, c["gmail"], asana)
        except Exception as e:  # noqa: BLE001
            log.exception("om replies failed: %s", e)
            res["om_replies"] = {"error": str(e)[:200]}
        try:     # 2026-11-18: documents the broker linked instead of attaching are opened and filed before the read
            from .commercial.link_files import pull_link_files
            res["link_files"] = pull_link_files(conn, cfg, asana, c["llm"])
        except Exception as e:  # noqa: BLE001
            log.exception("link files failed: %s", e)
            res["link_files"] = {"error": str(e)[:200]}
        from .commercial.books_review import review_pending, send_approved_replies, triage_inbox
        try:     # Rodrigo, 2026-11-09: "I need everything to be read for me": every answer + its books, read on the card
            res["books_review"] = review_pending(conn, cfg, asana, c["llm"])
            res["om_reply_sends"] = send_approved_replies(conn, cfg, asana, c["gmail"])
            res["om_triage"] = triage_inbox(conn, cfg, asana, c["gmail"])       # forward what needs him, archive what does not fit
            from .commercial.closeout import clear_not_fit
            res["not_fit_cleared"] = clear_not_fit(conn, cfg, asana, c["gmail"], llm=c["llm"])  # pass email, then the card leaves the board
        except Exception as e:  # noqa: BLE001
            log.exception("books review failed: %s", e)
            res["books_review"] = {"error": str(e)[:200]}
    from .end_of_day import maybe_send
    res["end_of_day"] = maybe_send(conn, cfg, c["gmail"], asana)    # once a day, the first run after 7pm ET
    from .catch_up import due as missed, start_background
    try:     # the Mac slept through 5:30am / 7am: run what was missed, in the background (Rodrigo, 2026-10-30)
        todo = missed(conn, cfg)
        res["catch_up"] = todo if start_background(cfg, todo) else None
    except Exception as e:  # noqa: BLE001
        log.exception("catch-up: %s", e)
        res["catch_up"] = {"error": str(e)[:200]}
    from .dashboard_sync import sync as sync_dashboard
    res["dashboard"] = sync_dashboard(conn, cfg)
    from .activity import sync as live_board
    res["live_board"] = live_board(conn, cfg, _asana(cfg))     # the house boards' own client (asana above may be the 1031 wrapper)
    conn.commit()
    print(json.dumps(res, indent=2))


def cmd_report(cfg, args):
    from .report import build_report, run_report
    conn = _open(cfg)
    gmail = None if args.no_email else build_clients(cfg, conn, need=("gmail",))["gmail"]
    path = run_report(conn, cfg, gmail)
    from .dashboard_sync import sync as sync_dashboard
    sync_dashboard(conn, cfg, include_connections=True)
    print(path)
    if args.print:
        print(build_report(conn, cfg))


def cmd_end_of_day(cfg, args):
    """Tonight's end-of-day report now (Rodrigo, 2026-10-29): moves off Fresh Leads, deletes, calls (best guess), emails,
    replies, numbers, the 25-a-day goal. The 7pm one still goes out on its own."""
    from .end_of_day import build_text, collect, run
    conn = _open(cfg)
    asana = _asana(cfg)
    day = args.date or today_et()
    if args.print:
        print(build_text(collect(conn, cfg, asana, day)))
        return
    gmail = None if args.no_email else build_clients(cfg, conn, need=("gmail",))["gmail"]
    print(json.dumps(run(conn, cfg, gmail, asana, day, send=not args.no_email, by_hand=True), indent=2))


def cmd_status(cfg, args):
    from .status import render
    print(render(_open(cfg), cfg, today_et()))


def cmd_install_cron(cfg, args):
    py = Path(sys.executable)
    root = cfg.root
    w = cfg["outreach"]["sms_window"]
    lines = [
        "# --- titan lead engine (managed by `make install-cron`) ---",
        f"CRON_TZ={w.get('timezone', 'America/New_York')}",
        f"PATH={Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        f"*/10 * * * * cd {root} && git pull -q --ff-only >> {root}/logs/cron.log 2>&1 && {py} -m pip install -q -r requirements.txt >> {root}/logs/cron.log 2>&1   # self-update: merged fixes land without anyone at the Mac",
        f"30 5 * * 1-5 cd {root} && /usr/bin/caffeinate -i {py} -m titan.cli run-daily >> {root}/logs/cron.log 2>&1   # Mon-Fri only (Rodrigo, 2026-12-09: \"run daily, minus Sat/Sun\")",
        f"*/15 * * * * cd {root} && {py} -m titan.cli check-replies >> {root}/logs/cron.log 2>&1",
        f"*/20 8-17 * * * cd {root} && {py} -m titan.cli approvals --jitter 600 >> {root}/logs/cron.log 2>&1   # Asana-approved emails, spread out",
        f"*/5 8-19 * * * cd {root} && {py} -m titan.cli comments >> {root}/logs/cron.log 2>&1   # his card comments only: rewrites, numbers, offer drafts; sends nothing",
        f"0 {cfg.get('report.hour_et', 7)} * * * cd {root} && {py} -m titan.cli report >> {root}/logs/cron.log 2>&1",
        f"5 {w['start_hour']} * * 1-5 cd {root} && {py} -m titan.cli run-daily --steps outreach >> {root}/logs/cron.log 2>&1   # second outreach pass inside the SMS window",
        "# --- end titan ---",
    ]
    block = "\n".join(lines)
    if args.dry_run:
        print(block)
        return
    import subprocess
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    existing = cur.stdout if cur.returncode == 0 else ""
    if "# --- titan lead engine" in existing:
        pre = existing.split("# --- titan lead engine")[0]
        post = existing.split("# --- end titan ---")[-1]
        existing = pre + post.lstrip("\n")
    new = existing.rstrip("\n") + ("\n" if existing.strip() else "") + block + "\n"
    subprocess.run(["crontab", "-"], input=new, text=True, check=True)
    print("crontab updated:\n" + block)


def cmd_webhook(cfg, args):
    import uvicorn
    from .webhook import build_app
    uvicorn.run(build_app(cfg), host=args.host, port=args.port)


def cmd_dashboard(cfg, args):
    from .dashboard_local import serve
    serve(cfg, port=args.port, open_browser=not args.no_open)


def cmd_sync_dashboard(cfg, args):
    from .dashboard_sync import sync as sync_dashboard
    print(json.dumps(sync_dashboard(_open(cfg), cfg, include_connections=not args.fast), indent=2))


def cmd_live_board(cfg, args):
    """The live board now: read the card moves, rebuild the hourly numbers, upload. --print shows today's hours in the terminal."""
    from .activity import sync as live_board
    conn = _open(cfg)
    res = live_board(conn, cfg, _asana(cfg), force=True)
    conn.commit()
    print(json.dumps(res, indent=2, default=str))
    if args.print:
        data = json.loads((cfg.path("reports") / "activity.json").read_text())
        d = data["days"][-1]
        print(f"\n{d['date']} (Eastern)   emails  approved  skipped  offers  worked  replies")
        for h in d["hours"]:
            if any(h[k] for k in ("emails", "approved", "skipped", "offers", "worked", "replies")):
                print(f"  {h['h']:02d}:00            {h['emails']:>6}  {h['approved']:>8}  {h['skipped']:>7}  {h['offers']:>6}  {h['worked']:>6}  {h['replies']:>7}")
        t = d["totals"]
        print(f"  day              {t['emails']:>6}  {t['approved']:>8}  {t['skipped']:>7}  {t['offers']:>6}  {t['worked']:>6}  {t['replies']:>7}")


def cmd_mls_shortlist(cfg, args):
    from .ingest import mls_csv
    from .shortlist import rank, write
    src = Path(args.csv)
    rows = rank(mls_csv.parse_file(src), cfg)
    out = Path(args.out) if args.out else cfg.root / "reports" / f"mls_shortlist_{today_et()}.csv"
    paste = write(rows, out, args.paste)
    print(f"{len(rows)} listings pass the filters → {out}\nTop {args.paste} MLS numbers for Matrix (paste into MLS # search): {paste}")
    for r in rows[:15]:
        print(f"{r['rank']:>3}. {r['points']:>5}  {r['mls']}  {r['address']}, {r['county']}  ${r['price']:,}  {r['why']}")


def cmd_scrape_test(cfg, args):
    """Small live HomeHarvest pull (one ZIP or city) so the Mac can confirm realtor.com answers before a full run."""
    from .ingest import homeharvest_src, realtor
    from .ingest.normalize import passes_filters
    try:
        scrape = homeharvest_src._scraper()
    except ImportError:
        print("HomeHarvest is not installed. Run: make setup")
        sys.exit(1)
    m = cfg["market"]
    try:
        items = scrape(args.location, listing_type="for_sale", return_type="raw", property_type=homeharvest_src._types(cfg),
                       price_min=m["price_min"], price_max=m["price_max"], past_days=m["lookback_days"], limit=args.limit,
                       exclude_pending=True, extra_property_data=True)
    except Exception as e:  # noqa: BLE001
        print(f"FAILED: realtor.com did not answer ({type(e).__name__}: {e}).\nIf this is a cloud computer, that is expected: run it on the Mac.")
        sys.exit(1)
    ls = [l for l in (realtor.map_item(i) for i in items) if l]
    kept = [l for l in ls if passes_filters(l, cfg)[0]]
    with_email = sum(1 for l in ls if l.agent_email)
    print(f"OK: {len(items)} listings from realtor.com, {len(ls)} read, {len(kept)} pass your filters, {with_email} have an agent email.")
    for l in ls[:10]:
        print(f"  ${l.list_price or 0:>9,}  {l.street}, {l.city}  agent: {l.agent_name or '-'} {l.agent_email or ''}")


def cmd_approve_offer(cfg, args):
    from .approve import approve_offer
    conn = _open(cfg)
    gmail = build_clients(cfg, conn, need=("gmail",))["gmail"]
    res = approve_offer(conn, cfg, args.property_id, args.price, gmail, args.note)
    print(json.dumps(res, indent=2))
    print("Draft only: read it in Gmail (Titan/Review) or the file above, then send it yourself." if res["status"] == "draft" else "")


def cmd_offers(cfg, args):
    from .offers import all_offers, export_csv, offer_stats, set_status, sync_offers
    conn = _open(cfg)
    if args.offer_id is not None:
        o = set_status(conn, args.offer_id, args.status or "", args.note)
        print(f"Offer #{o['id']} ({o['street']}, ${o['price']:,}) is now {o['status']}.")
        return
    sync_offers(conn, cfg)
    offers = all_offers(conn)
    if not offers:
        print("No offers sent yet.")
        return
    for o in offers:
        pct = f"{o['pct_of_list']:.0f}% of list" if o["pct_of_list"] else "list ?"
        print(f"#{o['id']:<3} {o['sent_at'][:10]}  {o['street']}, {o['city']}  ${o['price']:,} ({pct})  {o['status']}  "
              f"{o.get('agent_name') or ''}" + (f"  · {o['note']}" if o.get("note") else ""))
    s = offer_stats(conn)
    print(f"\n{s['offers']} offers · median {s['median_pct_of_list']}% of list · {s['by_status']['COUNTERED']} countered · "
          f"{s['by_status']['ACCEPTED'] + s['by_status']['UNDER_CONTRACT'] + s['by_status']['CLOSED']} accepted · {s['by_status']['REJECTED']} rejected")
    print(f"Spreadsheet for the main board: {export_csv(conn, cfg.path('reports') / 'offers.csv')}")


def cmd_review_queue(cfg, args):
    from .review import pending
    files = pending(cfg)
    if not files:
        print("No leads waiting for review.")
    for f in files:
        print(f"\n{'=' * 70}\n{f}\n{'=' * 70}\n{f.read_text()}")


def cmd_score_test(cfg, args):
    """Score 3 stored listings through the configured provider and show the result (checks the Claude Code plan path)."""
    from .scoring import score_llm_batch
    conn = _open(cfg)
    llm = LLM(cfg, conn)
    print(f"provider: {llm.provider}" + ("  (Claude Code plan, no API spend)" if llm.provider == "claude_code" else ""))
    if not llm.scoring_available:
        print("Claude is not available: install/log in to Claude Code (`claude` then /login), then retry.")
        sys.exit(1)
    rows = [db.row_to_dict(r) for r in conn.execute("SELECT * FROM properties WHERE remarks != '' AND lead_status != 'EXCLUDED' "
                                                     "ORDER BY days_on_market DESC LIMIT 3")]
    if not rows:
        print("No stored listings yet: run `make run-daily` (or the ingest step) first.")
        sys.exit(1)
    res = score_llm_batch(llm, rows, cfg.get("scoring.signals", {}), cfg.get("scoring.negatives", {}))
    for p in rows:
        r = res.get(p["id"])
        print(f"- {p['street']}, {p['city']} ({p.get('days_on_market')}d): " +
              (f"score {r['score']} · {r['summary']}" if r else f"no result ({llm.last_error or 'see logs'})"))
    print("OK" if res else "FAILED")
    # This test runs in Terminal, which uses the Mac keychain login. Cron can't, so it needs the saved token.
    if llm.provider == "claude_code" and not cfg.secret("CLAUDE_CODE_OAUTH_TOKEN"):
        print("BUT the background jobs (cron) are NOT logged in: CLAUDE_CODE_OAUTH_TOKEN is missing from .env, so Asana will "
              "keep saying 'Not logged in'. Fix: `make claude-login`")
    elif llm.provider == "claude_code":
        print("background jobs (cron): logged in (CLAUDE_CODE_OAUTH_TOKEN saved in .env)")


def _asana(cfg):
    if cfg.get("outreach.approval") == "asana" and cfg.secret("ASANA_TOKEN"):
        from .asana import Asana
        return Asana(cfg.secret("ASANA_TOKEN"))
    return None


def cmd_clean_board(cfg, args):
    """Fresh Leads clean-up now (Rodrigo, 2026-11-12): houses gone pending / sold / off market → card to Skip. --list only prints."""
    from .board_clean import plain, run
    asana = _asana(cfg)
    if not asana:
        print("No Asana token (ASANA_TOKEN in .env): nothing to clean.")
        return
    n = run(_open(cfg), cfg, asana, dry_run=args.list)
    print(plain(n) + ("\n(--list: nothing moved)" if args.list else ""))


def cmd_product_clean(cfg, args):
    """55+ / townhouse clean-up now (Rodrigo, 2026-11-18): those houses are ruled out and their cards leave the board. --list prints only."""
    from .product_clean import plain, run
    asana = _asana(cfg)
    if not asana:
        print("No Asana token (ASANA_TOKEN in .env): the houses are ruled out in the database, the board is not touched.")
    n = run(_open(cfg), cfg, asana, dry_run=args.list)
    print(plain(n) + ("\n(--list: nothing moved)" if args.list else ""))


def cmd_condition_check(cfg, args):
    """Photo condition check now (Rodrigo, 2026-11-18): Fresh Leads cards first, then the houses outreach would card next.
    --list looks and prints but moves nothing; --all does the whole board in one go; --limit N houses."""
    from .condition import plain, run
    conn = _open(cfg)
    c = build_clients(cfg, conn)
    n = run(conn, cfg, _asana(cfg), c["llm"], dry_run=args.list, limit=5000 if args.all else args.limit)
    print(plain(n) + ("\n(--list: nothing moved)" if args.list else ""))


def cmd_comps_loop(cfg, args):
    """The daily comp-quality loop by hand: back-test the comp rules on real sales, tune, re-value the houses on the board,
    Claude reviews the comp sets (capped), prints what changed."""
    from .comps_loop import run, summary_lines
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("llm",))
    comps_fn = None
    if cfg.get("valuation.comps_source", "homeharvest") == "homeharvest":
        try:
            import homeharvest  # noqa: F401
            from .ingest.homeharvest_src import comps_fn as hh_comps_fn
            comps_fn = hh_comps_fn(cfg, conn)
        except ImportError:
            print("HomeHarvest is not installed here (cloud?): re-valuing from the stored sales only, no fresh pull.")
    out = run(conn, cfg, comps_fn, c["llm"], asana=_asana(cfg) if not args.no_asana else None,
              tune_params=not args.no_tune, review=not args.no_claude)
    conn.commit()
    b, t = out.get("baseline") or {}, out.get("tuned") or {}
    print(f"sold pools: {out.get('pools', 0)} ZIPs · test sales: {b.get('n', 0)} · error now {b.get('mdape')}% "
          f"(within 10%: {b.get('within_10_pct')}%)" + (f" · tuned to {t.get('mdape')}% ({'kept' if out.get('adopted') else 'not kept'})" if t else ""))
    from .comps_loop import arv_test_words
    if arv_test_words(out.get("arv_test")):
        print(arv_test_words(out["arv_test"]))
    print(f"houses re-valued: {out.get('working_set', 0)} · ARV changes: {len(out.get('changes') or [])} · Claude reviews: {out.get('claude_reviews', 0)} "
          f"· card comments: {out.get('posted', 0)} · grades on HOT/WARM: {out.get('grades')}")
    for ch in (out.get("changes") or [])[:10]:
        print(f"  {ch['street']}, {ch['city']}: ${ch['old_arv'] or 0:,} -> ${ch['new_arv']:,} ({ch['old_grade']} -> {ch['new_grade']})")
    for r in (out.get("review_notes") or [])[:10]:
        print(f"  Claude · {r['street']}: {r['note'][:200]}")
    print()
    print("\n".join(summary_lines(conn, cfg)))


def cmd_comps_vs_me(cfg, args):
    """The engine's numbers next to the prices Rodrigo set himself. Reads only; writes reports/comps_vs_me.csv."""
    from .comps_loop import versus, versus_csv, versus_lines
    conn = _open(cfg)
    out = versus(conn)
    print("\n".join(versus_lines(out)))
    if out["rows"]:
        print("\nSaved: " + versus_csv(cfg, out))


def cmd_backup_lane(cfg, args):
    """The backup lane by hand: find houses that fit and are under contract, write the backup emails (cards in Fresh Leads),
    draft the check-ins, watch for sold / back on the market. --list prints what it would do and changes nothing."""
    from .backup_lane import run, summary_lines
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("llm",))
    out = run(conn, cfg, _asana(cfg), c["llm"], dry_run=args.list)
    conn.commit()
    if out.get("skipped"):
        print(out["skipped"])
        return
    if not out.get("lookups"):
        print("No realtor.com lookups here (HomeHarvest only runs on the Mac): working from what the database already knows.")
    e = out.get("emails") or {}
    for x in e.get("list") or []:
        print(f"  ready: {x['street']}, {x['city']} · {x['agent']} · pending since about {x['pending_since']} ({x['source']})")
    for x in (out.get("watch") or {}).get("back_on_market") or []:
        print(f"  BACK ON THE MARKET: {x['street']}, {x['city']} · call {x['agent']} {x['phone'] or ''}")
    print(f"lane: {out.get('lane')} · found: {out.get('found')} · emails: { {k: v for k, v in e.items() if k != 'list'} } · check-ins: {out.get('check_ins')}")
    print("\n".join(summary_lines(conn, cfg)) + ("\n(--list: nothing changed)" if args.list else ""))


def cmd_learn_loop(cfg, args):
    """The daily learning loop by hand: what Rodrigo skipped / changed / approved, which emails got answers, the offers →
    the outreach order and the writer's playbook. --no-claude measures only; --list prints the last result."""
    from .learn_loop import active_rules, load_prefs, run, summary_lines
    conn = _open(cfg)
    if not args.list:
        c = build_clients(cfg, conn, need=("llm",))
        out = run(conn, cfg, c["llm"], asana=None if args.no_asana else _asana(cfg), use_claude=not args.no_claude, force=True)
        conn.commit()
        if out.get("skipped"):
            print(out["skipped"])
        for d in out.get("rules_dropped") or []:
            print(f"rule not adopted: {d['rule']}  ({d['why']})")
    print("\n".join(summary_lines(conn, cfg)) or "The loop has not run yet.")
    rules = active_rules(conn)
    print(f"\nPlaybook ({len(rules)} rule(s) in every writer prompt):")
    for r in rules:
        print(f"  {r['id']}. [{r['applies_to']}] {r['rule']}  (since {r['created_at'][:10]})")
    p = load_prefs(cfg)
    w = sorted((p.get("weights") or {}).items(), key=lambda kv: -kv[1])
    print(f"\nOutreach order ({len(w)} learned weight(s); + goes first, - goes last):")
    for k, v in (w if len(w) <= 16 else w[:8] + [("...", 0)] + w[-8:]):
        print(f"  {v:+.2f}  {k}" if k != "..." else "  ...")
    if p.get("blocked"):
        print("\nNo first emails for (you approved): " + ", ".join(p["blocked"]))


def _round_lock(cfg, wait_s: int = 0):
    """One board round at a time (the full approvals round and the comments pass share it). None = someone else has it."""
    import fcntl
    import time
    lock_path = cfg.root / "logs" / "approvals.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "w")
    until = time.time() + wait_s
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except OSError:
            if time.time() >= until:
                lock.close()
                return None
            time.sleep(5)


def cmd_comments(cfg, args):
    """Every 5 minutes, 8am to 8pm (Rodrigo, 2026-11-23: "I need it to be read faster so I can send out more offers, faster"):
    ONLY his comments are read: rewrites, numbers / bottom line / offer drafts, questions, on the house boards and the 1031
    boards. It sends nothing to an agent or broker and moves nothing into the send pace: what he approves still goes out with
    the full approvals round (every 20 minutes, inside the send window)."""
    from .approvals import sync_feedback
    conn = _open(cfg)
    asana = _asana(cfg)
    if asana is None:
        print("ASANA_TOKEN missing in .env (Asana → My settings → Apps → Developer apps → Personal access token)")
        sys.exit(1)
    lock = _round_lock(cfg)
    if lock is None:
        print(json.dumps({"skipped": "a board round is running; it reads the comments itself"}))
        return
    c = build_clients(cfg, conn, need=("llm", "gmail"))
    out: dict[str, Any] = {}

    def stage(name, fn):
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001 — the next stage still runs; the next pass retries this one
            log.exception("comments stage %s failed: %s", name, e)
            out[name] = {"error": str(e)[:200]}

    stage("feedback", lambda: sync_feedback(conn, cfg, asana, c["llm"], c["gmail"]))   # gmail here only sends HIM a test copy when he asks
    from .answers import refresh_layout as next_email_layout
    stage("next_email_layout", lambda: next_email_layout(conn, cfg, asana))   # 2026-11-30: cards with a NEXT EMAIL waiting, redrawn once in the short-list layout
    from .tidy import slim_cards
    stage("card_slim", lambda: slim_cards(conn, cfg, asana))   # 2026-11-30: older email pictures off every card, once each (120 a pass)
    conn.commit()
    from .follow_up_column import work as follow_up_column
    if cfg.get("outreach.follow_up.auto_send"):
        from .board_clean import homeharvest_lookup
        from .follow_up import release_waiting
        stage("follow_up_release", lambda: release_waiting(conn, cfg, asana, lookup=homeharvest_lookup(cfg)))   # 2026-12-07: template follow-ups held only by an unreachable reader
    stage("follow_up_column", lambda: follow_up_column(conn, cfg, asana, c["llm"]))   # 2026-11-24: his Follow Up column (writes; sending stays with the round)
    conn.commit()
    if cfg.get("commercial.enabled") and cfg.get("commercial.asana.project"):
        from .commercial.card_files import pull_card_files
        from .commercial.card_notes import handle_notes
        from .commercial.working import wrap as working_board
        casana = working_board(cfg, asana)
        stage("card_files", lambda: pull_card_files(conn, cfg, casana, c["llm"]))   # files first, same order as the full round
        stage("om_notes", lambda: handle_notes(conn, cfg, casana, c["llm"]))
        conn.commit()
    from .activity import sync as live_board
    stage("live_board", lambda: live_board(conn, cfg, asana))   # 2026-11-30: the website's hourly board (moves, approved, skipped, emails, offers)
    conn.commit()
    print(json.dumps(out, default=str))


def cmd_approvals(cfg, args):
    """Every 20 minutes in the day: rewrite cards that got feedback, then send up to per_tick approved emails."""
    from .approvals import send_approved, sync_feedback
    conn = _open(cfg)
    asana = _asana(cfg)
    if asana is None:
        print("ASANA_TOKEN missing in .env (Asana → My settings → Apps → Developer apps → Personal access token)")
        sys.exit(1)
    c = build_clients(cfg, conn, need=("llm", "gmail", "apify"))
    # 2026-10-29 (Rodrigo: "there's a lot of approved, it's already past the 20 minutes"): rounds overlapped (a round with many
    # rewrites runs longer than 20 min), one Asana error killed the whole round, and sending came last. Now: one round at a
    # time, approved emails go out FIRST, and each stage fails on its own.
    # 2026-11-23 (Rodrigo: "I need it to be read faster so I can send out more offers"): the random wait that spreads the send
    # times now happens BEFORE the round takes the lock, so the 5-minute comments pass (cmd_comments) is never shut out by a
    # sleeping round; and the round waits for a comments pass to finish instead of giving its turn away.
    if args.jitter:
        import random
        import time
        time.sleep(random.randint(0, args.jitter))
        args.jitter = 0
    lock = _round_lock(cfg, wait_s=300)
    if lock is None:
        print(json.dumps({"skipped": "the previous approvals round is still running"}))
        return
    out: dict[str, Any] = {}

    def stage(name, fn):
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001 — the next stage still runs; the next round retries this one
            log.exception("approvals stage %s failed: %s", name, e)
            out[name] = {"error": str(e)[:200]}

    from .end_of_day import track_board
    stage("board", lambda: track_board(conn, cfg, asana))   # before the engine moves anything: a card gone since the last look was deleted by hand
    from .follow_up_column import work as follow_up_column
    if cfg.get("outreach.follow_up.auto_send"):
        from .board_clean import homeharvest_lookup
        from .follow_up import release_waiting
        stage("follow_up_release", lambda: release_waiting(conn, cfg, asana, lookup=homeharvest_lookup(cfg)))   # 2026-12-07: template follow-ups held only by an unreachable reader
    stage("follow_up_column", lambda: follow_up_column(conn, cfg, asana, c["llm"]))   # 2026-11-24: cleared follow-ups go to Approved and send in this round
    stage("send", lambda: send_approved(conn, cfg, asana, c["gmail"], jitter_s=args.jitter, llm=c["llm"]))
    if c["gmail"] is None and (out.get("send") or {}).get("waiting"):
        from .health import alert_gmail_down
        alert_gmail_down(cfg, asana, int(out["send"]["waiting"]))
    stage("feedback", lambda: sync_feedback(conn, cfg, asana, c["llm"], c["gmail"]))
    from .house_card import refresh_cards as refresh_house_cards
    from .answers import refresh_layout as next_email_layout
    stage("next_email_layout", lambda: next_email_layout(conn, cfg, asana))   # 2026-11-30: same, in the full round
    from .tidy import slim_cards
    stage("card_slim", lambda: slim_cards(conn, cfg, asana))
    from .card_fields import sync as card_fields
    stage("card_fields", lambda: card_fields(conn, cfg, asana, limit=int(cfg.get("outreach.asana.card_fields_per_round", 300))))   # 2026-11-19: Phone + Address fields on every card
    stage("house_card_format", lambda: refresh_house_cards(conn, cfg, asana, limit=int(cfg.get("outreach.asana.house_cards_per_round", 400))))   # 2026-11-12: older house cards in the 1031 layout, once each, all in one round (Rodrigo: do the older cards too)
    if c["llm"] is not None and getattr(c["llm"], "available", False):   # Rodrigo, 2026-10-27: waiting cards that still ask how much
        from .approvals import rewrite_pending                             # work a photographed listing needs get rewritten, 15 a tick
        stage("photo_rule_rewrites", lambda: rewrite_pending(conn, cfg, asana, c["llm"], violating_only=True, limit=15))
    if cfg.get("commercial.enabled") and cfg.get("commercial.asana.project"):   # 2026-11-09: OM requests to brokers go out from the 1031 board
        from .commercial.blast import bootstrap
        from .commercial.outreach import poll_om_replies, send_om_requests
        from .commercial.working import wrap as working_board
        email_asana, asana = asana, working_board(cfg, asana)   # 2026-11-10: the 1031 board + Working Deals seen as one board
        stage("commercial_bootstrap", lambda: bootstrap(conn, cfg, c["apify"]))   # once: load the cloud's pull from Apify, build the blast queue
        from .commercial.asana_push import refresh_cards
        stage("card_format", lambda: refresh_cards(conn, cfg, asana))   # 2026-11-11: older cards get the agent-first name + formatted description, once
        from .commercial.card_files import pull_card_files
        stage("card_files", lambda: pull_card_files(conn, cfg, asana, c["llm"]))   # files he drops on a 1031 card are read FIRST (before notes)
        from .commercial.card_notes import handle_notes
        stage("om_notes", lambda: handle_notes(conn, cfg, asana, c["llm"]))   # his notes on 1031 cards → Charles's next email (before the drag is read)
        from .commercial.medical import run_if_due as medical_campaign
        stage("medical_campaign", lambda: medical_campaign(conn, cfg, c["apify"], asana))   # 2026-11-20: once, on commercial.medical.run_on: pull, Medical board, queue the requests
        stage("om_requests", lambda: send_om_requests(conn, cfg, asana, c["gmail"]))
        from .commercial.follow_up import send_follow_ups
        stage("om_follow_ups", lambda: send_follow_ups(conn, cfg, asana, c["gmail"]))   # 2026-11-17: one follow-up to every broker who never answered the first email
        stage("om_replies", lambda: poll_om_replies(conn, cfg, c["gmail"], asana))
        from .commercial.link_files import pull_link_files
        stage("link_files", lambda: pull_link_files(conn, cfg, asana, c["llm"]))   # 2026-11-18: Dropbox / Drive / OneDrive links brokers send are opened and filed
        from .commercial.books_review import review_pending, send_approved_replies, triage_inbox
        stage("books_review", lambda: review_pending(conn, cfg, asana, c["llm"]))         # read every answer + its books for Rodrigo
        from .commercial.delay_note import send_delay_notes
        stage("delay_notes", lambda: send_delay_notes(conn, cfg, asana, c["gmail"]))   # 2026-11-11: sending is paused; one "sorry for the delay" to brokers who never heard back
        stage("om_reply_sends", lambda: send_approved_replies(conn, cfg, asana, c["gmail"]))   # simple replies go on their own; NEEDS YOU waits for "send it"
        stage("om_triage", lambda: triage_inbox(conn, cfg, asana, c["gmail"]))           # forward what needs Rodrigo / pocket deals; archive not-fit threads
        from .commercial.card_notes import needs_me_takes
        stage("needs_me_takes", lambda: needs_me_takes(conn, cfg, asana, c["llm"]))   # "💬 What I think" on every card in the 1031 Needs Me column
        from .commercial.deal_sheet import sync as sync_deal_sheets
        stage("deal_sheets", lambda: sync_deal_sheets(conn, cfg, asana))   # 2026-11-10: offers / counters / investor price on the 1031 site
        from .commercial.closeout import clear_not_fit
        stage("not_fit_cleared", lambda: clear_not_fit(conn, cfg, asana, c["gmail"], llm=c["llm"]))   # 2026-11-10: pass email, then off the board
        asana = email_asana
    from .learning import learn_tick
    stage("learning", lambda: learn_tick(conn, cfg, asana))      # record Rodrigo's decisions, rebuild the knowledge base, run autopilot (if he turned it on)
    from .conversations import lead_board, mirror_replies
    stage("asana_mirror", lambda: mirror_replies(conn, cfg, asana))
    from .replies.writer import draft_reply_cards
    stage("reply_cards", lambda: draft_reply_cards(conn, cfg, asana, c["llm"]))  # stage 3: Charles drafts his answer as a card
    stage("lead_board", lambda: lead_board(conn, cfg, asana))    # Answered column + WHERE WE STAND on each answered lead
    from .dashboard_sync import sync as sync_dashboard
    stage("dashboard", lambda: sync_dashboard(conn, cfg))          # the website's Board (card counts, sent, replies) stays current every tick
    from .activity import sync as live_board
    stage("live_board", lambda: live_board(conn, cfg, asana))      # 2026-11-30: the hourly live board, right after the sends
    from .llm import login_problem
    problem = login_problem(cfg, getattr(c["llm"], "last_error", None))
    if problem:                                # cron is logged out: one card in Needs Rodrigo with the exact fix
        from .health import alert_claude_login
        alert_claude_login(cfg, asana, problem)
    from .health import alert_code_behind, code_behind
    behind = code_behind(cfg.root)             # the Mac's self-update failed silently all morning on 2026-10-27
    if behind:
        alert_code_behind(cfg, asana, behind)
    out.update({"claude_login": problem or "ok", "code": behind or "current"})
    print(json.dumps(out, indent=2, default=str))


def save_env_value(env_file: Path, key: str, value: str) -> None:
    """Set KEY=value in .env, replacing any old line for that key (keeps every other line as is)."""
    lines = env_file.read_text().splitlines() if env_file.exists() else []
    lines = [ln for ln in lines if not ln.strip().removeprefix("export ").startswith(f"{key}=")
             and not ln.strip().removeprefix("export ").startswith(f"{key} =")]
    lines.append(f"{key}={value}")
    env_file.write_text("\n".join(lines) + "\n")
    env_file.chmod(0o600)


def cron_claude_check(cli: str, token: str | None) -> tuple[bool, str]:
    """Call Claude the way cron does: bare environment, no API key; with the saved token, or (token None) with the Mac's
    own Claude login, which the engine falls back to when the token is refused."""
    import subprocess
    import tempfile
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.path.expanduser("~")}
    import getpass
    env["USER"] = env["LOGNAME"] = getpass.getuser()   # cron sets both; without them the Mac's login reads as "Not logged in"
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    with tempfile.TemporaryDirectory() as tmp:
        try:
            p = subprocess.run([cli, "-p", "Reply with the single word OK", "--no-session-persistence"], capture_output=True,
                               text=True, cwd=tmp, env=env, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)[:300]
    out = (p.stdout + " " + p.stderr).strip()
    return (p.returncode == 0 and "ok" in p.stdout.lower()), out[:300]


def clean_token(text: str) -> str | None:
    """The setup-token from copied text: spaces and line breaks removed (it prints over two lines). None when it is
    missing or cut short (a half token is what got saved the first time and was refused with 401)."""
    t = "".join((text or "").split())
    i = t.find("sk-ant-")
    if i < 0:
        return None
    t = t[i:]
    return t if len(t) >= 90 else None


def read_token(typed: str) -> str | None:
    """Clipboard first (macOS pbpaste); if he pasted into the prompt instead, keep reading lines until an empty one."""
    import subprocess
    try:
        clip = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        clip = ""
    if typed.strip():
        lines = [typed]
        print("(pasted: press Enter once more if the prompt is waiting)")
        while True:
            try:
                more = input()
            except EOFError:
                break
            if not more.strip():
                break
            lines.append(more)
        return clean_token("".join(lines)) or clean_token(clip)
    return clean_token(clip)



def cmd_commercial(cfg, args):
    """Commercial screen for the 1031 buyer (LoopNet via Apify). --sample N pulls N rows per asset family and prints 10 scored
    listings across 3+ counties; no flag = the full statewide pull (costs Apify credit: see the estimate it prints first)."""
    from .commercial.run import run as commercial_run, sample_table, sample_text
    conn = _open(cfg)
    if not cfg.get("commercial.enabled", True):
        print("commercial.enabled is false in config.yaml")
        return
    raw_rows = None
    if args.from_raw:
        raw_rows = []
        for f in args.from_raw:
            raw_rows += json.loads(Path(f).read_text())
    c = build_clients(cfg, conn, need=("apify",) + (("gmail",) if args.email else ()))
    if raw_rows is None and c["apify"] is None:
        print("APIFY_TOKEN is missing (Mac: .env; cloud: the environment's settings). Nothing pulled.")
        return
    gmail = c.get("gmail") if args.email else None
    families = args.families.split(",") if args.families else None
    out = commercial_run(conn, cfg, c["apify"], asana=_asana(cfg) if not args.no_asana else None, gmail=gmail, families=families,
                         max_items=args.sample or args.max_items, details=(not args.no_details) and (raw_rows is None or args.retry_details),
                         raw_rows=raw_rows, push_asana=not args.no_asana,
                         email=args.email, full_pull=args.full, site=not args.no_site)
    ranked = out.pop("ranked", [])
    print(json.dumps(out, indent=2, default=str))
    if args.sample or args.print_sample:
        print("\nSAMPLE (score | tag | grade | asset | address | ask | cap | NOI | offer anchor | broker | flags):")
        print(sample_text(sample_table(ranked, 10)))


def cmd_commercial_blast(cfg, args):
    conn = _open(cfg)
    from .commercial.blast import build_queue, pending
    from .commercial.outreach import pace
    if args.build:
        q = build_queue(conn, cfg)
        print(f"queued {len(q)} broker email(s) covering {sum(len(e['listing_ids']) for e in q)} listing(s)")
    todo = pending(conn, cfg)
    per_round, cap = pace(cfg)
    print(f"{len(todo)} waiting · {per_round} per round, {cap} a day, send window only")
    if args.list:
        for e in todo:
            print(f"  {e['broker_email']:45} {e.get('broker_name') or '':28} {len(e['listing_ids'])} listing(s): {'; '.join(e['streets'][:3])}")
    return 0


def cmd_commercial_medical(cfg, args):
    """The medical campaign (Rodrigo, 2026-11-20): pull LoopNet's medical search, put the in-box medical listings on the Medical
    board, queue one request for the financials per broker. --list shows what it would do and touches nothing."""
    from .commercial import medical
    from .commercial.working import wrap as working_board
    conn = _open(cfg)
    if args.list:
        p = medical.plan(conn, cfg)
        print(medical.text({"pull": {"skipped": "list only"}, "listings": len(p["listings"]), "nnn": sum(L["medical_nnn"] for L in p["listings"]),
                            "with_cap": sum(L.get("stated_cap") is not None for L in p["listings"]),
                            "seven": sum(L["lane"] == "seven" for L in p["listings"]), "no_price": sum(L["lane"] == "no_price" for L in p["listings"]), "cards": 0, "moved": 0, "already": 0,
                            "queued": len(p["emails"]), "not_emailed": len(p["notes"])}, p))
        return 0
    c = build_clients(cfg, conn, need=("apify",))
    res = medical.run_campaign(conn, cfg, None if args.no_pull else c["apify"], working_board(cfg, _asana(cfg)), pull_first=not args.no_pull)
    conn.commit()
    print(medical.text(res, medical.plan(conn, cfg)))
    from .commercial.blast import pending
    from .commercial.outreach import pace
    per_round, cap = pace(cfg)
    print(f"\n{len(pending(conn, cfg))} broker email(s) waiting in the queue · {per_round} per round, {cap} a day, send window only")
    return 0


def cmd_commercial_deck(cfg, args):
    """The new deck (Rodrigo, 2026-11-21): LoopNet at $9M to $12M through the same screen, its own Asana board, the settled email
    process. --list shows what it would do and touches nothing."""
    from .commercial import deck
    from .commercial.working import wrap as working_board
    conn = _open(cfg)
    if args.list:
        print(deck.text(conn, cfg, {"pull": {"skipped": "list only"}}, deck.plan(conn, cfg, not args.no_queue)))
        return 0
    c = build_clients(cfg, conn, need=("apify", "gmail") if args.email else ("apify",))
    res = deck.run_campaign(conn, cfg, None if args.no_pull else c["apify"], working_board(cfg, _asana(cfg)), pull_first=not args.no_pull,
                            queue=not args.no_queue, gmail=c.get("gmail") if args.email else None, email=args.email, site=True)
    conn.commit()
    print(deck.text(conn, cfg, res, deck.plan(conn, cfg, not args.no_queue)))
    files = (res.get("pull") or {}).get("files") or {}
    if files:
        print("\nFiles: " + " · ".join(str(v) for k, v in files.items() if k in ("workbook", "pdf", "deals_email")))
    from .commercial.blast import pending
    from .commercial.outreach import pace
    per_round, cap = pace(cfg)
    print(f"\n{len(pending(conn, cfg))} broker email(s) waiting in the queue · {per_round} per round, {cap} a day, send window only")
    return 0


def cmd_commercial_sheets(cfg, args):
    """The highest-scored in-box listings still missing their LoopNet property sheet, with the folder each sheet goes in.
    Rodrigo, 2026-11-08: a Claude Code session on the Mac with Claude in Chrome opens each one in HIS browser and saves the
    sheet text as data/listings/<id>/sheet.txt; `make commercial-offline` (or the next pull) reads them and regrades."""
    from .commercial.site import load_listings
    conn = _open(cfg)
    rows = [L for L in load_listings(conn) if L.get("detail_level") != "full" and L.get("status") != "gone"
            and (not args.column or (L.get("board_column") or "New") == args.column)]
    rows.sort(key=lambda L: -(L.get("score") or 0))
    rows = rows[:args.top]
    base = cfg.root / cfg.get("commercial.documents.dir", "data/listings")
    print(f"{len(rows)} listings need their property sheet (highest score first):\n")
    for L in rows:
        print(f"- {L.get('street')}, {L.get('city')} · score {L.get('score')} · {L.get('listing_url')}\n    save as: {base / L['listing_id'] / 'sheet.txt'}")
    print("\nPaste this into Claude Code on the Mac (with Claude in Chrome connected):\n")
    print("Open each LoopNet link below in my Chrome, read the whole listing page (price, cap rate, NOI, occupancy, tenancy, lease type and "
          "term, year built, building size, days on market / listed date, broker name, phone and email, the full description and "
          "highlights, and any brochure or document links), and save that text to the file path next to it. Do not fill any form. "
          "Then run: make commercial-offline RAW=\"raw/*loopnet_*.json\"\n")
    for L in rows:
        print(f"{L.get('listing_url')} -> {base / L['listing_id'] / 'sheet.txt'}")


def cmd_buyer_brief(cfg, args):
    """One-page PDF for the 1031 buyer: what we found, this week's plan, what we need from them (Rodrigo, 2026-11-09)."""
    from .commercial.buyer_brief import build
    conn = _open(cfg)
    out = cfg.path("reports") / "commercial" / f"buyer_brief_{today_et()}.pdf"
    print(build(conn, cfg, out))

def cmd_commercial_site(cfg, args):
    """Republish the 1031 page's data (deals.json → Blob) from this database now, without a pull (Rodrigo, 2026-11-11: the
    process tab needs the Mac's conversations on the site)."""
    from .commercial.site import publish
    conn = _open(cfg)
    out = publish(conn, cfg, today_et())
    print(f"deals: {out.get('deals')} · uploaded: {out.get('uploaded')} · {out.get('url') or out.get('skipped') or out.get('error') or ''}")

def cmd_books_review(cfg, args):
    """Rodrigo, 2026-11-09: read every broker answer + the books on file and put the read on the 1031 card. Runs on every
    round on its own; this runs it now (and --all redoes the latest review of every answered thread)."""
    from .commercial.books_review import pending, review_pending, send_approved_replies
    conn = db.connect(cfg.db_path)
    c = build_clients(cfg, conn, need=("llm", "gmail"))
    asana = None if args.no_asana else _asana(cfg)
    if args.all:
        conn.execute("DELETE FROM commercial_reviews WHERE reply_sent_at IS NULL")
    if args.list:
        for t in pending(conn, 500):
            print(f"{t['listing_id']:>10}  {t.get('broker_name') or t.get('broker_email')}  replies {t.get('reply_count')}  state {t.get('state')}")
        return
    out = review_pending(conn, cfg, asana, c["llm"], limit=args.limit or 500)
    if asana is not None:
        out["sends"] = send_approved_replies(conn, cfg, asana, c["gmail"])
    conn.commit()
    print(json.dumps(out, indent=2))


def cmd_om_links(cfg, args):
    """Rodrigo, 2026-11-18 ("brokers gave us links"): open every Dropbox / Drive / OneDrive link a broker sent in an OM thread now,
    file what is inside on the deal and read it. Links that need a login are listed, never logged into."""
    from .commercial.link_files import pull_link_files
    from .commercial.working import wrap as working_board
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("llm",))
    asana = None if args.no_asana else working_board(cfg, _asana(cfg))
    out = pull_link_files(conn, cfg, asana, c["llm"], limit=args.limit)
    conn.commit()
    if asana is not None and out.get("opened"):
        from .commercial.books_review import review_pending
        out["books_review"] = review_pending(conn, cfg, asana, c["llm"])
        conn.commit()
    print(f"Links looked at: {out['links']} · opened: {out['opened']} ({out['files']} files) · need a login: {out['login']} · failed: {out['errors']}")
    for r in conn.execute("SELECT status, listing_id, files, note, url FROM commercial_link_files ORDER BY updated_at DESC LIMIT 40").fetchall():
        print(f"  {r[0]:<6} listing {r[1]:>10}  {(r[2] or r[3] or '')[:70]:<70}  {r[4][:90]}")


def cmd_om_strays(cfg, args):
    """Rodrigo, 2026-11-11 ("who else do we have that we are not aware of?"): look through Charles's inbox for broker answers that came
    as a NEW email instead of a reply (Christian Bennett's T-12 for 772 Cortaro Dr), put each on its card and print the list."""
    from .commercial.outreach import poll_om_replies
    from .commercial.working import wrap as working_board
    conn = _open(cfg)                    # creates tables added since the database was made
    c = build_clients(cfg, conn, need=("gmail",))
    asana = None if args.no_asana else working_board(cfg, _asana(cfg))
    if args.redo:
        conn.execute("DELETE FROM commercial_kv WHERE key='stray_since'")
        conn.execute("DELETE FROM commercial_stray_seen WHERE thread_id IS NULL")
    out = poll_om_replies(conn, cfg, c["gmail"], asana)
    conn.commit()
    st = out.get("strays") or {}
    if asana is not None and (st.get("found") or out.get("replies")):     # Rodrigo, 2026-11-11: "why did it not analyze it?" → read them now
        from .commercial.books_review import review_pending
        c2 = build_clients(cfg, conn, need=("llm",))
        out["books_review"] = review_pending(conn, cfg, asana, c2["llm"])
        conn.commit()
    print(f"Looked at {st.get('looked', 0)} inbox emails outside the OM threads; {st.get('found', 0)} were broker answers the board had missed.")
    for w in st.get("who", []):
        print(f"  {w['broker']:<32} listing {w['listing_id']:>10}  files {w['files']}  \"{(w.get('subject') or '')[:70]}\"  from {w.get('from')}")
    if st.get("found"):
        print("Each one is now on its card (📩 comment, files filed, regraded when the books are in).")
    br = out.get("books_review") or {}
    if br:
        print(f"Read for you: {br.get('reviewed', br)} card(s) got a 🧠 READ FOR YOU.")


def cmd_follow_ups(cfg, args):
    """Rodrigo, 2026-11-02: a "Good morning" second email, same thread, to every agent who never answered. Cards in Needs Me
    (or Approved with --approve: only when he said to send them)."""
    from .follow_up import candidates, post_follow_ups
    conn = _open(cfg)
    asana = _asana(cfg)
    if asana is None:
        print("ASANA_TOKEN missing in .env")
        sys.exit(1)
    if args.audit:
        # Rodrigo, 2026-11-30: "verify that we are sending follow ups to everyone we sent emails to": reads only, changes nothing
        import csv
        from collections import Counter
        from .follow_up import STATES, audit
        rows = audit(conn, cfg, asana, args.days)
        order = list(STATES)
        rows.sort(key=lambda c: (order.index(c["state"]), c["outreach"].get("sent_at") or ""))
        count = Counter(c["state"] for c in rows)
        print(f"{len(rows)} first emails sent in all.\n")
        for st in order:
            if count.get(st):
                print(f"{count[st]:>4}  {STATES[st]}")
        path = cfg.root / "reports" / "follow_up_audit.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["state", "agent", "email", "house", "first email", "follow-ups sent", "last email", "detail", "outreach id"])
            last_state = None
            for c in rows:
                o, a = c["outreach"], c["agent"]
                house = " + ".join(f"{p.get('street')}, {p.get('city')}" for p in c["props"])
                w.writerow([c["state"], a.get("name"), a.get("email"), house, (o.get("sent_at") or "")[:10], c["sent"], (c["last"] or "")[:10], c["detail"], o["id"]])
                if c["state"] in ("done", "not_due") and not args.all:
                    continue
                if c["state"] != last_state:
                    last_state = c["state"]
                    print(f"\n== {STATES[c['state']]}")
                print(f"  #{o['id']:<4} {str(a.get('name'))[:26]:<26} {house[:40]:<40} first {(o.get('sent_at') or '')[:10]} · {c['sent']} after · last {(c['last'] or '')[:10]}"
                      + (f" · {c['detail']}" if c["detail"] else ""))
        print(f"\nFull list: {path}")
        return
    if args.list:
        for c in candidates(conn, cfg, asana, args.days):
            print(f"#{c['outreach']['id']:<4} {c['agent'].get('name'):<32} {c['agent'].get('email'):<40} sent {(c['outreach'].get('sent_at') or '')[:10]}")
        return
    c = build_clients(cfg, conn, need=("llm",))
    lookup = None
    if not args.no_check:
        from .board_clean import homeharvest_lookup
        lookup = homeharvest_lookup(cfg)
    approve = args.approve or bool(cfg.get("outreach.follow_up.auto_send", False))
    out = post_follow_ups(conn, cfg, asana, c["llm"], after_days=args.days, limit=args.limit or int(cfg.get("outreach.follow_up.max_per_run", 25)),
                          approve=approve, lookup=lookup, dry_run=args.dry_run)
    if args.dry_run:
        for x in out.pop("cards"):
            print(f"\n--- step {x['step']} · {x['agent']} · second read {'OK' if x['cleared'] else 'NOT cleared'}: {x.get('why') or ''}\n{x['body']}")
    print(json.dumps({k: v for k, v in out.items() if k != "cards"}, indent=2, default=str))


def cmd_claude_login(cfg, args):
    """One command for the cron login: runs `claude setup-token`, saves the token in .env, tests it like cron does."""
    import subprocess
    from .llm import find_claude_cli
    cli = find_claude_cli(cfg.get("scoring.claude_code_cli", "claude"))
    if not cli:
        print("Claude Code isn't installed where I can find it. Install it, then run `make claude-login` again.")
        sys.exit(1)
    env_file = cfg.root / ".env"
    if not args.test_only:
        print(f"Step 1: Claude login (a browser window opens). Using {cli}\n")
        subprocess.run([cli, "setup-token"])
        print("\nStep 2: select the WHOLE token it printed (it starts with sk-ant-oat and runs over two lines), press Cmd+C,")
        print("then come back here and just press Enter (don't paste).")
        token = read_token(input("Press Enter once it's copied: "))
        if not token:
            print("I couldn't find a complete token (it starts with sk-ant-oat and is about 100 characters). Nothing saved; "
                  "run `make claude-login` again and copy both lines.")
            sys.exit(1)
        save_env_value(env_file, "CLAUDE_CODE_OAUTH_TOKEN", token)
        print(f"Saved in {env_file}.")
    else:
        token = cfg.secret("CLAUDE_CODE_OAUTH_TOKEN") or None
        if not token:
            print("No CLAUDE_CODE_OAUTH_TOKEN in .env (run `make claude-login` to add one); checking the Mac's own login.")
    print("Step 3: testing Claude the way the background jobs run it ...")
    ok, out = cron_claude_check(cli, token) if token else (False, "")
    mac_ok, mac_out = cron_claude_check(cli, None)
    print(f"  token in .env:          {'OK' if ok else ('REFUSED: ' + out if token else 'none saved')}")
    print(f"  Mac's own Claude login: {'OK' if mac_ok else 'not usable from here: ' + mac_out}")
    if ok or mac_ok:
        print("OK: the background jobs can reach Claude (they try the token first, then the Mac's login). "
              "Stuck cards rewrite on the next round (or now: make approvals-now).")
    else:
        print("FAILED: neither login works. Run `make claude-login` again and copy the whole token.")
        sys.exit(1)


def cmd_ladder(cfg, args):
    """Where each stage of the trust ladder stands, and what the writer has learned from Rodrigo so far."""
    from .learning import init, knowledge_path, ladder_lines, write_knowledge
    conn = _open(cfg)
    init(conn)
    asana = _asana(cfg)
    if asana is not None:
        from .learning import scan_board
        scan_board(conn, cfg, asana)
    write_knowledge(conn, cfg)
    print("\n".join(ladder_lines(conn, cfg)))
    print(f"\nWhat the writer has learned from you: {knowledge_path(cfg)}")


def cmd_lift_dnc(cfg, args):
    """Rodrigo talked to the agent and lifts their do-not-contact (titan/contact_override.py). Sends nothing."""
    from . import contact_override
    conn = _open(cfg)
    em = args.email.strip().lower()
    agent = db.row_to_dict(conn.execute("SELECT * FROM agents WHERE lower(email)=?", (em,)).fetchone()) or {}
    with db.tx(conn):
        n = contact_override.lift(conn, agent.get("id"), em, agent.get("phone"), None, args.why or "lifted by hand")
    print(f"do-not-contact lifted for {agent.get('name') or em}: {n} row(s) removed, stop override recorded. Nothing sent.")


def cmd_test_email(cfg, args):
    """Send a [TEST] copy of one card's email (by outreach id) to an address, from Charles's Gmail. The agent gets nothing."""
    from .approvals import send_test_copy
    conn = _open(cfg)
    row = db.row_to_dict(conn.execute("SELECT * FROM outreach WHERE id=?", (args.outreach_id,)).fetchone())
    if not row:
        print(f"no outreach #{args.outreach_id}"); sys.exit(1)
    gmail = build_clients(cfg, conn, need=("gmail",))["gmail"]
    asana = _asana(cfg)
    args.to = args.to or cfg.secret("REPORT_TO")
    card = {"to": row["to_address"], "subject": row["subject"], "body": row["body"]}
    if gmail is None:
        print("Charles's Gmail is not connected on this machine"); sys.exit(1)
    gmail.send(args.to, f"[TEST] {card['subject']}", f"(Test copy. The real email would go to {card['to']}.)\n\n{card['body']}")
    if asana and row.get("asana_task_id"):
        asana.comment(row["asana_task_id"], f"Test copy sent to {args.to} by hand.")
    print(f"test copy of outreach #{args.outreach_id} sent to {args.to}")


def cmd_rewrite_pending(cfg, args):
    """Regenerate every email still in To Review with the current protocol and refresh its Asana card."""
    from .approvals import rewrite_pending
    conn = _open(cfg)
    asana = _asana(cfg)
    if asana is None:
        print("ASANA_TOKEN missing in .env")
        sys.exit(1)
    c = build_clients(cfg, conn, need=("llm",))
    print(json.dumps(rewrite_pending(conn, cfg, asana, c["llm"], only_old_style=not args.all), indent=2))


def cmd_doctor(cfg, args):
    from . import doctor
    rows = doctor.run(cfg)
    print(doctor.render(rows))
    if args.strict and any(r["status"] in ("fail", "warn") for r in rows):
        sys.exit(1)


def cmd_deliverability(cfg, args):
    """Why mail from this domain lands in spam: the mailbox's sends / blasts / bounces, SPF-DKIM-DMARC, and a list cleaner."""
    from .deliverability import blast_report, dns_report, format_report, verify_file
    if args.verify:
        from .enrich import default_mx, default_rcpt
        dom = (cfg.secret("GMAIL_SENDER") or "x@titanrealtyinvestments.com").split("@")[-1]
        r = verify_file(args.verify, mx=None if args.no_smtp else default_mx,
                        rcpt=None if args.no_smtp else default_rcpt(helo_domain=dom, mail_from=f"verify@{dom}"))
        c = r["counts"]
        print(f"{r['total']} addresses read -> clean {c['clean']} · dead {c['dead']} · unknown {c['unknown']}")
        for k, f in r["files"].items():
            print(f"  {k:8} {f}")
        print("Send only to the clean file. Dead addresses are what got the domain filed as spam.")
        return
    dns = None
    if not args.no_dns:
        dom = (cfg.secret("GMAIL_SENDER") or cfg.get("operator.sender_email") or "x@titanrealtyinvestments.com").split("@")[-1]
        dns = dns_report(dom)
    rep = None
    if not args.no_mailbox:
        c = build_clients(cfg, _open(cfg), need=("gmail",))
        if c.get("gmail") is None:
            print("Gmail (Charles) is not connected here; mailbox history skipped. DNS below." if dns else "Gmail is not connected here.")
        else:
            rep = blast_report(c["gmail"], days=args.days)
    if rep:
        print(format_report(rep, dns))
    elif dns:
        print(format_report({"days": args.days, "sent": 0, "bounces": [], "bounce_pct": 0.0, "busiest_day": None, "blasts": [], "dead_addresses": [],
                             "verdict": ["(mailbox not read)"]}, dns))
    print("\nRules for any send from any of our mailboxes: docs/DELIVERABILITY.md")


def cmd_gmail_auth(cfg, args):
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("gmail",), interactive=True)
    print("gmail ok" if c["gmail"] else f"gmail not configured: {c['missing']}")


def cmd_gmail_test(cfg, args):
    """Prove the outreach mailbox works end to end: one draft to itself under the review label. Sends nothing."""
    conn = _open(cfg)
    c = build_clients(cfg, conn, need=("gmail",), interactive=False)
    if not c["gmail"]:
        print(f"gmail NOT working: {c['missing']} (run `make doctor` for the fix)")
        sys.exit(1)
    g = c["gmail"]
    addr = g.svc.users().getProfile(userId="me").execute()["emailAddress"]
    label = cfg.get("outreach.gmail_review_label", "Titan/Review")
    d = g.create_draft(addr, "Titan test draft (delete me)", "Test only. If you can read this in Drafts, the engine can draft from this mailbox.", label=label)
    print(f"gmail OK: signed in as {addr}; .env GMAIL_SENDER = {cfg.secret('GMAIL_SENDER')}; test draft {d['draft_id']} is in Drafts under {label}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="titan")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    rd = sub.add_parser("run-daily")
    rd.add_argument("--steps", default=None, help="comma list of ingest,board_clean,score,value,comps,learn,enrich,backup,outreach")
    rd.add_argument("--fixture", default=None, help="JSON listings fixture instead of live scrape")
    rd.add_argument("--comps-fixture", default=None)
    rd.add_argument("--offline", action="store_true", help="skip network enrichment")
    rd.add_argument("--force", action="store_true", help="re-score everything")
    sub.add_parser("check-replies")
    sub.add_parser("catch-up", help="run what the Mac slept through today: the daily run, then the morning report")
    rp = sub.add_parser("report")
    rp.add_argument("--no-email", action="store_true")
    rp.add_argument("--print", action="store_true")
    eod = sub.add_parser("end-of-day", help="the evening report now: moves, deletes, calls, emails, replies, the daily goal")
    eod.add_argument("--date", help="YYYY-MM-DD (default today, Eastern time)")
    eod.add_argument("--no-email", action="store_true")
    eod.add_argument("--print", action="store_true", help="print the text version only (sends nothing, records nothing)")
    sub.add_parser("status")
    lb = sub.add_parser("live-board", help="the website's hourly board now: read card moves, rebuild, upload")
    lb.add_argument("--print", action="store_true", help="also print today's hours here")
    ic = sub.add_parser("install-cron")
    ic.add_argument("--dry-run", action="store_true")
    wh = sub.add_parser("webhook")
    wh.add_argument("--host", default="0.0.0.0")
    wh.add_argument("--port", type=int, default=8080)
    sub.add_parser("gmail-auth")
    dv = sub.add_parser("deliverability", help="why our mail lands in spam: sends / blasts / bounces of the mailbox + SPF, DKIM, DMARC; --verify FILE cleans a list")
    dv.add_argument("--days", type=int, default=30)
    dv.add_argument("--no-dns", action="store_true")
    dv.add_argument("--no-mailbox", action="store_true")
    dv.add_argument("--verify", default=None, help="a CSV / text file of addresses: writes .clean.csv / .dead.csv / .unknown.csv next to it")
    dv.add_argument("--no-smtp", action="store_true", help="with --verify: syntax, duplicates and known-dead domains only (no network)")
    sub.add_parser("gmail-test", help="make one test draft in the outreach mailbox (sends nothing)")
    dl = sub.add_parser("dashboard", help="open the dashboard from this machine (no hosting needed)")
    dl.add_argument("--port", type=int, default=8765)
    dl.add_argument("--no-open", action="store_true")
    sd = sub.add_parser("sync-dashboard", help="push the dashboard snapshot to Vercel Blob now")
    sd.add_argument("--fast", action="store_true", help="skip the connection checks")
    dr = sub.add_parser("doctor", help="check every credential/setting the live run needs")
    dr.add_argument("--strict", action="store_true", help="exit 1 on any warn/fail (for scripts)")
    ms = sub.add_parser("mls-shortlist", help="rank a thin MLS hot sheet; writes a CSV + MLS numbers to pull a full export")
    ms.add_argument("csv")
    ms.add_argument("--out", default=None)
    ms.add_argument("--paste", type=int, default=100, help="how many MLS numbers to list for the Matrix search")
    ao = sub.add_parser("approve-offer", help="Rodrigo approves a price for one house -> written offer as a Gmail draft (never sends)")
    ao.add_argument("property_id", type=int)
    ao.add_argument("price", type=int)
    ao.add_argument("--note", default=None)
    sub.add_parser("ladder", help="trust ladder: how close each stage is to running on its own + what was learned")
    of = sub.add_parser("offers", help="offer log: every offer sent + market stats; writes reports/offers.csv. "
                                       "Update one: offers 3 COUNTERED --note 'seller wants 250'")
    of.add_argument("offer_id", type=int, nargs="?")
    of.add_argument("status", nargs="?", help="SENT, COUNTERED, ACCEPTED, UNDER_CONTRACT, CLOSED, REJECTED, DEAD")
    of.add_argument("--note", default=None)
    sub.add_parser("review-queue", help="print every lead waiting for Rodrigo's review")
    cb_ = sub.add_parser("clean-board", help="Fresh Leads clean-up: houses under contract / sold / off market go to Skip")
    cb_.add_argument("--list", action="store_true", help="only print what would move")
    pc_ = sub.add_parser("product-clean", help="no 55+ communities / townhouses: rule them out and take their cards off the board")
    pc_.add_argument("--list", action="store_true", help="only print what would move")
    cc_ = sub.add_parser("condition-check", help="Claude looks at the listing photos: renovated / really good houses leave Fresh Leads")
    cc_.add_argument("--list", action="store_true", help="look and print, move nothing")
    cc_.add_argument("--all", action="store_true", help="no daily cap: the whole board in one go")
    cc_.add_argument("--limit", type=int, default=None, help="houses to look at this run")
    bl_ = sub.add_parser("backup-lane", help="pending houses that fit: backup email cards, check-ins, back-on-market watch")
    bl_.add_argument("--list", action="store_true", help="print what it would do; change nothing")
    ll_ = sub.add_parser("learn-loop", help="daily learning loop by hand: his decisions, the answers, the offers -> outreach order + writer playbook")
    ll_.add_argument("--no-claude", action="store_true", help="measure and re-weight only; no written review")
    ll_.add_argument("--no-asana", action="store_true", help="post no proposal cards, read no approvals")
    ll_.add_argument("--list", action="store_true", help="print the last result, the playbook and the weights; run nothing")
    sub.add_parser("comps-vs-me", help="the engine's numbers next to the prices Rodrigo set (reads only)")
    cl_ = sub.add_parser("comps-loop", help="daily comp-quality loop by hand: back-test on real sales, tune, re-value the board, Claude review")
    cl_.add_argument("--no-tune", action="store_true", help="measure only; keep today's settings")
    cl_.add_argument("--no-claude", action="store_true", help="skip Claude's review of the comp sets (no API spend)")
    cl_.add_argument("--no-asana", action="store_true", help="post nothing on the cards")
    ap_ = sub.add_parser("approvals", help="Asana email approvals: rewrite from comments, send approved emails in the window")
    sub.add_parser("comments", help="read Rodrigo's card comments only (rewrites, numbers, offer drafts); sends nothing")
    ap_.add_argument("--jitter", type=int, default=0, help="wait a random 0..N seconds first, so send times vary")
    ld = sub.add_parser("lift-dnc", help="lift an agent's do-not-contact after Rodrigo talked to them (sends nothing)")
    ld.add_argument("email")
    ld.add_argument("--why", default=None)
    te = sub.add_parser("test-email", help="send a [TEST] copy of one card's email to yourself (the agent gets nothing)")
    te.add_argument("outreach_id", type=int)
    te.add_argument("--to", default=None, help="defaults to REPORT_TO")
    rp = sub.add_parser("rewrite-pending", help="regenerate To Review emails written before the protocol and update their cards")
    rp.add_argument("--all", action="store_true", help="redo every To Review card, not only the old-style ones")
    cm = sub.add_parser("commercial", help="1031 buyer commercial screen: LoopNet (Apify) → scored master sheet, Top-25 PDF, broker list, Asana cards, daily diff")
    cm.add_argument("--sample", type=int, default=None, help="rows per asset family for a cheap sanity-check pull (e.g. 15); prints 10 scored listings over 3+ counties")
    cm.add_argument("--max-items", type=int, default=None, help="rows per asset family (default: config commercial.loopnet.max_items_per_search)")
    cm.add_argument("--families", default=None, help="comma list of asset families to pull (keys of commercial.loopnet.search_urls)")
    cm.add_argument("--no-details", action="store_true", help="skip the detail-sheet pass (cheaper, NOI/occupancy stay unknown)")
    cm.add_argument("--no-asana", action="store_true", help="files only, no cards")
    cm.add_argument("--no-site", action="store_true", help="do not publish deals.json to the Vercel site")
    cm.add_argument("--email", action="store_true", help="email the diff to REPORT_TO when Gmail is connected")
    cm.add_argument("--full", action="store_true", help="treat this as the full statewide pull (listings missing from it are marked gone)")
    cm.add_argument("--print-sample", action="store_true")
    cm.add_argument("--from-raw", nargs="*", default=None, help="score saved actor JSON files instead of pulling (raw/*.json)")
    cm.add_argument("--retry-details", action="store_true", help="with --from-raw: still try the detail sheets still missing (spends Apify credit)")
    sub.add_parser("commercial-site", help="republish the 1031 page's data (deals.json) from this database, no pull")
    sub.add_parser("buyer-brief", help="one-page PDF for the 1031 buyer: numbers found, this week's plan, what we need from them")
    cb = sub.add_parser("commercial-blast", help="the no-cap question to every in-box broker without a cap rate: --build writes the queue, --list shows who is waiting")
    cb.add_argument("--build", action="store_true", help="rebuild data/commercial_queue/<today>.json from the stored listings")
    cb.add_argument("--list", action="store_true", help="print the brokers still waiting to be emailed")
    cb.set_defaults(func=cmd_commercial_blast)
    md = sub.add_parser("commercial-medical", help="the medical campaign: LoopNet medical pull, the Medical board, one request for the financials per broker")
    md.add_argument("--list", action="store_true", help="print the listings and the emails; pull nothing, post nothing, queue nothing")
    md.add_argument("--no-pull", action="store_true", help="skip the LoopNet pull, work from the stored listings")
    dk = sub.add_parser("commercial-deck", help="the new deck: LoopNet at $9M to $12M, the New Deck board, the eight-cap question per broker")
    dk.add_argument("--list", action="store_true", help="print the listings and the emails; pull nothing, post nothing, queue nothing")
    dk.add_argument("--no-pull", action="store_true", help="skip the LoopNet pull, work from the stored deck listings")
    dk.add_argument("--no-queue", action="store_true", help="cards only: queue no email")
    dk.add_argument("--email", action="store_true", help="email Rodrigo the deck's deals email (the one he forwards)")
    cs = sub.add_parser("commercial-sheets", help="list the top listings still missing their LoopNet property sheet, for a Claude in Chrome session on the Mac")
    cs.add_argument("--top", type=int, default=15)
    cs.add_argument("--column", default=None, help="only this board column (e.g. 'Good fit')")
    sp = sub.add_parser("om-links", help="open the document links brokers sent (Dropbox, Drive, OneDrive), file and read them now")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--no-asana", action="store_true")
    sp = sub.add_parser("om-strays", help="find broker answers that came as a new email instead of a reply and put them on their 1031 cards")
    sp.add_argument("--no-asana", action="store_true")
    sp.add_argument("--redo", action="store_true", help="look again at everything since the first OM request")
    br = sub.add_parser("books-review", help="read every broker answer + the books on file for Rodrigo; the read goes on the 1031 card")
    br.add_argument("--all", action="store_true", help="redo the latest review of every answered thread")
    br.add_argument("--list", action="store_true", help="only print which threads are waiting for a read")
    br.add_argument("--limit", type=int, default=None)
    br.add_argument("--no-asana", action="store_true")
    fu = sub.add_parser("follow-ups", help="Good morning follow-up (same thread) to every agent who never answered; cards in Needs Me")
    fu.add_argument("--days", type=int, default=None, help="first email at least this many days old (config outreach.follow_up.after_days)")
    fu.add_argument("--limit", type=int, default=None)
    fu.add_argument("--list", action="store_true", help="only print who would get one")
    fu.add_argument("--audit", action="store_true", help="every first email sent and where its follow-ups stand, with the reason; changes nothing")
    fu.add_argument("--all", action="store_true", help="with --audit: also print the ones that are done or on schedule")
    fu.add_argument("--approve", action="store_true", help="put the cards straight into Approved (only when Rodrigo said to send them)")
    fu.add_argument("--dry-run", action="store_true", help="check the houses and write + second-read the emails, print them, change nothing")
    fu.add_argument("--no-check", action="store_true", help="skip the realtor.com status lookup (cloud / testing)")
    cl = sub.add_parser("claude-login", help="log the background jobs (cron) in to Claude: setup-token -> .env -> test")
    cl.add_argument("--test-only", action="store_true", help="only test the token already in .env")
    sub.add_parser("score-test", help="score 3 stored listings with the configured provider (Claude Code plan by default)")
    st = sub.add_parser("scrape-test", help="quick live check of the free Realtor.com scraper (run on the Mac)")
    st.add_argument("location", nargs="?", default="33023")
    st.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)
    cfg = config.load(args.config) if args.config else config.load()
    setup_logging(cfg.path("logs"))
    from . import asana as asana_mod
    asana_mod.MOVE_LOG = cfg.root / "data" / "engine_moves.jsonl"   # the engine's own card moves, so the live board can tell his drags from ours
    {"init-db": cmd_init_db, "run-daily": cmd_run_daily, "check-replies": cmd_check_replies, "report": cmd_report, "status": cmd_status,
     "install-cron": cmd_install_cron, "webhook": cmd_webhook, "gmail-auth": cmd_gmail_auth, "gmail-test": cmd_gmail_test, "doctor": cmd_doctor, "sync-dashboard": cmd_sync_dashboard, "live-board": cmd_live_board, "dashboard": cmd_dashboard, "mls-shortlist": cmd_mls_shortlist, "scrape-test": cmd_scrape_test, "approve-offer": cmd_approve_offer, "review-queue": cmd_review_queue, "offers": cmd_offers, "score-test": cmd_score_test, "approvals": cmd_approvals, "comments": cmd_comments, "ladder": cmd_ladder, "rewrite-pending": cmd_rewrite_pending, "test-email": cmd_test_email, "lift-dnc": cmd_lift_dnc, "claude-login": cmd_claude_login, "comps-loop": cmd_comps_loop, "comps-vs-me": cmd_comps_vs_me, "learn-loop": cmd_learn_loop, "backup-lane": cmd_backup_lane, "clean-board": cmd_clean_board, "product-clean": cmd_product_clean, "condition-check": cmd_condition_check, "end-of-day": cmd_end_of_day, "catch-up": cmd_catch_up, "follow-ups": cmd_follow_ups, "commercial": cmd_commercial, "commercial-sheets": cmd_commercial_sheets, "buyer-brief": cmd_buyer_brief, "commercial-site": cmd_commercial_site, "commercial-blast": cmd_commercial_blast, "commercial-medical": cmd_commercial_medical, "commercial-deck": cmd_commercial_deck, "books-review": cmd_books_review, "om-strays": cmd_om_strays, "om-links": cmd_om_links, "deliverability": cmd_deliverability}[args.cmd](cfg, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
