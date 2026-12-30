# -*- coding: utf-8 -*-
"""Route Claude and Codex through a local TeamClaude gateway when one is running.

WHY THIS EXISTS
TeamClaude (default http://127.0.0.1:3456) pools several Claude and Codex subscriptions
behind one loopback endpoint. A machine whose own `claude` login is unusable (for example
an org account that answers "Your organization has disabled Claude subscription access for
Claude Code") can still work through the pool. This module notices a running TeamClaude
and hands the workers the settings that point their CLI at it:

  * Claude: ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN (TeamClaude accepts a fixed loopback
    bearer token and swaps in a pooled account's credentials);
  * Codex: the same `-c model_provider=...` overrides the `tcodex` launcher passes, placed
    after the `app-server` subcommand.

When TeamClaude is not running, or has no enabled account for that provider, every function
returns None and the workers start the CLI directly, exactly as they did before.

The user's own setup always wins. An API key, Bedrock, Vertex, or a base URL that points
somewhere else means the user chose a backend, and no route is offered.

Settings (an env var beats config.json, which beats the default):
  CLAUDE_OVERLAY_TEAMCLAUDE=0        never route (also "false" / "no" / "off")
  CLAUDE_OVERLAY_TEAMCLAUDE_URL      gateway address, default http://127.0.0.1:3456
  CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN    loopback bearer token, default "teamclaude-loopback"

Leaf module: stdlib only. Nothing here raises; a failed probe is None.
"""
import json
import os
import threading
import time
import urllib.request

DEFAULT_URL = "http://127.0.0.1:3456"
DEFAULT_TOKEN = "teamclaude-loopback"
DEFAULT_CODEX_IDLE_MS = 1_620_000       # tcodex's figure for its default holdSeconds (1500)

_HIT_TTL = 20.0     # seconds a successful probe is reused
_MISS_TTL = 5.0     # seconds a failed probe is reused, so a TeamClaude started later is
                    # picked up within a few seconds without probing on every call
_MAX_BODY = 4 * 1024 * 1024

_lock = threading.Lock()
_cache = {"at": 0.0, "url": None, "data": None}

_OFF = ("0", "false", "no", "off")


# ── settings ──

def _config_value(name, default):
    try:
        import config        # already imported by the app; only read here, never required
        return getattr(config, name, default)
    except Exception:
        return default


def enabled():
    """False when the user has turned auto-routing off."""
    v = os.environ.get("CLAUDE_OVERLAY_TEAMCLAUDE")
    if v is not None and v.strip():
        return v.strip().lower() not in _OFF
    return bool(_config_value("TEAMCLAUDE", True))


def explicitly_enabled():
    """True only when CLAUDE_OVERLAY_TEAMCLAUDE is set to an on value. Used where routing
    must be opted into rather than assumed (a test's fake Codex server)."""
    v = (os.environ.get("CLAUDE_OVERLAY_TEAMCLAUDE") or "").strip().lower()
    return bool(v) and v not in _OFF


def base_url():
    v = (os.environ.get("CLAUDE_OVERLAY_TEAMCLAUDE_URL") or "").strip()
    if not v:
        v = str(_config_value("TEAMCLAUDE_URL", "") or "").strip() or DEFAULT_URL
    return v.rstrip("/")


def token():
    return (os.environ.get("CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN") or "").strip() or DEFAULT_TOKEN


def _same_url(a, b):
    def norm(u):
        u = (u or "").strip().rstrip("/").lower()
        return u.replace("://localhost", "://127.0.0.1")
    return norm(a) == norm(b)


# ── probing ──

def _fetch_status(url, timeout):
    req = urllib.request.Request(url + "/teamclaude/status",
                                 headers={"Accept": "application/json",
                                          "User-Agent": "claude-overlay"})
    # A local gateway: never go through a system HTTP proxy to reach it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        body = r.read(_MAX_BODY)
    return json.loads(body.decode("utf-8", "replace"))


def _valid(data):
    return (isinstance(data, dict) and isinstance(data.get("server"), dict)
            and isinstance(data.get("accounts"), list))


def probe_status(force=False, timeout=1.0):
    """TeamClaude's /teamclaude/status as a dict, or None when it isn't reachable, isn't
    TeamClaude, or routing is turned off. Cached briefly (see _HIT_TTL / _MISS_TTL)."""
    if not enabled():
        return None
    url = base_url()
    now = time.monotonic()
    with _lock:
        if (not force and _cache["url"] == url and _cache["at"]
                and now - _cache["at"] < (_HIT_TTL if _cache["data"] else _MISS_TTL)):
            return _cache["data"]
    try:
        data = _fetch_status(url, timeout)
        if not _valid(data):
            data = None
    except Exception:
        data = None
    with _lock:
        _cache.update(at=time.monotonic(), url=url, data=data)
    return data


def reset_cache():
    with _lock:
        _cache.update(at=0.0, url=None, data=None)


def _provider_of(acct):
    return str(acct.get("provider") or "anthropic").lower()


