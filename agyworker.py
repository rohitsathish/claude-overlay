# -*- coding: utf-8 -*-
"""The background AntiGravity worker: drives the `agy` CLI over its persistent
`--input-format stream-json --output-format stream-json` NDJSON stdio protocol.

Speaks the UI's existing event vocabulary ("delta", "think", "tool", "result",
"turn_done", "session", "model", "effort", "permission_mode", "ctx", "ctx_tokens",
"agy_models", "agy_quota", "agy_auth", "quota", "ready", "system", "error"),
matching ClaudeWorker and CodexWorker.

Verified against live `agy` 1.6.4:
  * Input message:
    {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": "..."}]}}
    (Only "text" content blocks are accepted in stream-json; images/PDFs pass as paths
     with --add-dir for SHOT_DIR, and .docx/.pptx/.pdf text is extracted locally.)
  * Output NDJSON events:
    - {"event": "init", "conversation_id": "...", "init": {"model": "...", ...}}
    - {"event": "step_update", "step_update": {"step_index": N, "state": "ACTIVE|DONE",
       "step_type": "user_input|system_message|agent_response|tool", "text_delta": "...",
       "tool_name": "...", "tool_info": {"parameters": {...}}, "usage": {...}}}
    - {"event": "result", "result": {"conversation_id": "...", "status": "SUCCESS|ERROR",
       "response": "...", "error": "...", "usage": {...}, "finished_reason": "..."}}
  * Effort & model:
    `agy models` returns concrete suffixed ids like `gemini-4-hydrogen-low`. Passing
    a conflicting `--effort` flag alongside a suffixed `--model` is rejected with exit 1,
    so effort selection maps onto the family's concrete id and omits `--effort` whenever
    the selected id already encodes its effort suffix.
  * Mode:
    `--mode plan` (read-only) must NOT be paired with `--disable-slash-commands`
    (agy warns it has no effect). Full access uses `--dangerously-skip-permissions`
    (or config.AGY_PERMISSION_MODE).
  * Usage & auth:
    `agy usage --json` reports `remaining_fraction` per pool (`Gemini Models` /
    `Claude and GPT models`); utilization = 1 - remaining_fraction.
    `agy login --status` exits 0 when signed in and 1 when signed out.
"""

import collections
import glob
import json
import math
import ntpath
import os
import posixpath
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from config import (
    AGY_EFFORT,
    AGY_FALLBACK_MODELS,
    AGY_MODEL,
    AGY_PERMISSION_MODE,
    AGY_SYSTEM_APPEND,
    AUTH_CHECK_INTERVAL,
    DISCONNECT_TIMEOUT,
    IMAGE_EXTS,
    MAX_INLINE_DOC_BYTES,
    MAX_INLINE_DOC_CHARS,
    MAX_INLINE_DOC_TOTAL_CHARS,
    MAX_INLINE_IMAGES,
    MAX_INLINE_IMAGE_BYTES,
    MAX_INLINE_TOTAL_BYTES,
    QUERY_TIMEOUT,
    RECV_IDLE_TIMEOUT,
    SHOT_DIR,
    STATE_FILE,
    TOOL_IDLE_TIMEOUT,
    WORKING_DIR,
)
from debuglog import DEBUG_LOG, _UIQueueTap, dbg

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_CREATE_NEW_PROCESS_GROUP = 0x00000200 if sys.platform == "win32" else 0
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_SUFFIX_RE = re.compile(
    r"^(?P<base>.+)-(?P<eff>none|minimal|low|medium|high|xhigh|max)$", re.IGNORECASE
)
_LABEL_EFFORT_RE = re.compile(
    r"\s*\((?:none|minimal|low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE
)
_MODELS_CACHE_FILE = STATE_FILE.parent / "agy_models_cache.json"
_MODELS_CACHE_TTL_S = 6 * 3600
_PROBE_TIMEOUT_S = 25
_RATE_POLL_S = 60
_QUOTA_WARN_AT = 0.75
_QUOTA_HOT_AT = 0.90

_TOOL_NAME_MAP = {
    "read_file": "Read",
    "view_file": "Read",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "write_file": "Write",
    "write_to_file": "Write",
    "notebook_edit": "NotebookEdit",
    "run_command": "Bash",
    "send_command_input": "Bash",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "list_dir": "Glob",
    "search_web": "WebSearch",
    "read_url_content": "WebFetch",
    "invoke_subagent": "Task",
    "generate_image": "ImageGen",
}


# ── CLI discovery ────────────────────────────────────────────────────────────

def _candidate_agy_paths(env=None, platform_name=None, home=None):
    """Common install locations for `agy` / `agy.exe` beyond PATH."""
    env = os.environ if env is None else env
    platform_name = sys.platform if platform_name is None else platform_name
    home = str(Path.home()) if home is None else str(home)
    join = ntpath.join if platform_name == "win32" else posixpath.join
    out = []
    if platform_name == "win32":
        local = env.get("LOCALAPPDATA") or ""
        profile = env.get("USERPROFILE") or home
        appdata = env.get("APPDATA") or ""
        if local:
            out.append(join(local, "Microsoft", "WinGet", "Links", "agy.exe"))
            pkg_root = join(local, "Microsoft", "WinGet", "Packages")
            if os.path.isdir(pkg_root):
                for pat in (
                    join(pkg_root, "Google.AntigravityCLI*", "agy.exe"),
                    join(pkg_root, "Google.AntigravityCLI*", "*", "agy.exe"),
                    join(pkg_root, "*Antigravity*", "agy.exe"),
                ):
                    out.extend(sorted(glob.glob(pat)))
            out.append(join(local, "Programs", "antigravity", "agy.exe"))
            out.append(join(local, "Programs", "AntigravityCLI", "agy.exe"))
            out.append(join(local, "Programs", "agy", "agy.exe"))
        if profile:
            out.append(join(profile, ".local", "bin", "agy.exe"))
        if appdata:
            out.append(join(appdata, "npm", "agy.cmd"))
            out.append(join(appdata, "npm", "agy.exe"))
    else:
        out.extend([
            join(home, ".local", "bin", "agy"),
            "/opt/homebrew/bin/agy",
            "/usr/local/bin/agy",
        ])
    return out


def agy_command():
    """The argv that starts `agy`, or None when it isn't installed.

    CLAUDE_OVERLAY_AGY_CMD (a JSON list) replaces it outright for tests.
    Otherwise checks PATH (`shutil.which("agy")`, honouring PATHEXT on Windows)
    and then common WinGet / %LOCALAPPDATA% / ~/.local/bin install locations."""
    override = os.environ.get("CLAUDE_OVERLAY_AGY_CMD")
    if override:
        try:
            argv = json.loads(override)
            if isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv):
                return argv
        except Exception:
            pass
    exe = shutil.which("agy")
    if exe:
        return [exe]
    for cand in _candidate_agy_paths():
        if os.path.isfile(cand):
            return [cand]
    return None


