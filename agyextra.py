# -*- coding: utf-8 -*-
"""This fork's additions to AGY mode, kept out of agyworker.py so that file stays the original
project's (its updates then merge cleanly). agyworker calls in here from one-line hooks.

  - find_winget(): `agy` where WinGet installs it, for a session started before the install.
  - known_models(): what the model menu offers until agy has reported its own list: the last
    list it reported on this machine, else a built-in one.
  - usage_pools() / pool_for(): agy meters Google's models and the third-party ones (Claude,
    GPT) apart, so the overlay shows the allowance the model in use draws on.
"""
import glob
import json
import os
import sys

from config import STATE_FILE

_CACHE = STATE_FILE.parent / "agy_models_cache.json"
# `agy acp`'s own list, 2026-12-30 (agy 1.6.5).
_BUILTIN = (("gemini-4-neon", "Gemini Neon"), ("gemini-4-carbon", "Gemini Carbon"),
            ("gemini-helium", "Gemini Helium"), ("gemini-4-hydrogen", "Gemini Hydrogen"),
            ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
            ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
            ("claude-opus-5-5", "Claude Opus 5.5"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"))


def find_winget(local=None):
    """agy.exe as WinGet leaves it (its Links alias, else the package folder), or ""."""
    local = os.environ.get("LOCALAPPDATA") if local is None else local
    if sys.platform != "win32" or not local:
        return ""
    base = os.path.join(local, "Microsoft", "WinGet")
    hits = [os.path.join(base, "Links", "agy.exe")]
    hits += sorted(glob.glob(os.path.join(glob.escape(base), "Packages",
                                          "Google.AntigravityCLI*", "agy.exe")))
    return next((h for h in hits if os.path.isfile(h)), "")


def _valid(models):
    return [m for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)
            and isinstance(m.get("label"), str) and isinstance(m.get("efforts"), list)] \
        if isinstance(models, list) else []


def remember_models(models):
    """Keep agy's reported list for the next launch. Best effort."""
    try:
        _CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"models": models}), "utf-8")
        os.replace(tmp, _CACHE)
    except Exception:
        pass


def known_models():
    try:
        saved = _valid(json.loads(_CACHE.read_text("utf-8")).get("models"))
    except Exception:
        saved = []
    return saved or [{"id": i, "label": lbl, "efforts": []} for i, lbl in _BUILTIN]


def pool_for(model):
    return "claude_gpt" if str(model or "").lower().startswith(("claude", "gpt")) else "gemini"


def usage_pools(stdout, parse):
    """`agy usage --json` → {pool: {window: reading}}, each pool's groups read by `parse`
    (agyworker's own parser, which keeps the reading furthest along). None when there is nothing to read."""
    try:
        groups = json.loads(stdout)["command"]["data"]["groups"]
    except Exception:
        return None
    by_pool = {}
    for g in groups if isinstance(groups, list) else []:
        name = str(g.get("name") or "").lower() if isinstance(g, dict) else ""
        by_pool.setdefault("claude_gpt" if "claude" in name or "gpt" in name else "gemini",
                           []).append(g)
    pools = {p: parse(json.dumps({"command": {"data": {"groups": gs}}}))
             for p, gs in by_pool.items()}
    return {p: wins for p, wins in pools.items() if wins} or None


def pick_pool(pools, model):
    """The windows the model in use draws on; with only the other pool reported, that one."""
    return (pools or {}).get(pool_for(model)) or next(iter((pools or {}).values()), None)