def _enabled_accounts(data, provider):
    if not _valid(data):
        return []
    return [a for a in data["accounts"]
            if isinstance(a, dict) and not a.get("disabled") and _provider_of(a) == provider]


# ── routes ──

def _claude_overridden():
    env = os.environ
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
                 "CLAUDE_CODE_GATEWAY_URL"):
        if (env.get(name) or "").strip():
            return True
    for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        v = (env.get(name) or "").strip().lower()
        if v and v not in _OFF:
            return True
    custom = (env.get("ANTHROPIC_BASE_URL") or "").strip()
    if custom and not _same_url(custom, base_url()):
        return True
    if not custom and (env.get("ANTHROPIC_AUTH_TOKEN") or "").strip():
        return True             # a pre-minted token for the real API, not for TeamClaude
    return False


def claude_route(force=False):
    """{"base_url", "auth_token"} when Claude should go through TeamClaude, else None."""
    if not enabled() or _claude_overridden():
        return None
    if not _enabled_accounts(probe_status(force=force), "anthropic"):
        return None
    url = base_url()
    tok = token()
    if _same_url(os.environ.get("ANTHROPIC_BASE_URL"), url):
        tok = (os.environ.get("ANTHROPIC_AUTH_TOKEN") or "").strip() or tok
    return {"base_url": url, "auth_token": tok}


def claude_env(route):
    """The env overrides that point a spawned `claude` at a route from claude_route().

    The SDK layers ClaudeAgentOptions.env over os.environ and cannot remove a variable, so
    the competing credentials are set to "" (the CLI treats an empty value as unset)."""
    if not route:
        return {}
    return {"ANTHROPIC_BASE_URL": route["base_url"],
            "ANTHROPIC_AUTH_TOKEN": route["auth_token"],
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": ""}


def _codex_idle_ms(data):
    hold = None
    for src in (data, data.get("server") if isinstance(data, dict) else None):
        if isinstance(src, dict) and isinstance(src.get("holdSeconds"), (int, float)) \
                and not isinstance(src.get("holdSeconds"), bool):
            hold = src["holdSeconds"]
            break
    if hold is None:
        return DEFAULT_CODEX_IDLE_MS
    return int(max(300_000, (hold + 120) * 1000))


def codex_config_args(url, idle_ms=DEFAULT_CODEX_IDLE_MS):
    """The `-c` overrides tcodex passes, plus requires_openai_auth=false so app-server never
    asks for a local OpenAI login (verified against codex-cli 0.177.3: initialize,
    account/read, model/list and a full turn all succeed with no local Codex login)."""
    return [
        "-c", 'model_provider="teamclaude"',
        "-c", 'model_providers.teamclaude.name="teamclaude"',
        "-c", "model_providers.teamclaude.base_url=" + json.dumps(f"{url}/backend-api/codex"),
        "-c", 'model_providers.teamclaude.wire_api="responses"',
        "-c", "model_providers.teamclaude.supports_standalone_web_search=true",
        "-c", "model_providers.teamclaude.requires_openai_auth=false",
        "-c", f"model_providers.teamclaude.stream_idle_timeout_ms={int(idle_ms)}",
    ]


def codex_route(force=False):
    """{"base_url", "config_args"} when Codex should go through TeamClaude, else None."""
    if not enabled():
        return None
    if (os.environ.get("OPENAI_API_KEY") or "").strip() \
            or (os.environ.get("OPENAI_BASE_URL") or "").strip():
        return None
    data = probe_status(force=force)
    if not _enabled_accounts(data, "codex"):
        return None
    url = base_url()
    return {"base_url": url, "config_args": codex_config_args(url, _codex_idle_ms(data))}


# ── quota ──

def _num(v):
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else float(v)


def _reset_seconds(v):
    v = _num(v)
    if v is None:
        return None
    return v / 1000.0 if v > 1e11 else v      # TeamClaude stamps are epoch milliseconds


def quota_for(provider, force=False):
    """The active TeamClaude account's allowance for `provider` ("anthropic" / "codex"), in
    the shape usage.py's poll emits: {"windows": {"five_hour": {...}, "seven_day": {...}}},
    utilization 0-1 and resets_at in epoch seconds. None when nothing usable is known."""
    data = probe_status(force=force)
    accts = _enabled_accounts(data, provider)
    if not accts:
        return None
    current = None
    cur = data.get("currentAccounts")
    if isinstance(cur, dict):
        current = cur.get(provider)
    if current is None and provider == "anthropic":
        current = data.get("currentAccount")
    chosen = next((a for a in accts if current and a.get("name") == current), None)
    if chosen is None:
        chosen = next((a for a in accts if isinstance(a.get("quota"), dict)
                       and _num(a["quota"].get("unified5h")) is not None), accts[0])
    q = chosen.get("quota")
    if not isinstance(q, dict):
        return None
    wins = {}
    for name, key in (("five_hour", "unified5h"), ("seven_day", "unified7d")):
        u = _num(q.get(key))
        if u is None:
            continue
        wins[name] = {"utilization": max(0.0, u), "resets_at": _reset_seconds(q.get(key + "Reset"))}
    return {"windows": wins} if wins else None
