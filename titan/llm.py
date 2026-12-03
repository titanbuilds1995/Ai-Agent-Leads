"""The only module that talks to Claude.

Providers (config scoring.provider, or env TITAN_LLM):
- claude_code: the `claude -p` CLI on this machine, billed to Rodrigo's Claude Code plan (no API spend). Default.
- api:         the Anthropic API with ANTHROPIC_API_KEY (pay per token).
- rules:       deterministic keyword fallback, used when nothing else is available and in tests.
Rule (Rodrigo, 2026-10-24): always prefer what costs nothing extra over paid API calls.

- structured JSON output via output_config.format (json_schema)
- retry wrapper on retryable errors
- token + cost counter persisted to llm_usage
- a deterministic 'rules' provider used when no key is configured, when the API fails, or in tests
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any

from .util import log, retry

try:  # the SDK is optional at import time so tests run without it installed
    import anthropic
except Exception:  # pragma: no cover
    anthropic = None  # type: ignore[assignment]


class LLMUnavailable(Exception):
    pass


CLAUDE_CLI_PLACES = ["~/.local/bin/claude", "~/.claude/local/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
                     "~/.npm-global/bin/claude", "~/.volta/bin/claude"]


def find_claude_cli(name: str = "claude") -> str | None:
    """The Claude Code CLI, on PATH or in the usual install folders (make/cron often run with a short PATH)."""
    hit = shutil.which(name)
    if hit:
        return hit
    for place in CLAUDE_CLI_PLACES:
        p = os.path.expanduser(place)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


AUTH_RE = re.compile(r"not logged in|/login|invalid api key|oauth token|authentication_error|invalid bearer|unauthori[sz]ed|"
                     r"api error: 401|\b401\b.*(token|auth|key)", re.I)


def is_auth_error(err: str | None) -> bool:
    """A login failure (token refused / not logged in), as opposed to an outage, a timeout or bad output."""
    return bool(err and AUTH_RE.search(err))


def login_problem(cfg: Any, err: str | None) -> str | None:
    """Plain-English reason + fix when `claude -p` fails on the login. By the time this is shown the engine has already
    tried BOTH logins it has (the token saved in .env and the Mac's own Claude login), so one of them alone being bad
    never stops a rewrite. None when the error is something else."""
    if not is_auth_error(err):
        return None
    raw = " ".join((err or "").split())[:140]
    if not cfg.secret("CLAUDE_CODE_OAUTH_TOKEN"):
        return ("Claude is logged out for the background jobs: no token in .env and the Mac's own Claude login didn't work "
                f"either ({raw}). Fix once at the Mac: `make claude-login`")
    return ("both Claude logins on the Mac were refused, the token saved in .env and the Mac's own Claude login "
            f"({raw}). Fix at the Mac: `make claude-login`")


class LLM:
    def __init__(self, cfg: Any, conn=None, provider: str | None = None):
        self.cfg = cfg
        self.conn = conn
        self.model = cfg.get("scoring.model", "claude-sonnet-5-5")
        self.effort = cfg.get("scoring.effort", "low")
        self.pricing = cfg.get("llm_pricing_per_mtok", {})
        key = cfg.secret("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
        forced = provider or os.environ.get("TITAN_LLM")
        wanted = forced or cfg.get("scoring.provider", "claude_code")
        self.cli = find_claude_cli(cfg.get("scoring.claude_code_cli", "claude"))
        if wanted == "claude_code" and self.cli:
            self.provider = "claude_code"
        elif wanted == "claude_code" and not forced:
            # Claude Code CLI missing on this machine. Paid API only if Rodrigo switched it on (cost rule).
            paid_ok = cfg.get("scoring.allow_paid_api", False)
            self.provider = "claude" if (paid_ok and key and anthropic is not None) else "rules"
        else:
            self.provider = {"api": "claude"}.get(wanted, wanted)
        # scoring.provider: rules (or TITAN_LLM=rules) means "no Claude at all". Anything else that later sets provider to
        # "rules" (plan limit, 5 scoring failures in a row, no `claude` CLI) is a SCORING switch-off and never reaches the writer.
        self._off = wanted == "rules"
        self._plan = self.provider == "claude_code"   # started on the Claude Code plan (see _plan_writer)
        self.limit_hit: str | None = None
        self._client = None
        if self.provider == "claude":
            if anthropic is None or not key:
                raise LLMUnavailable("anthropic SDK or ANTHROPIC_API_KEY missing")
            self._client = anthropic.Anthropic(api_key=key, max_retries=0, timeout=120.0)
        self.session_cost = 0.0
        self.session_calls = 0
        self.session_failures = 0
        self.session_successes = 0
        self.last_error: str | None = None
        self.login_used: str | None = None    # 'token' or 'mac_login', whichever worked
        self._api_key = key
        self.login_fallbacks = 0              # calls that went to the paid API because every Claude login was refused

    def _paid_fallback_ok(self, purpose: str) -> bool:
        return (bool(self.cfg.get("scoring.paid_fallback_when_login_fails", False)) and bool(self._api_key)
                and anthropic is not None and not purpose.startswith("score"))

    def _api_client(self):
        if self._client is None:
            if anthropic is None or not self._api_key:
                raise LLMUnavailable("anthropic SDK or ANTHROPIC_API_KEY missing")
            self._client = anthropic.Anthropic(api_key=self._api_key, max_retries=0, timeout=120.0)
        return self._client

    @property
    def scoring_available(self) -> bool:
        """Claude for SCORING: the plan (or provider api). Switched off for the run on a plan limit, five failures in a row, or
        a missing `claude` CLI (provider becomes "rules")."""
        return self.provider in ("claude", "claude_code")

    @property
    def available(self) -> bool:
        """Claude for anything. The communication part (first emails, rewrites, replies, reply reading, card work) runs on the
        paid API (Rodrigo, 2026-10-27), so a scoring switch-off never turns the email writer into templates (Rodrigo,
        2026-11-17). Scoring code asks `scoring_available`."""
        return self.scoring_available or (not self._off and self._always_api("communication")) or self._plan_writer("communication")

    def available_for(self, purpose: str) -> bool:
        if purpose.startswith("score"):
            return self.scoring_available
        return self.scoring_available or (not self._off and self._always_api(purpose)) or self._plan_writer(purpose)

    def _plan_writer(self, purpose: str) -> bool:
        """Communication on the Claude Code plan (communication_provider: claude_code; Rodrigo, 2026-12-03: API credit empty).
        Scoring's own switch-off (five failures in a row) never reaches the writer; a real plan limit does."""
        return self._plan and not self._off and not self.limit_hit and not purpose.startswith("score")

    def _claude_code(self, purpose: str, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        """One `claude -p` call on the Claude Code plan. The API key is removed from the child's environment so the plan,
        not API credit, is used (in -p mode an ANTHROPIC_API_KEY always wins). Runs in an empty folder so no project
        CLAUDE.md or settings leak into the prompt; tools are disabled."""
        cli = self.cli or self.cfg.get("scoring.claude_code_cli", "claude")
        cmd = [cli, "-p", "--model", self.cfg.get("scoring.claude_code_model", "sonnet"), "--output-format", "json",
               "--json-schema", json.dumps(schema), "--tools", "", "--max-turns", "3", "--no-session-persistence",
               "--system-prompt", system]
        base = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")}
        if not base.get("USER") or not base.get("LOGNAME"):          # cron leaves USER unset; the Mac's Claude login then answers
            import getpass                                           # "Not logged in" although it is logged in (found 2026-12-03)
            base["USER"] = base["LOGNAME"] = base.get("USER") or base.get("LOGNAME") or getpass.getuser()
        tok = self.cfg.secret("CLAUDE_CODE_OAUTH_TOKEN")
        # Two logins, tried in turn: the `claude setup-token` token saved in .env, then the Mac's own Claude login (keychain).
        # Either one alone used to be a single point of failure: a refused token stopped every rewrite even while the Mac's
        # login worked, which is why it seemed to "fix itself" at times (Rodrigo, 2026-10-26: solve it once and for all).
        logins = ([("token", {**base, "CLAUDE_CODE_OAUTH_TOKEN": tok})] if tok else []) + [("mac_login", base)]
        if self.login_used and len(logins) > 1:                       # the one that worked last goes first this run
            logins.sort(key=lambda kv: kv[0] != self.login_used)
        errors: list[str] = []
        for name, env in logins:
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    proc = subprocess.run(cmd, input=user, capture_output=True, text=True, cwd=tmp, env=env,
                                          timeout=int(self.cfg.get("scoring.claude_code_timeout_s", 600)))
            except subprocess.TimeoutExpired as e:      # str(e) would carry the whole prompt; keep the error short
                return self._cc_fail(purpose, f"TimeoutExpired: no answer after {e.timeout:.0f}s")
            except OSError as e:
                return self._cc_fail(purpose, f"{type(e).__name__}: {e}")
            try:
                out_env = json.loads(proc.stdout or "{}")
            except json.JSONDecodeError:
                out_env = {}
            failed = proc.returncode != 0 or out_env.get("is_error")
            err = f"{out_env.get('result') or ''} {proc.stderr or ''}".strip()
            if failed and is_auth_error(err):
                errors.append(f"{name}: {err[:200]}")
                log.warning("claude_code login %s refused, trying the next one: %s", name, err[:200])
                continue
            if self.login_used != name:
                log.info("claude_code: using login %s", name)
            self.login_used = name
            break
        else:
            err = " | ".join(errors)[:400]
            if self._paid_fallback_ok(purpose):
                # Rodrigo, 2026-10-27 ("we've been through this so many times"): the Mac's Claude login is the one thing that
                # keeps breaking (token revoked, keychain locked when he's away). With scoring.paid_fallback_when_login_fails
                # on, card work falls back to the paid API instead of stalling. Scoring batches never do (volume).
                log.warning("claude_code:%s: every login refused (%s); using the paid API for this call", purpose, err[:160])
                self.login_fallbacks += 1
                return self._api(purpose, system, user, schema)
            return self._cc_fail(purpose, err)
        env_out = out_env
        text = f"{env_out.get('result') or ''} {proc.stderr or ''}"
        low = text.lower()
        if "usage limit" in low or "session limit" in low or "weekly limit" in low or "hit your limit" in low:
            self.limit_hit = text.strip()[:300]
            self.provider = "rules"          # stop calling until the next run; the rest are scored by rules
            log.warning("Claude Code plan limit reached: %s", self.limit_hit)
            return self._cc_fail(purpose, self.limit_hit)
        if proc.returncode != 0 or env_out.get("is_error"):
            return self._cc_fail(purpose, text.strip()[:300] or f"exit {proc.returncode}")
        out = env_out.get("structured_output")
        if out is None:
            try:
                out = json.loads(env_out.get("result") or "")
            except (json.JSONDecodeError, TypeError):
                return self._cc_fail(purpose, "no structured output")
        self.session_successes += 1
        self._record(purpose, 0, 0, ok=True, model=f"claude_code:{self.cfg.get('scoring.claude_code_model', 'sonnet')}")
        return out

    def _cc_fail(self, purpose: str, err: str) -> None:
        log.error("claude_code:%s failed: %s", purpose, err)
        self.session_failures += 1
        self.last_error = err
        self._record(purpose, 0, 0, ok=False, model="claude_code")
        return None

    def _cost(self, model: str, inp: int, out: int) -> float:
        if model.startswith("claude_code"):
            return 0.0            # included in the Claude Code plan
        p = self.pricing.get(model) or {"input": 3.0, "output": 15.0}
        return (inp * p["input"] + out * p["output"]) / 1_000_000

    def structured(self, purpose: str, system: str, user: str, schema: dict[str, Any], max_tokens: int = 1024) -> dict[str, Any] | None:
        """Return a dict matching schema, or None when the API is unavailable/refused (caller falls back to rules)."""
        if not self._off and self._always_api(purpose):      # before the availability check: scoring's switch-off is not ours
            return self._api(purpose, system, user, schema, max_tokens)
        if self._plan_writer(purpose):
            return self._claude_code(purpose, system, user, schema)
        if not self.scoring_available:
            return None
        if self.provider == "claude_code":
            return self._claude_code(purpose, system, user, schema)
        return self._api(purpose, system, user, schema, max_tokens)

    def _always_api(self, purpose: str) -> bool:
        """Rodrigo, 2026-10-27: the communication part (card rewrites, answers, reply drafts, first emails, reply reading) runs on
        the paid API all the time, so it never waits on the Mac's Claude login. Scoring stays on the plan (volume)."""
        return (self.cfg.get("scoring.communication_provider", "claude_code") == "api" and bool(self._api_key)
                and anthropic is not None and not purpose.startswith("score"))

    def _api(self, purpose: str, system: str, user: str, schema: dict[str, Any], max_tokens: int = 1024) -> dict[str, Any] | None:
        """One paid Messages API call (provider api, or the login fallback above)."""
        client = self._api_client()
        a = anthropic

        def call():
            return client.messages.create(
                model=self.model, max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            )

        try:
            resp = retry(call, attempts=4, base=2.0,
                         retry_on=(a.RateLimitError, a.InternalServerError, a.APIConnectionError, a.APITimeoutError),
                         what=f"claude:{purpose}")
        except a.AuthenticationError as e:
            self._record(purpose, 0, 0, ok=False)
            raise LLMUnavailable(f"authentication failed: {e.message}") from e
        except Exception as e:  # noqa: BLE001
            log.error("claude:%s failed: %s", purpose, e)
            self.session_failures += 1
            self.last_error = f"{type(e).__name__}: {getattr(e, 'message', e)}"[:300]
            self._record(purpose, 0, 0, ok=False)
            return None
        usage = getattr(resp, "usage", None)
        inp = getattr(usage, "input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        self.session_successes += 1
        self._record(purpose, inp, out, ok=True, model=resp.model)
        if resp.stop_reason == "refusal":
            log.warning("claude:%s refused (%s)", purpose, getattr(getattr(resp, "stop_details", None), "category", None))
            return None
        if resp.stop_reason == "max_tokens":
            log.warning("claude:%s hit max_tokens", purpose)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            log.error("claude:%s returned non-JSON", purpose)
            return None

    def transcribe_image(self, purpose: str, data: bytes, media_type: str, prompt: str, schema: dict[str, Any], max_tokens: int = 4000) -> dict[str, Any] | None:
        """One paid API call that reads an image (a screenshot of a P&L, say) and returns JSON per schema. None when the API key is
        missing or the call fails: the caller says so on the card. (Rodrigo, 2026-11-10: a "Year-to-date" screenshot on a 1031 card.)"""
        if anthropic is None or not self._api_key:
            return None
        import base64
        client = self._api_client()
        a = anthropic

        def call():
            return client.messages.create(
                model=self.model, max_tokens=max_tokens,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(data).decode()}},
                    {"type": "text", "text": prompt}]}],
                output_config={"format": {"type": "json_schema", "schema": schema}},
            )

        try:
            resp = retry(call, attempts=3, base=2.0, retry_on=(a.RateLimitError, a.InternalServerError, a.APIConnectionError, a.APITimeoutError),
                         what=f"claude:{purpose}")
        except Exception as e:  # noqa: BLE001
            log.error("claude:%s failed: %s", purpose, e)
            self.last_error = f"{type(e).__name__}: {getattr(e, 'message', e)}"[:300]
            self._record(purpose, 0, 0, ok=False)
            return None
        usage = getattr(resp, "usage", None)
        self._record(purpose, getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0, ok=True, model=resp.model)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    def read_images(self, purpose: str, images: list[tuple[bytes, str]], prompt: str, schema: dict[str, Any], system: str | None = None,
                    max_tokens: int = 600) -> dict[str, Any] | None:
        """One paid API call that looks at several pictures (listing photos, condition.py) and returns JSON per schema. None when
        Claude is switched off, the key is missing or the call fails."""
        if self._off or anthropic is None or not self._api_key or not images:
            return None
        import base64
        client = self._api_client()
        a = anthropic
        content: list[dict[str, Any]] = [{"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(data).decode()}}
                                         for data, mt in images]
        content.append({"type": "text", "text": prompt})
        kw: dict[str, Any] = {"system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]} if system else {}

        def call():
            return client.messages.create(model=self.model, max_tokens=max_tokens, messages=[{"role": "user", "content": content}],
                                          output_config={"format": {"type": "json_schema", "schema": schema}}, **kw)

        try:
            resp = retry(call, attempts=3, base=2.0, retry_on=(a.RateLimitError, a.InternalServerError, a.APIConnectionError, a.APITimeoutError),
                         what=f"claude:{purpose}")
        except Exception as e:  # noqa: BLE001
            log.error("claude:%s failed: %s", purpose, e)
            self.session_failures += 1
            self.last_error = f"{type(e).__name__}: {getattr(e, 'message', e)}"[:300]
            self._record(purpose, 0, 0, ok=False)
            return None
        usage = getattr(resp, "usage", None)
        self._record(purpose, getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0, ok=True, model=resp.model)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    def _record(self, purpose: str, inp: int, out: int, ok: bool, model: str | None = None) -> None:
        model = model or self.model
        cost = self._cost(model, inp, out)
        self.session_cost += cost
        self.session_calls += 1
        if self.conn is not None:
            from . import db
            db.record_usage(self.conn, model, purpose, inp, out, cost, ok)


def ready(llm: Any, purpose: str) -> bool:
    """`llm.available_for(purpose)` for the real LLM; plain `available` for test doubles that only carry that flag."""
    if llm is None:
        return False
    fn = getattr(llm, "available_for", None)
    return bool(fn(purpose)) if callable(fn) else bool(getattr(llm, "available", False))