def _cli_signature(argv):
    """Cheap (argv, size, mtime_ns) key for caching `agy models`."""
    if not argv:
        return None
    path = argv[0]
    try:
        st = os.stat(path)
        return f"{'|'.join(argv)}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        return "|".join(argv)


# ── Models & effort mapping ──────────────────────────────────────────────────

def _strip_ansi(text):
    return _ANSI_RE.sub("", text or "")


def _split_model_entry(model_id, label):
    """Build a normalized model dict with family + effort metadata."""
    mid = str(model_id).strip()
    lbl = str(label or mid).strip()
    m = _EFFORT_SUFFIX_RE.match(mid)
    if m:
        family_id = m.group("base")
        effort = m.group("eff").lower()
        family_label = _LABEL_EFFORT_RE.sub("", lbl).strip() or family_id
    else:
        family_id = mid
        effort = None
        family_label = lbl
    return {
        "id": mid,
        "label": lbl,
        "family_id": family_id,
        "family_label": family_label,
        "effort": effort,
    }


def fallback_models():
    """Built-in catalog used only when `agy models` fails and no cache exists."""
    return [_split_model_entry(mid, lbl) for mid, lbl in AGY_FALLBACK_MODELS]


def parse_agy_models(output):
    """Parse `agy models` stdout into normalized model dicts.

    Accepts live piped TSV (`<id>\\t<Display Name>`) as well as column-padded
    output (`<id>  <Display Name>`) after stripping ANSI codes and spinner lines."""
    if not output:
        return []
    out = []
    seen = set()
    cleaned = _strip_ansi(output)
    for raw_line in cleaned.replace("\r", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("fetching ") or low.startswith("loading ") or low.startswith("error:"):
            continue
        if "\t" in line:
            parts = line.split("\t", 1)
        else:
            parts = re.split(r"\s{2,}", line, maxsplit=1)
        if not parts:
            continue
        mid = parts[0].strip()
        if not mid or not re.fullmatch(r"[A-Za-z0-9._:/-]+", mid):
            continue
        # Ignore bare header words like "ID" or "Model"
        if len(parts) < 2 and mid.lower() in ("id", "model", "models"):
            continue
        lbl = parts[1].strip() if len(parts) > 1 and parts[1].strip() else mid
        if mid in seen:
            continue
        seen.add(mid)
        out.append(_split_model_entry(mid, lbl))
    return out


def group_model_families(models):
    """Group concrete model entries into menu families while preserving catalog order.

    Returns [{"family_id", "family_label", "efforts": [...], "variants": {eff: id},
              "default_id": id, "default_effort": eff_or_none}, ...]."""
    groups = {}
    order = []
    for m in (models or []):
        if not isinstance(m, dict) or not m.get("id"):
            continue
        fid = m.get("family_id") or m["id"]
        flbl = m.get("family_label") or m.get("label") or fid
        eff = m.get("effort")
        if fid not in groups:
            groups[fid] = {
                "family_id": fid,
                "family_label": flbl,
                "variants": {},
                "default_id": m["id"],
                "default_effort": eff,
            }
            order.append(fid)
        g = groups[fid]
        if eff:
            g["variants"][eff] = m["id"]
        else:
            g["default_id"] = m["id"]
    result = []
    for fid in order:
        g = groups[fid]
        efforts = [e for e in _EFFORT_ORDER if e in g["variants"]]
        for e in g["variants"]:
            if e not in efforts:
                efforts.append(e)
        g["efforts"] = efforts
        if efforts:
            pref = next((e for e in ("medium", "low", "high", "xhigh") if e in g["variants"]),
                        efforts[0])
            g["default_effort"] = pref
            g["default_id"] = g["variants"][pref]
        result.append(g)
    return result


def resolve_model_and_effort(models, wanted_model=None, wanted_effort=None):
    """Resolve (model_spec, effort_spec) against the catalog without flag conflicts.

    Returns (concrete_model_id, cli_effort_arg, display_effort, family_dict_or_None).
    Whenever `concrete_model_id` already carries an effort suffix (`-low`, `-high`, etc.),
    `cli_effort_arg` is None so `agy` never rejects it as conflicting with `--effort`."""
    catalog = list(models or []) or fallback_models()
    families = group_model_families(catalog)
    by_id = {m["id"]: m for m in catalog if m.get("id")}
    by_fam = {g["family_id"]: g for g in families}
    eff_want = (wanted_effort or "").strip().lower()
    mod_want = (wanted_model or "").strip()

    chosen_fam = None
    exact = None
    if mod_want in by_id:
        exact = by_id[mod_want]
        chosen_fam = by_fam.get(exact.get("family_id"))
    elif mod_want in by_fam:
        chosen_fam = by_fam[mod_want]
    elif not mod_want:
        chosen_fam = by_fam.get(AGY_MODEL) or (families[0] if families else None)
    else:
        # Unknown/future concrete model id passed directly by user config.
        m = _EFFORT_SUFFIX_RE.match(mod_want)
        if m:
            return mod_want, None, m.group("eff").lower(), None
        cli_eff = eff_want if eff_want in _EFFORT_ORDER else None
        return mod_want, cli_eff, (cli_eff or eff_want), None

    if chosen_fam is None:
        return mod_want or None, None, eff_want, None

    variants = chosen_fam["variants"]
    if variants:
        if eff_want in variants:
            eff_used = eff_want
        elif exact is not None and (not eff_want or eff_want == "auto") and exact.get("effort"):
            eff_used = exact["effort"]
        elif eff_want == "auto" or not eff_want:
            eff_used = chosen_fam["default_effort"]
        else:
            # Requested effort isn't offered by this family: pick nearest available.
            if exact is not None and exact.get("effort"):
                eff_used = exact["effort"]
            else:
                eff_used = chosen_fam["default_effort"]
        display = "auto" if eff_want == "auto" else eff_used
        return variants[eff_used], None, display, chosen_fam

    # Un-suffixed model (e.g. gemini-pro-orchestrator-neon): safe to omit or pass --effort.
    cli_eff = None
    return chosen_fam["default_id"], cli_eff, (eff_want if eff_want in ("", "auto") else "auto"), chosen_fam


def context_window_for(model_id):
    """Best-known context window size in tokens for an `agy` model id."""
    low = str(model_id or "").lower()
    if not low:
        return None
    if low.startswith("claude-"):
        return 200_000
    if low.startswith("gemini-"):
        return 1_000_000
    return None


def _load_models_cache():
    try:
        data = json.loads(_MODELS_CACHE_FILE.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_models_cache(sig, models):
    try:
        _MODELS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MODELS_CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({
            "signature": sig,
            "fetched_at": time.time(),
            "models": models,
        }), "utf-8")
        os.replace(tmp, _MODELS_CACHE_FILE)
    except Exception:
        pass


def load_models(argv=None, use_cache=True, force=False, timeout=_PROBE_TIMEOUT_S):
    """Load all models from `agy models` (cached by CLI signature + TTL), falling back
    to the stale cache and finally to AGY_FALLBACK_MODELS. Returns (models, source)."""
    argv = argv or agy_command()
    if not argv:
        return fallback_models(), "fallback"
    sig = _cli_signature(argv)
    cached = _load_models_cache() if use_cache else {}
    cached_models = cached.get("models") if isinstance(cached.get("models"), list) else None
    if (use_cache and not force and cached_models and sig is not None
            and cached.get("signature") == sig
            and isinstance(cached.get("fetched_at"), (int, float))
            and (time.time() - cached["fetched_at"]) <= _MODELS_CACHE_TTL_S):
        return [m for m in cached_models if isinstance(m, dict) and m.get("id")], "cache"
    try:
        r = subprocess.run(
            argv + ["models"],
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        out = (r.stdout or b"").decode("utf-8", "replace")
        if r.returncode == 0:
            parsed = parse_agy_models(out)
            if parsed:
                if use_cache and sig is not None:
                    _save_models_cache(sig, parsed)
                return parsed, "live"
    except Exception as e:
        dbg("agy_models_err", f"{type(e).__name__}: {e}")
    if cached_models:
        valid = [m for m in cached_models if isinstance(m, dict) and m.get("id")]
        if valid:
            return valid, "stale_cache"
    return fallback_models(), "fallback"


# ── Usage & auth parsing ─────────────────────────────────────────────────────

def _parse_iso_epoch(ts):
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts) if math.isfinite(ts) else None
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = ts.strip()
        if s[-1] in ("Z", "z"):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def _pool_key_for_group(name):
    low = str(name or "").lower()
    if "claude" in low or "gpt" in low or "3p" in low or "third" in low:
        return "claude_gpt"
    return "gemini"


def _pool_key_for_model(model_id):
    low = str(model_id or "").lower()
    if low.startswith("claude-") or low.startswith("gpt-"):
        return "claude_gpt"
    return "gemini"


def _window_key(name):
    low = str(name or "").lower()
    if "5h" in low or "5-hour" in low or "five hour" in low or "five_hour" in low:
        return "five_hour"
    if "week" in low:
        return "seven_day"
    return None


def _util_from_remaining_fraction(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    frac = max(0.0, min(1.0, float(val)))
    return round(1.0 - frac, 4)


def parse_usage_output(output, active_model=None):
    """Parse `agy usage --json` (or fallback text/TSV `agy usage`) into overlay quota shape.

    Returns {"pools": {key: {"label": ..., "windows": {...}}},
             "pool": active_key, "windows": {...}, "status": ...} or None."""
    if not output:
        return None
    text = _strip_ansi(output).strip()
    if not text:
        return None
    pools = {}
    # 1. Structured JSON (agy 1.5.22+: `agy usage --json`).
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except Exception:
            data = None
        groups = (((data or {}).get("command") or {}).get("data") or {}).get("groups")
        if isinstance(groups, list):
            for g in groups:
                if not isinstance(g, dict):
                    continue
                gname = str(g.get("name") or "").strip() or "Gemini Models"
                pkey = _pool_key_for_group(gname)
                wins = {}
                for b in (g.get("buckets") or []):
                    if not isinstance(b, dict):
                        continue
                    wk = _window_key(b.get("window") or b.get("name") or b.get("id"))
                    if not wk:
                        continue
                    util = _util_from_remaining_fraction(b.get("remaining_fraction"))
                    if util is None:
                        continue
                    wins[wk] = {
                        "utilization": util,
                        "resets_at": _parse_iso_epoch(b.get("reset_time")),
                    }
                if wins:
                    pools[pkey] = {"label": gname, "windows": wins}
    # 2. Fallback: TSV or space-aligned text output.
    if not pools:
        for raw in text.replace("\r", "\n").splitlines():
            line = raw.strip()
            if not line or line.lower().startswith("quota") or line.lower().startswith("fetching"):
                continue
            parts = line.split("\t") if "\t" in line else re.split(r"\s{2,}", line)
            if len(parts) < 3:
                continue
            gname, bname, pct_str = parts[0].strip(), parts[1].strip(), parts[2].strip()
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_str)
            if not m:
                continue
            wk = _window_key(bname)
            if not wk:
                continue
            rem = max(0.0, min(100.0, float(m.group(1))))
            util = round(1.0 - rem / 100.0, 4)
            ts = _parse_iso_epoch(parts[3].strip()) if len(parts) >= 4 else None
            pkey = _pool_key_for_group(gname)
            pools.setdefault(pkey, {"label": gname, "windows": {}})
            pools[pkey]["windows"][wk] = {"utilization": util, "resets_at": ts}
    if not pools:
        return None
    return select_usage_pool(pools, active_model)


def select_usage_pool(pools, active_model=None):
    """Build the overlay quota payload selecting the pool matching `active_model`."""
    if not isinstance(pools, dict) or not pools:
        return None
    want = _pool_key_for_model(active_model)
    pkey = want if want in pools else next(iter(pools))
    wins = dict((pools.get(pkey) or {}).get("windows") or {})
    if not wins:
        return None
    max_u = max((w.get("utilization", 0.0) for w in wins.values()), default=0.0)
    status = "rejected" if max_u >= 1.0 else None
    return {"pools": pools, "pool": pkey, "windows": wins, "status": status}


def fetch_usage(argv=None, active_model=None, timeout=_PROBE_TIMEOUT_S):
    """Run `agy usage --json` (falling back to plain `agy usage` if unsupported)."""
    argv = argv or agy_command()
    if not argv:
        return None
    for args in (["usage", "--json"], ["usage"]):
        try:
            r = subprocess.run(
                argv + args,
                capture_output=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
            out = (r.stdout or b"").decode("utf-8", "replace")
            if r.returncode == 0 and out.strip():
                parsed = parse_usage_output(out, active_model=active_model)
                if parsed is not None:
                    return parsed
        except Exception as e:
            dbg("agy_usage_err", f"{type(e).__name__}: {e}")
            break
    return None


def check_auth(argv=None, timeout=10):
    """Check `agy login --status`. Returns (True|False|None, detail).
    None means unknown (binary missing or probe failed) — never treat as signed out."""
    argv = argv or agy_command()
    if not argv:
        return None, "agy CLI not found"
    try:
        r = subprocess.run(
            argv + ["login", "--status"],
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        if r.returncode == 0:
            return True, out
        if r.returncode == 1:
            return False, err or out or "not signed in"
        return None, err or out or f"exit {r.returncode}"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


# ── Command & payload helpers ────────────────────────────────────────────────

_CLAUDE_MODE_MAP = {
    "bypasspermissions": lambda: AGY_PERMISSION_MODE or "dangerously-skip-permissions",
    "acceptedits": lambda: "accept-edits",
    "default": lambda: AGY_PERMISSION_MODE or "dangerously-skip-permissions",
    "plan": lambda: "plan",
}


def normalize_permission_mode(mode=None, read_only=False):
    """Map Claude or AntiGravity permission mode names to an `agy` mode string.

    Guarantees `build_turn_cmd()` never silently drops permission flags when the overlay
    passes Claude's full-access mode (`"bypassPermissions"`, `"acceptEdits"`, `"default"`)."""
    if read_only:
        return "plan"
    raw = str(mode or "").strip()
    low = raw.lower()
    if not raw:
        return AGY_PERMISSION_MODE or "dangerously-skip-permissions"
    if raw in ("dangerously-skip-permissions", "plan", "auto", "accept-edits"):
        return raw
    if low in _CLAUDE_MODE_MAP:
        return _CLAUDE_MODE_MAP[low]()
    return AGY_PERMISSION_MODE or "dangerously-skip-permissions"


def build_turn_cmd(argv, model=None, effort=None, conversation_id=None,
                   read_only=False, permission_mode=None, add_dirs=None,
                   no_server=True):
    """Build the argv for an `agy` persistent stream-json session.

    NOTE: Never pair `--mode plan` with `--disable-slash-commands` (verified on agy 1.6.4:
    `warning: --mode plan has no effect while slash command expansion is disabled`).
    Never pass `--effort` when `model` already carries an effort suffix."""
    cmd = list(argv) + [
        "--input-format", "stream-json",
        "--output-format", "stream-json",
    ]
    if no_server:
        cmd.append("--no-server")
    if model:
        cmd.extend(["--model", str(model)])
    if effort and not (model and _EFFORT_SUFFIX_RE.match(str(model))):
        cmd.extend(["--effort", str(effort)])
    if conversation_id:
        cmd.extend(["--conversation", str(conversation_id)])
    mode = normalize_permission_mode(permission_mode, read_only=read_only)
    if mode == "dangerously-skip-permissions":
        cmd.append("--dangerously-skip-permissions")
    elif mode in ("plan", "auto", "accept-edits"):
        cmd.extend(["--mode", mode])
    seen_dirs = set()
    for d in (add_dirs or []):
        ds = str(d)
        if ds and ds not in seen_dirs:
            seen_dirs.add(ds)
            cmd.extend(["--add-dir", ds])
    return cmd


def format_stream_input(text):
    """Format one NDJSON line for `agy --input-format stream-json`."""
    return json.dumps({
        "event": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": str(text or "")}],
        },
    }, ensure_ascii=False) + "\n"


def _agy_tool_event(tool_name, tool_info):
    """Normalize an agy tool step_update into the overlay's (name, input_dict) tuple."""
    raw = str(tool_name or (tool_info or {}).get("name") or "tool")
    mapped = _TOOL_NAME_MAP.get(raw, raw)
    params = (tool_info or {}).get("parameters")
    if not isinstance(params, dict):
        return mapped, {}
    out = {}
    for k, v in params.items():
        if k in ("Path", "AbsolutePath", "TargetFile", "FilePath"):
            out["file_path"] = v
        elif k in ("CommandLine", "command"):
            out["command"] = v
        elif k in ("Query", "query"):
            out["query"] = v
        elif k in ("Pattern", "SearchQuery", "pattern"):
            out["pattern"] = v
        elif k in ("Url", "url"):
            out["url"] = v
        elif k in ("Prompt", "prompt"):
            out["prompt"] = v
        else:
            out[k] = v
    return mapped, out


def _agy_subtype(err_text):
    low = str(err_text or "").lower()
    if any(k in low for k in ("rate limit", "quota", "usage limit", "limit reached", "429")):
        return "rate_limit_error"
    if any(k in low for k in ("not signed in", "login", "unauthenticated", "auth", "oauth", "401")):
        return "authentication_error"
    if "not found" in low and "conversation" in low:
        return "conversation_not_found"
    if "interrupt" in low:
        return "interrupted"
    return "error"


def _is_interrupted_error(err_text):
    low = str(err_text or "").lower()
    return low == "interrupted" or "cancelled" in low or "canceled" in low or "interrupted" in low


def _is_conversation_missing(err_text):
    low = str(err_text or "").lower()
    return "conversation" in low and "not found" in low


def _doc_text(p, ext, already):
    """Reuse worker's .docx/.pptx extractor lazily so agy matches Claude & Codex."""
    try:
        from worker import ClaudeWorker
        block, chars, reason = ClaudeWorker._doc_text_block(ClaudeWorker, p, ext, already)
        if block is None:
            return None, 0, reason
        return block.get("text") or "", chars, None
    except Exception as e:
        return None, 0, f"couldn't be parsed ({e.__class__.__name__})"


def _pdf_text(p, already):
    try:
        if Path(p).stat().st_size > MAX_INLINE_DOC_BYTES:
            return "", 0
    except Exception:
        return "", 0
    room = min(MAX_INLINE_DOC_CHARS, max(0, MAX_INLINE_DOC_TOTAL_CHARS - already))
    if room <= 0:
        return "", 0
    try:
        from pypdf import PdfReader
        pages, total = [], 0
        for i, page in enumerate(PdfReader(p).pages, 1):
            t = (page.extract_text() or "").strip()
            if t:
                pages.append(f"--- Page {i} ---\n{t}")
                total += len(t)
            if total > room:
                break
        text = "\n\n".join(pages)
    except Exception:
        return "", 0
    if not text.strip():
        return "", 0
    if len(text) > room:
        text = text[:room] + f"\n[... truncated at {room} characters — this file is longer]"
    return text, min(len(text), room)


def _stat_reason(exc):
    if isinstance(exc, FileNotFoundError):
        return "is no longer there (moved or deleted since you picked it)"
    if isinstance(exc, PermissionError):
        return "couldn't be opened (permission denied, or another program has it locked)"
    return f"couldn't be read ({exc.__class__.__name__})"


# ── Process management (Windows + POSIX) ─────────────────────────────────────

def _terminate_tree(proc, force=False):
    """Terminate a child process and its descendants cleanly on Windows and POSIX."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        if not force:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
                return
            except Exception:
                pass
        if pid:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=5,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
    else:
        sig = signal.SIGKILL if force else signal.SIGINT
        try:
            os.killpg(os.getpgid(pid), sig)
            return
        except Exception:
            pass
        try:
            proc.kill() if force else proc.send_signal(signal.SIGINT)
        except Exception:
            pass


def _close_process(proc, timeout=None):
    """Close stdin, wait briefly, escalate TERM -> KILL on POSIX or taskkill on Windows."""
    if proc is None:
        return
    wait_s = DISCONNECT_TIMEOUT if timeout is None else timeout
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.wait(timeout=min(2.0, wait_s))
        return
    except Exception:
        pass
    if sys.platform != "win32":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=min(1.5, wait_s))
            return
        except Exception:
            pass
    _terminate_tree(proc, force=True)
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


# ── Worker thread ────────────────────────────────────────────────────────────

class AgyWorker(threading.Thread):
    def __init__(self, ui_queue: "queue.Queue", permission_mode=None, effort=None):
        super().__init__(daemon=True)
        self.ui = _UIQueueTap(ui_queue) if DEBUG_LOG else ui_queue
        self.req = self._inbox = queue.Queue()
        self._running = True
        self._proc = None
        self._proc_lock = threading.Lock()
        self._gen = 0
        self._launch_sig = None
        self._conversation_id = None
        self._resume_id = None
        self._resume_pending = False
        self._turn = None
        self._turn_lock = threading.Lock()
        self._asking = False
        self._cancel = False
        self._read_only = (permission_mode == "plan")
        self._permission_mode = normalize_permission_mode(permission_mode, read_only=self._read_only)
        self._effort = AGY_EFFORT if effort is None else (effort or "")
        self._model = AGY_MODEL or None
        self._resolved_model = None
        self._cli_effort = None
        self._system_sent = False
        self._extra_add_dirs = []
        self.models = []
        self._pools = {}
        self._last_quota_status = None
        self._signed_in = None
        self._next_rate_poll = 0.0
        self._next_auth_poll = 0.0
        self._bg_busy = set()
        self._stderr_tail = collections.deque(maxlen=20)
        self._ctx_tokens = None

    # ── UI-facing API (safe from any thread) ──
    def ask(self, text: str, image_paths=None):
        self._inbox.put(("ask", (text, list(image_paths or []))))

    def reset(self):
        self._inbox.put(("reset", None))

    def compact(self):
        self._inbox.put(("compact", None))

    def resume(self, session_id):
        self._inbox.put(("resume", str(session_id)))

    def set_model(self, model):
        self._inbox.put(("set_model", model))

    def set_permission_mode(self, mode):
        self._inbox.put(("set_permission_mode", mode))

    def set_effort(self, level):
        self._inbox.put(("set_effort", level))

    def recheck_auth(self):
        self._next_auth_poll = 0.0

    def shutdown(self):
        self._running = False
        self.interrupt()
        self._inbox.put(("stop", None))

    def interrupt(self):
        """Stop the active turn immediately without blocking the UI thread."""
        with self._turn_lock:
            turn_obj = self._turn
            active = turn_obj is not None
            if self._asking and not active:
                self._cancel = True
            elif active:
                self._cancel = True
            gen = self._gen
        with self._proc_lock:
            proc = self._proc
        if proc is not None and (active or self._asking):
            threading.Thread(
                target=self._interrupt_proc,
                args=(proc, gen, turn_obj),
                name="agy-interrupt",
                daemon=True,
            ).start()

    def _interrupt_proc(self, proc, gen=None, turn_obj=None):
        if gen is not None:
            with self._turn_lock:
                if self._gen != gen:
                    return
                if turn_obj is not None and self._turn is not turn_obj:
                    return
        _terminate_tree(proc, force=False)

    # ── Main loop ──
    def run(self):
        dbg("agy_worker_start")
        self._start_bg_models()
        self._start_bg_usage()
        self._start_bg_auth()
        self._next_rate_poll = time.monotonic() + _RATE_POLL_S
        self._next_auth_poll = time.monotonic() + AUTH_CHECK_INTERVAL
        if agy_command():
            self.ui.put(("ready", None))
            self._emit_selected_model()
        else:
            self.ui.put(("error",
                         "The AntiGravity CLI (`agy`) isn't installed. Install it via WinGet "
                         "or the AntiGravity installer, then run `agy login` in a terminal."))
        while self._running:
            try:
                item = self._inbox.get(timeout=1.0)
            except queue.Empty:
                self._periodic()
                continue
            try:
                if not self._step(item):
                    break
            except Exception as e:
                dbg("agy_step_err", f"{type(e).__name__}: {e}")
                self.ui.put(("error", f"AntiGravity: {type(e).__name__}: {e}"))
                if self._turn is not None:
                    self._finish_turn({"status": "ERROR", "error": str(e)}, quiet=True)
        self._teardown()

    def _periodic(self):
        now = time.monotonic()
        if now >= self._next_rate_poll:
            self._next_rate_poll = now + _RATE_POLL_S
            self._start_bg_usage()
        if now >= self._next_auth_poll:
            self._next_auth_poll = now + AUTH_CHECK_INTERVAL
            self._start_bg_auth()

    def _start_bg_models(self):
        if "models" in self._bg_busy:
            return
        self._bg_busy.add("models")

        def work():
            try:
                models, src = load_models()
            except Exception:
                models, src = fallback_models(), "fallback"
            self._inbox.put(("bg", ("models", (models, src))))

        threading.Thread(target=work, name="agy-models", daemon=True).start()

    def _start_bg_usage(self):
        if "usage" in self._bg_busy:
            return
        self._bg_busy.add("usage")
        model = self._resolved_model or self._model

        def work():
            try:
                data = fetch_usage(active_model=model)
            except Exception:
                data = None
            self._inbox.put(("bg", ("usage", data)))

        threading.Thread(target=work, name="agy-usage", daemon=True).start()

    def _start_bg_auth(self):
        if "auth" in self._bg_busy:
            return
        self._bg_busy.add("auth")

        def work():
            try:
                ok, detail = check_auth()
            except Exception as e:
                ok, detail = None, str(e)
            self._inbox.put(("bg", ("auth", (ok, detail))))

        threading.Thread(target=work, name="agy-auth", daemon=True).start()

    def _step(self, item):
        kind, payload = item
        if kind == "stop":
            return False
        if kind == "bg":
            self._bg_done(*payload)
        elif kind == "evt":
            gen, msg = payload
            if gen == self._gen:
                self._on_event(msg)
        elif kind == "exit":
            gen, rc = payload
            if gen == self._gen:
                self._on_exit(rc)
        elif kind == "ask":
            text, imgs = payload if isinstance(payload, tuple) else (payload, [])
            self._run_turn(text, imgs)
        elif kind == "reset":
            self._do_reset()
        elif kind == "compact":
            self._do_compact()
        elif kind == "resume":
            self._do_resume(payload)
        elif kind == "set_model":
            self._do_set_model(payload)
        elif kind == "set_effort":
            self._do_set_effort(payload)
        elif kind == "set_permission_mode":
            self._do_set_permission_mode(payload)
        return True

    def _bg_done(self, tag, res):
        self._bg_busy.discard(tag)
        if tag == "models":
            models, _src = res
            self.models = list(models or []) or fallback_models()
            self._sync_resolution()
            self.ui.put(("agy_models", list(self.models)))
            self._emit_selected_model()
        elif tag == "usage":
            if isinstance(res, dict) and res.get("pools"):
                self._pools = res["pools"]
                self._emit_quota()
        elif tag == "auth":
            ok, detail = res
            if ok is not None and ok != self._signed_in:
                self._signed_in = ok
                self.ui.put(("agy_auth", {"ok": ok, "detail": detail}))

    def _sync_resolution(self):
        mid, cli_eff, disp_eff, _fam = resolve_model_and_effort(
            self.models, self._model, self._effort
        )
        self._resolved_model = mid
        self._cli_effort = cli_eff
        return mid, cli_eff, disp_eff

    def _emit_selected_model(self):
        if not self._resolved_model:
            self._sync_resolution()
        if self._resolved_model:
            self.ui.put(("model", self._resolved_model))

    def _emit_quota(self):
        if not self._pools:
            return
        payload = select_usage_pool(self._pools, self._resolved_model or self._model)
        if not payload:
            return
        self.ui.put(("agy_quota", payload))
        wins = payload.get("windows") or {}
        name, w = max(wins.items(), key=lambda kv: kv[1].get("utilization", 0.0),
                      default=(None, None))
        if w is None:
            return
        u = w.get("utilization", 0.0)
        st = ("rejected" if payload.get("status") == "rejected" or u >= 1.0
              else "allowed_warning" if u >= _QUOTA_WARN_AT else "allowed")
        key = (st, name, round(u, 2), payload.get("pool"))
        if key != self._last_quota_status:
            self._last_quota_status = key
            self.ui.put(("quota", {
                "status": st, "utilization": u,
                "resets_at": w.get("resets_at"), "window": name,
            }))

    # ── Settings updates ──
    def _do_set_model(self, val):
        self._model = str(val).strip() if val else None
        mid, _cli_eff, disp_eff = self._sync_resolution()
        if disp_eff and disp_eff != "auto" and disp_eff != self._effort and self._effort != "auto":
            self._effort = disp_eff
            self.ui.put(("effort", self._effort))
        if mid:
            self.ui.put(("model", mid))
        if self._pools:
            self._emit_quota()
        self.ui.put(("status", ""))

    def _do_set_effort(self, val):
        self._effort = str(val or "").strip().lower()
        mid, _cli_eff, disp_eff = self._sync_resolution()
        if disp_eff != self._effort:
            self._effort = disp_eff
        self.ui.put(("effort", self._effort))
        if mid:
            self.ui.put(("model", mid))
        self.ui.put(("status", ""))

    def _do_set_permission_mode(self, mode):
        self._read_only = (mode == "plan")
        self._permission_mode = normalize_permission_mode(mode, read_only=self._read_only)
        self.ui.put(("permission_mode", self._permission_mode))
        self.ui.put(("status", ""))

    def _do_reset(self):
        self._teardown()
        self._conversation_id = None
        self._resume_id = None
        self._resume_pending = False
        self._system_sent = False
        self._ctx_tokens = None
        self.ui.put(("reset_done", None))
        self.ui.put(("status", ""))

    def _do_resume(self, sid):
        self._teardown()
        self._conversation_id = str(sid)
        self._resume_id = str(sid)
        self._resume_pending = True
        self._system_sent = True   # resumed session already has instructions
        if self._ensure_process(for_resume=True):
            self.ui.put(("session", self._conversation_id))
            self.ui.put(("resumed", None))
        else:
            self._conversation_id = None
            self._resume_id = None
            self._resume_pending = False
            self.ui.put(("resume_failed", None))
        self.ui.put(("status", ""))

    def _do_compact(self):
        if not self._conversation_id:
            self.ui.put(("compact_done", {
                "status": "error", "meta": None,
                "detail": "start a conversation first before compacting"}))
            return
        self.ui.put(("compacting", {"pre_tokens": self._ctx_tokens}))
        t0 = time.monotonic()
        argv = agy_command()
        if not argv:
            self.ui.put(("compact_done", {
                "status": "error", "meta": None, "detail": "agy CLI not found"}))
            return
        try:
            self._teardown()
            self._resume_id = self._conversation_id
            r = subprocess.run(
                argv + ["conversations", "compact", self._conversation_id],
                capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
            dur = int((time.monotonic() - t0) * 1000)
            if r.returncode == 0:
                self.ui.put(("compact_done", {
                    "status": "ok",
                    "meta": {"pre_tokens": self._ctx_tokens, "post_tokens": None,
                             "duration_ms": dur, "trigger": "manual"},
                    "detail": None}))
            else:
                err = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()
                self.ui.put(("compact_done", {
                    "status": "error", "meta": None,
                    "detail": err[:200] or f"exit {r.returncode}"}))
        except Exception as e:
            self.ui.put(("compact_done", {
                "status": "error", "meta": None, "detail": f"{type(e).__name__}: {e}"}))

    # ── Process lifecycle ──
    def _current_launch_sig(self):
        mid, cli_eff, _ = self._sync_resolution()
        mode = normalize_permission_mode(self._permission_mode, read_only=self._read_only)
        dirs = tuple(sorted(set(getattr(self, "_extra_add_dirs", []) or [])))
        return (mid, cli_eff, mode, dirs)

    def _ensure_process(self, for_resume=False):
        want_sig = self._current_launch_sig()
        if self._proc is not None and self._proc.poll() is None and self._launch_sig == want_sig:
            return True
        if self._proc is not None:
            # Relaunch with updated model/effort/mode while keeping the conversation.
            if self._conversation_id and not self._resume_id:
                self._resume_id = self._conversation_id
            self._teardown()
        argv = agy_command()
        if not argv:
            self.ui.put(("error",
                         "The AntiGravity CLI (`agy`) isn't installed. Install it and run "
                         "`agy login` in a terminal, then send your message again."))
            return False
        mid, cli_eff, mode, extra_dirs = want_sig
        add_dirs = []
        try:
            if SHOT_DIR and Path(SHOT_DIR).is_dir():
                add_dirs.append(str(SHOT_DIR))
        except Exception:
            pass
        for d in extra_dirs:
            if d and d not in add_dirs:
                add_dirs.append(d)
        cmd = build_turn_cmd(
            argv,
            model=mid,
            effort=cli_eff,
            conversation_id=self._resume_id,
            read_only=self._read_only,
            permission_mode=mode,
            add_dirs=add_dirs,
            no_server=True,
        )
        self._gen += 1
        gen = self._gen
        self._stderr_tail.clear()
        popen_kw = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": WORKING_DIR if os.path.isdir(WORKING_DIR) else None,
        }
        if sys.platform == "win32":
            popen_kw["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kw)
        except Exception as e:
            self.ui.put(("error", f"Couldn't start AntiGravity ({' '.join(argv)}): "
                                  f"{type(e).__name__}: {e}"))
            return False
        with self._proc_lock:
            self._proc = proc
        self._launch_sig = want_sig
        threading.Thread(target=self._read_stdout, args=(proc, gen),
                         name="agy-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(proc, gen),
                         name="agy-err", daemon=True).start()
        dbg("agy_spawn", f"gen={gen} resume={bool(self._resume_id)} model={mid} mode={mode}")
        if for_resume and proc.poll() is not None:
            return False
        return True

    def _read_stdout(self, proc, gen):
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line or not line.startswith("{"):
                    if line:
                        dbg("agy_stdout_noise", line[:200])
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    dbg("agy_bad_json", line[:200])
                    continue
                if isinstance(msg, dict):
                    self._inbox.put(("evt", (gen, msg)))
        except Exception:
            pass
        finally:
            try:
                rc = proc.poll()
            except Exception:
                rc = None
            self._inbox.put(("exit", (gen, rc)))

    def _read_stderr(self, proc, gen):
        try:
            for raw in proc.stderr:
                s = raw.decode("utf-8", "replace").rstrip()
                if s:
                    if gen == self._gen:
                        self._stderr_tail.append(s)
                    dbg("agy_stderr", s[:300])
        except Exception:
            pass

    def _teardown(self):
        with self._proc_lock:
            proc, self._proc = self._proc, None
        self._gen += 1
        self._launch_sig = None
        if proc is not None:
            _close_process(proc)

    # ── Turns ──
    def _build_turn_text(self, text, image_paths):
        """Format prompt + attachments for agy stream-json (text-only content blocks)."""
        parts = []
        if not self._system_sent and not self._resume_id and AGY_SYSTEM_APPEND:
            parts.append(f"[Overlay instructions]\n{AGY_SYSTEM_APPEND}")
        attach_lines, doc_chars, seen, n, total = [], 0, set(), 0, 0
        why = []
        for p in (image_paths or []):
            if p in seen:
                continue
            seen.add(p)
            name = Path(p).name
            if n >= MAX_INLINE_IMAGES:
                why.append(f"{name} — over the {MAX_INLINE_IMAGES}-attachment limit")
                continue
            try:
                size = Path(p).stat().st_size
            except Exception as e:
                why.append(f"{name} — {_stat_reason(e)}")
                continue
            ext = Path(p).suffix.lower()
            if ext in IMAGE_EXTS:
                if size > MAX_INLINE_IMAGE_BYTES:
                    why.append(f"{name} — over the {MAX_INLINE_IMAGE_BYTES // 1048576}MB limit")
                    continue
                if total + size > MAX_INLINE_TOTAL_BYTES:
                    why.append(f"{name} — no room left in this message")
                    continue
                total += size
                attach_lines.append(f"- Image: {p} (open with read_file/view_file to inspect it)")
            elif ext == ".pdf":
                pdf_t, chars = _pdf_text(p, doc_chars)
                doc_chars += chars
                line = f"- PDF: {p}"
                if pdf_t:
                    line += f"\n{pdf_t}"
                attach_lines.append(line)
            elif ext in (".docx", ".pptx"):
                blk, chars, reason = _doc_text(p, ext, doc_chars)
                if blk is None:
                    why.append(f"{name} — {reason}")
                    continue
                doc_chars += chars
                attach_lines.append(blk)
            else:
                why.append(f"{name} — {ext or 'no extension'} isn't supported")
                continue
            n += 1
        if why:
            self.ui.put(("error", "Not sent:\n  " + "\n  ".join(why[:6])))
        if attach_lines:
            parts.append("[ATTACHMENTS]\n" + "\n".join(attach_lines))
        if text:
            parts.append(str(text))
        return "\n\n".join(parts) if parts else ""

    def _remember_attach_dirs(self, image_paths):
        """Track parent dirs of attached images/PDFs outside SHOT_DIR/WORKING_DIR."""
        cur = set(getattr(self, "_extra_add_dirs", []) or [])
        base_shot = os.path.normcase(os.path.abspath(SHOT_DIR)) if SHOT_DIR else ""
        base_work = os.path.normcase(os.path.abspath(WORKING_DIR)) if WORKING_DIR else ""
        for p in (image_paths or []):
            try:
                ext = Path(p).suffix.lower()
                if ext not in IMAGE_EXTS and ext != ".pdf":
                    continue
                parent = str(Path(p).resolve().parent)
                if not parent or not os.path.isdir(parent):
                    continue
                norm = os.path.normcase(os.path.abspath(parent))
                if norm in (base_shot, base_work):
                    continue
                cur.add(parent)
            except Exception:
                continue
        if len(cur) != len(getattr(self, "_extra_add_dirs", []) or []):
            self._extra_add_dirs = sorted(cur)

    def _run_turn(self, text, image_paths):
        with self._turn_lock:
            self._asking, self._cancel = True, False
        try:
            self._remember_attach_dirs(image_paths)
            if not self._ensure_process():
                self.ui.put(("turn_done", None))
                return
            with self._turn_lock:
                if self._cancel:
                    self._cancel = False
                    self.ui.put(("system", "⏹ stopped."))
                    self.ui.put(("turn_done", None))
                    return
                self._turn = {
                    "started": time.monotonic(),
                    "last": time.monotonic(),
                    "texted": False,
                    "tools": 0,
                    "tool_steps": set(),
                }
            prompt = self._build_turn_text(text, image_paths)
            payload = format_stream_input(prompt).encode("utf-8")
            proc = self._proc
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except Exception as e:
                self.ui.put(("error", f"Couldn't send to AntiGravity: {type(e).__name__}: {e}"))
                self._finish_turn({"status": "ERROR", "error": str(e)}, quiet=True)
                self._teardown()
                return
            self._system_sent = True
            self._resume_id = None
            self._wait_turn_done()
        finally:
            with self._turn_lock:
                self._asking = False

    def _wait_turn_done(self):
        """Drain stdout events while this turn is running; defer unrelated UI requests."""
        deferred = []
        while self._running and self._turn is not None:
            t = self._turn
            budget = TOOL_IDLE_TIMEOUT if (t and t.get("tools")) else RECV_IDLE_TIMEOUT
            if t and (time.monotonic() - t["last"]) > budget:
                self.ui.put(("error", "AntiGravity stopped responding — restarting session."))
                if self._conversation_id:
                    self._resume_id = self._conversation_id
                self._teardown()
                self._finish_turn({"status": "ERROR", "error": "timeout"}, quiet=True)
                break
            try:
                item = self._inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            kind = item[0]
            if kind in ("evt", "exit", "bg"):
                self._step(item)
            elif kind == "stop":
                self._running = False
                self._teardown()
                self._finish_turn({"status": "ERROR", "error": "interrupted"}, quiet=False)
                break
            else:
                deferred.append(item)
        for item in deferred:
            self._inbox.put(item)

    def _on_event(self, msg):
        ev = msg.get("event")
        if ev == "init":
            sid = msg.get("conversation_id")
            if self._resume_pending:
                self._resume_pending = False
                if sid and self._conversation_id and str(sid) != self._conversation_id:
                    self._conversation_id = str(sid)
                    self._resume_id = None
                    self._system_sent = False
                    self.ui.put(("resume_lost", None))
                    self.ui.put(("session", self._conversation_id))
            elif sid:
                self._conversation_id = str(sid)
                self.ui.put(("session", self._conversation_id))
            init = msg.get("init") if isinstance(msg.get("init"), dict) else {}
            if init.get("model"):
                self._resolved_model = str(init["model"])
                self.ui.put(("model", self._resolved_model))
            self.ui.put(("ready", None))
        elif ev == "step_update":
            self._on_step_update(msg.get("step_update") or {})
        elif ev == "result":
            self._on_result(msg.get("result") or {})

    def _on_step_update(self, su):
        if not isinstance(su, dict):
            return
        t = self._turn
        if t is not None:
            t["last"] = time.monotonic()
        sid = su.get("conversation_id")
        if sid and not self._conversation_id:
            self._conversation_id = str(sid)
            self.ui.put(("session", self._conversation_id))
        stype = su.get("step_type")
        state = su.get("state")
        if stype == "agent_response":
            think = su.get("thinking_delta")
            if think:
                self.ui.put(("think", str(think)))
            delta = su.get("text_delta")
            if delta:
                if t is not None:
                    t["texted"] = True
                self.ui.put(("delta", str(delta)))
            usage = su.get("usage")
            if isinstance(usage, dict):
                self._record_usage(usage)
        elif stype in ("thought", "thinking"):
            delta = su.get("thinking_delta") or su.get("text_delta")
            if delta:
                self.ui.put(("think", str(delta)))
        elif stype == "tool":
            idx = su.get("step_index")
            if state == "ACTIVE":
                if t is not None:
                    if idx is not None and idx in t["tool_steps"]:
                        return
                    if idx is not None:
                        t["tool_steps"].add(idx)
                    t["tools"] += 1
                name, args = _agy_tool_event(su.get("tool_name"), su.get("tool_info"))
                self.ui.put(("tool", (name, args)))
            elif state == "DONE" and t is not None:
                t["tools"] = max(0, t["tools"] - 1)

    def _on_result(self, res):
        if not isinstance(res, dict):
            self._finish_turn({"status": "ERROR", "error": "malformed result"})
            return
        sid = res.get("conversation_id")
        if sid and not self._conversation_id:
            self._conversation_id = str(sid)
            self.ui.put(("session", self._conversation_id))
        usage = res.get("usage")
        if isinstance(usage, dict):
            self._record_usage(usage)
        t = self._turn
        status = str(res.get("status") or "").upper()
        if status == "SUCCESS":
            if t is not None and not t["texted"] and res.get("response"):
                self.ui.put(("delta", str(res["response"])))
        self._finish_turn(res)
        self._next_rate_poll = min(self._next_rate_poll, time.monotonic() + 5.0)

    def _record_usage(self, usage):
        tot = usage.get("total_tokens")
        if not isinstance(tot, (int, float)) or tot <= 0:
            inp = usage.get("input_tokens") or 0
            out = usage.get("output_tokens") or 0
            cache = usage.get("cache_read_tokens") or 0
            if all(isinstance(v, (int, float)) for v in (inp, out, cache)):
                tot = inp + out + cache
        if isinstance(tot, (int, float)) and tot > 0:
            self._ctx_tokens = int(tot)
            self.ui.put(("ctx_tokens", self._ctx_tokens))
            win = context_window_for(self._resolved_model or self._model)
            if win:
                self.ui.put(("ctx", min(100.0, 100.0 * self._ctx_tokens / win)))

    def _on_exit(self, rc):
        with self._proc_lock:
            self._proc = None
        self._launch_sig = None
        if not self._running:
            return
        tail = "\n".join(list(self._stderr_tail)[-10:])
        missing = _is_conversation_missing(tail)
        if missing:
            was_resume = self._resume_pending
            self._resume_pending = False
            self._conversation_id = None
            self._resume_id = None
            self._system_sent = False
            if self._turn is not None:
                self.ui.put(("session_replaced", None))
                self.ui.put(("system",
                             "⚠ Previous AntiGravity conversation wasn't found — starting fresh "
                             "on the next message."))
                self._finish_turn({"status": "ERROR", "error": tail}, quiet=True)
            elif was_resume:
                self.ui.put(("resume_failed", None))
                self.ui.put(("system",
                             "⚠ Previous AntiGravity conversation wasn't found — starting fresh "
                             "on the next message."))
            else:
                self.ui.put(("session_replaced", None))
                self.ui.put(("system",
                             "⚠ Previous AntiGravity conversation wasn't found — starting fresh "
                             "on the next message."))
            return
        if self._conversation_id:
            self._resume_id = self._conversation_id
        if self._turn is not None:
            with self._turn_lock:
                cancelled = self._cancel
            if cancelled:
                self._finish_turn({"status": "ERROR", "error": "interrupted"})
            else:
                short_tail = "\n".join(list(self._stderr_tail)[-4:])
                msg = f"AntiGravity exited unexpectedly (code {rc})."
                if short_tail:
                    msg += f"\n{short_tail}"
                self.ui.put(("error", msg))
                self._finish_turn({"status": "ERROR", "error": msg}, quiet=True)

    def _finish_turn(self, res, quiet=False):
        with self._turn_lock:
            t = self._turn
            self._turn = None
            cancelled = self._cancel
            self._cancel = False
        if t is None:
            return
        status = str((res or {}).get("status") or "").upper()
        err = (res or {}).get("error") or ""
        if not quiet:
            if status == "SUCCESS":
                self.ui.put(("result", {
                    "cost": None, "is_error": False, "subtype": "success",
                    "result": None, "stop_reason": None,
                }))
            elif cancelled or _is_interrupted_error(err):
                self.ui.put(("system", "⏹ stopped."))
            elif _is_conversation_missing(err):
                self._conversation_id = None
                self._resume_id = None
                self._system_sent = False
                self.ui.put(("session_replaced", None))
                self.ui.put(("system",
                             "⚠ Previous AntiGravity conversation wasn't found — starting fresh "
                             "on the next message."))
            else:
                sub = _agy_subtype(err)
                if sub == "authentication_error":
                    self._signed_in = False
                    self.ui.put(("agy_auth", {"ok": False, "detail": str(err)}))
                self.ui.put(("result", {
                    "cost": None, "is_error": True, "subtype": sub,
                    "result": str(err) or "AntiGravity turn failed",
                    "stop_reason": (res or {}).get("finished_reason"),
                }))
        self.ui.put(("turn_done", None))
