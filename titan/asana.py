"""Minimal Asana REST client for the email-approval board (free; personal access token in .env as ASANA_TOKEN).
Only the calls the approval flow needs."""
from __future__ import annotations

import logging
import time

from pathlib import Path
from typing import Any

import requests

log = logging.getLogger(__name__)
API = "https://app.asana.com/api/1.0"
MOVE_LOG: Path | None = None   # set by the CLI: every move the ENGINE makes is appended here, so titan/activity.py can tell his drags from ours
BOT = "🤖"   # prefix on comments the engine writes, so Rodrigo's own comments can be told apart (same Asana user)


class AsanaError(Exception):
    pass


class Asana:
    def __init__(self, token: str, session: requests.Session | None = None):
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    def _req(self, method: str, path: str, **kw) -> Any:
        # 2026-10-29: a round reads comments on 100+ cards; Asana's 150 requests/min limit answered 429 and the whole
        # round died before the approved emails were sent ("it reads some and not others"). Wait and retry instead.
        for attempt in range(5):
            r = self.s.request(method, f"{API}{path}", timeout=60, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                wait = min(90, int((r.headers.get("Retry-After") or "0") or 0) or 5 * (attempt + 1))
                log.warning("asana %s %s: HTTP %s, retrying in %ss", method, path, r.status_code, wait)
                time.sleep(wait)
                continue
            if r.status_code >= 400:
                raise AsanaError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
            return (r.json() or {}).get("data")

    def create_task(self, project: str, section: str, name: str, notes: str) -> dict[str, Any]:
        return self._req("POST", "/tasks", json={"data": {"name": name, "notes": notes, "projects": [project],
                                                          "memberships": [{"project": project, "section": section}]}})

    def create_task_html(self, project: str, section: str, name: str, html_notes: str) -> dict[str, Any]:
        return self._req("POST", "/tasks", json={"data": {"name": name, "html_notes": html_notes, "projects": [project],
                                                          "memberships": [{"project": project, "section": section}]}})

    def comment_html(self, task: str, html_text: str) -> None:
        """html_text must be a <body>…</body> that starts with BOT, so the engine reads it as its own comment."""
        self._req("POST", f"/tasks/{task}/stories", json={"data": {"html_text": html_text}})

    def update_notes(self, task: str, notes: str) -> None:
        self._req("PUT", f"/tasks/{task}", json={"data": {"notes": notes}})

    def update_html_notes(self, task: str, html_notes: str) -> None:
        """A formatted description (<body>…</body>; strong/em/ul/li/hr/blockquote/h1/h2/table only, no p/br/th). Asana renders
        it to plain `notes` too, with the text and line breaks kept, so parse_card() keeps working on the result."""
        self._req("PUT", f"/tasks/{task}", json={"data": {"html_notes": html_notes}})

    def rename(self, task: str, name: str) -> None:
        self._req("PUT", f"/tasks/{task}", json={"data": {"name": name}})

    def update_card(self, task: str, name: str, html_notes: str) -> None:
        """Name + formatted description in one call (the 1031 cards, 2026-11-11)."""
        self._req("PUT", f"/tasks/{task}", json={"data": {"name": name, "html_notes": html_notes}})

    def delete_story(self, story: str) -> None:
        """Remove one of the engine's own comments (Rodrigo, 2026-11-02: old bot comments are noise). Only the author can."""
        self._req("DELETE", f"/stories/{story}")

    def delete_attachment(self, attachment: str) -> None:
        """Remove one file from a card (Rodrigo, 2026-11-30: older email pictures make the cards heavy)."""
        self._req("DELETE", f"/attachments/{attachment}")

    def attach(self, task: str, path: Path, name: str | None = None) -> None:
        with open(path, "rb") as fh:
            self._req("POST", "/attachments", data={"parent": task, "resource_subtype": "asana"},
                      files={"file": (name or path.name, fh, "image/png")})

    def section_tasks(self, section: str) -> list[dict[str, Any]]:
        return self._req("GET", f"/sections/{section}/tasks", params={"opt_fields": "name,notes,created_at,modified_at,completed", "limit": 100}) or []

    def attachments(self, task: str) -> list[dict[str, Any]]:
        """Files attached to a card: [{gid, name, download_url, created_at, size, host}]. download_url is a short-lived link."""
        return self._req("GET", "/attachments", params={"parent": task, "opt_fields": "name,download_url,created_at,size,host,resource_subtype"}) or []

    def download(self, url: str) -> bytes:
        """Fetch an attachment's bytes from its short-lived download_url (a pre-signed link: sent WITHOUT the Asana token)."""
        import requests
        r = requests.get(url, timeout=120)
        if r.status_code >= 400:
            raise AsanaError(f"download: HTTP {r.status_code}")
        return r.content

    def project_tasks(self, project: str, completed_since: str = "now") -> list[dict[str, Any]]:
        """Every card on the board with its column (paged). completed_since "now" = open cards only; an ISO time also
        returns the cards completed since then."""
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"opt_fields": "name,completed,completed_at,created_at,modified_at,memberships.section.name,"
                                                "memberships.project", "limit": 100, "completed_since": completed_since}
        while True:
            r = self.s.request("GET", f"{API}/projects/{project}/tasks", params=params, timeout=60)
            if r.status_code >= 400:
                raise AsanaError(f"GET /projects/{project}/tasks: HTTP {r.status_code} {r.text[:300]}")
            body = r.json() or {}
            out += body.get("data") or []
            nxt = (body.get("next_page") or {}).get("offset")
            if not nxt:
                return out
            params["offset"] = nxt

    def changed_tasks(self, project: str, since: str) -> list[dict[str, Any]]:
        """Open cards on the board changed since `since` (ISO), with their custom field values and columns (paged)."""
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"project": project, "modified_since": since, "completed_since": "now", "limit": 100,
                                  "opt_fields": "name,completed,custom_fields.name,custom_fields.enum_value.name,"
                                                "memberships.section.gid,memberships.project.gid"}
        while True:
            r = self.s.request("GET", f"{API}/tasks", params=params, timeout=60)
            if r.status_code >= 400:
                raise AsanaError(f"GET /tasks?project={project}: HTTP {r.status_code} {r.text[:300]}")
            body = r.json() or {}
            out += body.get("data") or []
            nxt = (body.get("next_page") or {}).get("offset")
            if not nxt:
                return out
            params["offset"] = nxt

    def stories(self, task: str) -> list[dict[str, Any]]:
        """A card's full history: comments, Asana's own "moved this task from X to Y" stories (section_changed) and field
        changes (enum_custom_field_changed: which field, the new value)."""
        return self._req("GET", f"/tasks/{task}/stories", params={
            "opt_fields": "type,resource_subtype,text,created_at,old_section.name,new_section.name,new_section.project,"
                          "custom_field.name,new_enum_value.name"}) or []

    def task_state(self, task: str) -> dict[str, Any] | None:
        """The card, or None when it was deleted (Asana answers 404)."""
        try:
            return self._req("GET", f"/tasks/{task}", params={"opt_fields": "name,completed,completed_at,memberships.project"}) or {}
        except AsanaError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def comments(self, task: str) -> list[dict[str, Any]]:
        stories = self._req("GET", f"/tasks/{task}/stories", params={"opt_fields": "gid,type,resource_subtype,text,created_at"}) or []
        return [s for s in stories if s.get("type") == "comment" or s.get("resource_subtype") == "comment_added"]

    def comment(self, task: str, text: str) -> None:
        self._req("POST", f"/tasks/{task}/stories", json={"data": {"text": f"{BOT} {text}"}})

    def comment_raw(self, task: str, text: str) -> None:
        """A comment without the engine's prefix: the engine reads it as Rodrigo's own feedback (card chat forwards his change)."""
        self._req("POST", f"/tasks/{task}/stories", json={"data": {"text": text}})

    def complete(self, task: str) -> None:
        self._req("PUT", f"/tasks/{task}", json={"data": {"completed": True}})

    def uncomplete(self, task: str) -> None:
        self._req("PUT", f"/tasks/{task}", json={"data": {"completed": False}})

    def remove_project(self, task: str, project: str) -> None:
        """Take a card off one board (it stays on the others it belongs to)."""
        self._req("POST", f"/tasks/{task}/removeProject", json={"data": {"project": project}})

    def order_section_after(self, project: str, section: str, after: str) -> None:
        """Move a column so it sits right after another one (2026-11-10: "Not a fit" goes at the end of the board)."""
        self._req("POST", f"/projects/{project}/sections/insert", json={"data": {"section": section, "after_section": after}})

    def task(self, task: str, fields: str = "name,notes") -> dict[str, Any]:
        return self._req("GET", f"/tasks/{task}", params={"opt_fields": fields}) or {}

    def move(self, task: str, section: str) -> None:
        self._req("POST", f"/sections/{section}/addTask", json={"data": {"task": task}})
        if MOVE_LOG is not None:
            try:     # same Asana user as Rodrigo, so the engine's own moves are written down (never blocks a move)
                import json
                from datetime import datetime, timezone
                MOVE_LOG.parent.mkdir(parents=True, exist_ok=True)
                with MOVE_LOG.open("a") as f:
                    f.write(json.dumps({"t": str(task), "s": str(section), "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n")
            except Exception:  # noqa: BLE001
                pass

    def sections(self, project: str) -> list[dict[str, Any]]:
        return self._req("GET", f"/projects/{project}/sections", params={"opt_fields": "name"}) or []

    def ensure_section(self, project: str, name: str, insert_before: str | None = None) -> str:
        """The gid of the section called `name` on the board, created (before `insert_before`) when it does not exist yet."""
        for sec in self.sections(project):
            if (sec.get("name") or "").strip().lower() == name.strip().lower():
                return sec["gid"]
        data: dict[str, Any] = {"name": name}
        if insert_before:
            data["insert_before"] = insert_before
        return self._req("POST", f"/projects/{project}/sections", json={"data": data})["gid"]

    def rename_section(self, section: str, name: str) -> None:
        self._req("PUT", f"/sections/{section}", json={"data": {"name": name}})

    # --- commercial screen (2026-11-08): its own board + the "1031-buyer" tag ------------------------------------------
    def workspace(self) -> str:
        ws = self._req("GET", "/workspaces", params={"limit": 1}) or []
        if not ws:
            raise AsanaError("no workspace visible to this token")
        return ws[0]["gid"]

    def ensure_project(self, name: str, notes: str = "") -> str:
        """The gid of the board called `name` in the workspace, created (board view) when it does not exist yet."""
        ws = self.workspace()
        for p in self._req("GET", "/projects", params={"workspace": ws, "archived": "false", "opt_fields": "name", "limit": 100}) or []:
            if (p.get("name") or "").strip().lower() == name.strip().lower():
                return p["gid"]
        return self._req("POST", "/projects", json={"data": {"name": name, "notes": notes, "workspace": ws, "default_view": "board"}})["gid"]

    def ensure_tag(self, name: str) -> str | None:
        ws = self.workspace()
        for t in self._req("GET", "/tags", params={"workspace": ws, "opt_fields": "name", "limit": 100}) or []:
            if (t.get("name") or "").strip().lower() == name.strip().lower():
                return t["gid"]
        return (self._req("POST", "/tags", json={"data": {"name": name, "workspace": ws}}) or {}).get("gid")

    def tag_task(self, task: str, tag: str) -> None:
        self._req("POST", f"/tasks/{task}/addTag", json={"data": {"tag": tag}})


    # --- card fields (2026-11-19): "Phone" and "Address" as Asana custom fields on the lead boards ---------------------
    def ensure_text_field(self, name: str) -> str:
        """The gid of the workspace's text custom field called `name`, created when it does not exist yet."""
        ws = self.workspace()
        for f in self._req("GET", f"/workspaces/{ws}/custom_fields", params={"opt_fields": "name,resource_subtype", "limit": 100}) or []:
            if (f.get("name") or "").strip().lower() == name.strip().lower():
                return f["gid"]
        return self._req("POST", "/custom_fields", json={"data": {"workspace": ws, "name": name, "resource_subtype": "text"}})["gid"]

    def ensure_enum_field(self, name: str, options: tuple[str, ...] = ("Yes", "No")) -> tuple[str, dict[str, str]]:
        """(field gid, {option name: option gid}) of the workspace's dropdown field called `name`, created when missing."""
        ws = self.workspace()
        for f in self._req("GET", f"/workspaces/{ws}/custom_fields", params={"opt_fields": "name,enum_options.name", "limit": 100}) or []:
            if (f.get("name") or "").strip().lower() == name.strip().lower():
                return f["gid"], {o.get("name"): o["gid"] for o in f.get("enum_options") or []}
        colors = {"yes": "green", "no": "red"}
        f = self._req("POST", "/custom_fields", params={"opt_fields": "enum_options.name"}, json={"data": {
            "workspace": ws, "name": name, "resource_subtype": "enum",
            "enum_options": [{"name": o, "color": colors.get(o.lower(), "none")} for o in options]}})
        return f["gid"], {o.get("name"): o["gid"] for o in f.get("enum_options") or []}

    def ensure_project_field(self, project: str, field: str) -> None:
        """Put the custom field on the board (shown on the card front), once."""
        for s in self._req("GET", f"/projects/{project}/custom_field_settings", params={"opt_fields": "custom_field.gid", "limit": 100}) or []:
            if ((s.get("custom_field") or {}).get("gid")) == field:
                return
        self._req("POST", f"/projects/{project}/addCustomFieldSetting", json={"data": {"custom_field": field, "is_important": True}})

    def set_fields(self, task: str, values: dict[str, str]) -> None:
        """Write custom field values ({field gid: text}) on a card."""
        self._req("PUT", f"/tasks/{task}", json={"data": {"custom_fields": values}})
