"""Unit and subprocess integration tests for agyworker.py."""
import json
import ntpath
import os
import queue
import sys
import textwrap
import time
from pathlib import Path

import pytest

import agyworker as aw


LIVE_MODELS_TSV = """\
gemini-4-neon-high\tGemini Neon (High)
gemini-4-neon-xhigh\tGemini Neon (XHigh)
gemini-4-neon-medium\tGemini Neon (Medium)
gemini-4-neon-low\tGemini Neon (Low)
gemini-4-carbon-medium\tGemini Carbon (Medium)
gemini-4-carbon-high\tGemini Carbon (High)
gemini-4-carbon-low\tGemini Carbon (Low)
gemini-helium-high\tGemini Helium (High)
gemini-helium-xhigh\tGemini Helium (XHigh)
gemini-helium-medium\tGemini Helium (Medium)
gemini-helium-low\tGemini Helium (Low)
gemini-4-hydrogen-high\tGemini Hydrogen (High)
gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)
gemini-4-hydrogen-medium\tGemini Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini Hydrogen (Low)
gemini-pro-orchestrator-neon\tOrchestrator (Neon)
gemini-pro-orchestrator\tOrchestrator (Carbon)
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)
"""

LIVE_USAGE_JSON = json.dumps({
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.80,
                            "reset_time": "2026-12-29T06:22:59Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.25,
                            "reset_time": "2026-12-25T17:00:13Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.60,
                        },
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 1.0,
                        },
                    ],
                },
            ]
        },
    },
})


# ── CLI discovery ────────────────────────────────────────────────────────────

def test_agy_command_env_override(monkeypatch):
    monkeypatch.setenv("CLAUDE_OVERLAY_AGY_CMD", json.dumps([sys.executable, "-u", "fake.py"]))
    assert aw.agy_command() == [sys.executable, "-u", "fake.py"]


def test_agy_command_invalid_env_override_falls_back(monkeypatch):
    monkeypatch.setenv("CLAUDE_OVERLAY_AGY_CMD", "not json")
    monkeypatch.setattr(aw.shutil, "which", lambda name: "/usr/local/bin/agy")
    assert aw.agy_command() == ["/usr/local/bin/agy"]


def test_candidate_paths_windows_include_winget_and_localappdata(monkeypatch):
    local = r"C:\Users\Tester\AppData\Local"
    user = r"C:\Users\Tester"
    roaming = r"C:\Users\Tester\AppData\Roaming"
    pkg_root = ntpath.join(local, "Microsoft", "WinGet", "Packages")
    winget_exe = ntpath.join(pkg_root, "Google.AntigravityCLI_123", "agy.exe")
    monkeypatch.setattr(aw.os.path, "isdir", lambda p: p == pkg_root)
    monkeypatch.setattr(
        aw.glob, "glob",
        lambda pat: [winget_exe] if "Google.AntigravityCLI*" in pat and pat.endswith(ntpath.join("Google.AntigravityCLI*", "agy.exe")) else [],
    )
    env = {
        "LOCALAPPDATA": local,
        "USERPROFILE": user,
        "APPDATA": roaming,
    }
    paths = aw._candidate_agy_paths(env=env, platform_name="win32", home=user)
    assert ntpath.join(local, "Microsoft", "WinGet", "Links", "agy.exe") in paths
    assert winget_exe in paths
    assert ntpath.join(user, ".local", "bin", "agy.exe") in paths
    assert ntpath.join(roaming, "npm", "agy.cmd") in paths


def test_candidate_paths_posix():
    paths = aw._candidate_agy_paths(env={}, platform_name="linux", home="/home/tester")
    assert "/home/tester/.local/bin/agy" in paths
    assert "/opt/homebrew/bin/agy" in paths
    assert "/usr/local/bin/agy" in paths


def test_agy_command_uses_fallback_candidate_when_not_on_path(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_OVERLAY_AGY_CMD", raising=False)
    monkeypatch.setattr(aw.shutil, "which", lambda name: None)
    fake = tmp_path / "agy"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(aw, "_candidate_agy_paths", lambda: [str(fake)])
    assert aw.agy_command() == [str(fake)]


# ── Models parsing, grouping & caching ───────────────────────────────────────

def test_parse_agy_models_all_live_entries():
    models = aw.parse_agy_models(LIVE_MODELS_TSV)
    assert len(models) == 23
    ids = {m["id"] for m in models}
    assert "gemini-4-neon-xhigh" in ids
    assert "gemini-helium-low" in ids
    assert "gemini-4-carbon-high" in ids
    assert "gemini-4-hydrogen-medium" in ids
    assert "gemini-pro-orchestrator-neon" in ids
    assert "gemini-pro-orchestrator" in ids
    assert "claude-opus-5-5-high" in ids
    assert "claude-sonnet-5-5-low" in ids


def test_parse_agy_models_strips_ansi_and_spinner_noise():
    noisy = (
        "\r\x1b[32m⠋ Fetching available models...\x1b[0m\r\n"
        "gemini-4-hydrogen-low  Gemini Hydrogen (Low)\n"
        "error: ignored\n"
        "gemini-4-hydrogen-low\tDuplicate\n"
        "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
    )
    models = aw.parse_agy_models(noisy)
    assert [m["id"] for m in models] == [
        "gemini-4-hydrogen-low",
        "gemini-pro-orchestrator-neon",
    ]


def test_group_model_families_orders_efforts_canonically():
    fams = aw.group_model_families(aw.parse_agy_models(LIVE_MODELS_TSV))
    by_id = {g["family_id"]: g for g in fams}
    assert by_id["gemini-4-neon"]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert by_id["gemini-helium"]["family_label"] == "Gemini Helium"
    assert by_id["gemini-pro-orchestrator-neon"]["efforts"] == []
    assert by_id["claude-opus-5-5"]["efforts"] == ["low", "medium", "high"]
    assert by_id["claude-sonnet-5-5"]["efforts"] == ["low", "medium", "high"]


def test_resolve_model_and_effort_never_emits_conflicting_flag():
    models = aw.parse_agy_models(LIVE_MODELS_TSV)
    mid, cli_eff, disp, _ = aw.resolve_model_and_effort(models, "gemini-4-hydrogen-low", "high")
    assert mid == "gemini-4-hydrogen-high"
    assert cli_eff is None
    assert disp == "high"

    mid2, cli_eff2, disp2, _ = aw.resolve_model_and_effort(models, "gemini-4-hydrogen", "xhigh")
    assert mid2 == "gemini-4-hydrogen-xhigh"
    assert cli_eff2 is None
    assert disp2 == "xhigh"

    mid3, cli_eff3, disp3, _ = aw.resolve_model_and_effort(models, "gemini-pro-orchestrator-neon", "low")
    assert mid3 == "gemini-pro-orchestrator-neon"
    assert cli_eff3 is None
    assert disp3 == "auto"

    mid4, cli_eff4, disp4, _ = aw.resolve_model_and_effort(models, "gemini-4-hydrogen", "auto")
    assert mid4 == "gemini-4-hydrogen-medium"
    assert cli_eff4 is None
    assert disp4 == "auto"


def test_load_models_caches_and_falls_back(monkeypatch, tmp_path):
    cache_file = tmp_path / "agy_models_cache.json"
    monkeypatch.setattr(aw, "_MODELS_CACHE_FILE", cache_file)
    bin_file = tmp_path / "agy"
    bin_file.write_text("v1", encoding="utf-8")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": LIVE_MODELS_TSV.encode("utf-8"), "stderr": b""})()

    monkeypatch.setattr(aw.subprocess, "run", fake_run)
    models1, src1 = aw.load_models(argv=[str(bin_file)], use_cache=True)
    assert src1 == "live" and len(models1) == 23
    assert len(calls) == 1

    models2, src2 = aw.load_models(argv=[str(bin_file)], use_cache=True)
    assert src2 == "cache" and len(models2) == 23
    assert len(calls) == 1

    # Simulate failure with stale cache absent -> fallback catalog
    monkeypatch.setattr(aw, "_MODELS_CACHE_FILE", tmp_path / "empty_cache.json")
    monkeypatch.setattr(aw.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    models3, src3 = aw.load_models(argv=[str(bin_file)], use_cache=True)
    assert src3 == "fallback" and len(models3) == 23


# ── Usage & auth parsing ─────────────────────────────────────────────────────

def test_parse_usage_json_converts_remaining_to_utilization():
    parsed_gem = aw.parse_usage_output(LIVE_USAGE_JSON, active_model="gemini-4-hydrogen-low")
    assert parsed_gem["pool"] == "gemini"
    assert parsed_gem["windows"]["five_hour"]["utilization"] == pytest.approx(0.75)
    assert parsed_gem["windows"]["seven_day"]["utilization"] == pytest.approx(0.20)
    assert parsed_gem["windows"]["five_hour"]["resets_at"] > 0

    parsed_claude = aw.parse_usage_output(LIVE_USAGE_JSON, active_model="claude-opus-5-5-high")
    assert parsed_claude["pool"] == "claude_gpt"
    assert parsed_claude["windows"]["seven_day"]["utilization"] == pytest.approx(0.40)
    assert parsed_claude["windows"]["five_hour"]["utilization"] == pytest.approx(0.0)


def test_parse_usage_text_tsv_fallback():
    tsv = (
        "Gemini Models\tWeekly Limit Remaining\t80%\t2026-12-29T06:22:59Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t26%\t2026-12-25T17:00:13Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
    )
    parsed = aw.parse_usage_output(tsv, active_model="gemini-helium-medium")
    assert parsed["windows"]["five_hour"]["utilization"] == pytest.approx(0.74)
    assert parsed["windows"]["seven_day"]["utilization"] == pytest.approx(0.20)


def test_parse_usage_handles_missing_remaining_fraction_and_bad_values():
    raw = json.dumps({
        "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"window": "5h"},
                {"window": "weekly", "remaining_fraction": True},
            ]}
        ]}}
    })
    assert aw.parse_usage_output(raw) is None


def test_check_auth_exit_codes(monkeypatch):
    def run_rc(rc, out="", err=""):
        monkeypatch.setattr(
            aw.subprocess, "run",
            lambda *a, **k: type("R", (), {"returncode": rc, "stdout": out.encode(), "stderr": err.encode()})(),
        )
    run_rc(0, "Signed in as user@example.com")
    assert aw.check_auth(argv=["agy"])[0] is True
    run_rc(1, "", "Not signed in")
    assert aw.check_auth(argv=["agy"])[0] is False
    run_rc(2, "", "unexpected")
    assert aw.check_auth(argv=["agy"])[0] is None


# ── Command building & payload formatting ────────────────────────────────────

def test_build_turn_cmd_plan_mode_never_disables_slash_commands():
    cmd = aw.build_turn_cmd(
        ["agy.exe"], model="gemini-4-hydrogen-low", effort="high",
        conversation_id="conv-123", read_only=True, add_dirs=["C:\\shots"],
    )
    assert cmd[:5] == ["agy.exe", "--input-format", "stream-json", "--output-format", "stream-json"]
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "plan"
    assert "--disable-slash-commands" not in cmd
    assert "--dangerously-skip-permissions" not in cmd
    assert "--effort" not in cmd   # suffixed model avoids conflict
    assert "--conversation" in cmd and cmd[cmd.index("--conversation") + 1] == "conv-123"
    assert "--add-dir" in cmd and cmd[cmd.index("--add-dir") + 1] == "C:\\shots"


def test_build_turn_cmd_full_access_and_unsuffixed_effort():
    cmd = aw.build_turn_cmd(
        ["agy"], model="custom-base-model", effort="high",
        read_only=False, permission_mode="dangerously-skip-permissions",
    )
    assert "--dangerously-skip-permissions" in cmd
    assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "high"
    assert "--mode" not in cmd


def test_format_stream_input_shape():
    raw = aw.format_stream_input("hello world")
    assert raw.endswith("\n")
    obj = json.loads(raw)
    assert obj == {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "hello world"}]},
    }


def test_tool_mapping_normalizes_overlay_icons():
    assert aw._agy_tool_event("read_file", {"parameters": {"Path": "/a/b.py"}}) == ("Read", {"file_path": "/a/b.py"})
    assert aw._agy_tool_event("run_command", {"parameters": {"CommandLine": "ls -la"}}) == ("Bash", {"command": "ls -la"})
    assert aw._agy_tool_event("grep_search", {"parameters": {"Query": "foo"}}) == ("Grep", {"query": "foo"})
    assert aw._agy_tool_event("search_web", {"parameters": {"query": "pytest"}}) == ("WebSearch", {"query": "pytest"})
    assert aw._agy_tool_event("custom_tool", {"parameters": {"x": 1}}) == ("custom_tool", {"x": 1})


def test_terminate_tree_windows_uses_ctrl_break_and_taskkill(monkeypatch):
    monkeypatch.setattr(aw.sys, "platform", "win32")
    monkeypatch.setattr(aw.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    events = []

    class FakeProc:
        pid = 4242
        def poll(self): return None
        def send_signal(self, sig): events.append(("sig", sig))
        def kill(self): events.append(("kill",))

    monkeypatch.setattr(aw.subprocess, "run", lambda cmd, **kw: events.append(("run", cmd)))
    aw._terminate_tree(FakeProc(), force=False)
    assert events == [("sig", 1)]
    events.clear()
    aw._terminate_tree(FakeProc(), force=True)
    assert ("run", ["taskkill", "/F", "/T", "/PID", "4242"]) in events
    assert ("kill",) in events


# ── End-to-end streaming worker integration with a fake agy subprocess ───────

def _drain(q, timeout=5.0):
    out = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            item = q.get(timeout=0.05)
            out.append(item)
            if item[0] == "turn_done":
                return out
        except queue.Empty:
            continue
    return out


def test_worker_streams_events_dedupes_tools_and_resumes(monkeypatch, tmp_path):
    fake = tmp_path / "fake_agy.py"
    fake.write_text(textwrap.dedent("""\
        import json, sys
        args = sys.argv[1:]
        if args == ["models"]:
            sys.stdout.write("gemini-4-hydrogen-low\\tGemini Hydrogen (Low)\\ngemini-helium-high\\tGemini Helium (High)\\n")
            sys.exit(0)
        if args[:1] == ["usage"]:
            sys.stdout.write(json.dumps({"command": {"data": {"groups": [
                {"name": "Gemini Models", "buckets": [
                    {"window": "5h", "remaining_fraction": 0.5},
                    {"window": "weekly", "remaining_fraction": 0.8},
                ]}
            ]}}}) + "\\n")
            sys.exit(0)
        if args == ["login", "--status"]:
            sys.stdout.write("Signed in as test@example.com\\n")
            sys.exit(0)
        # Persistent stream-json loop
        conv_id = "conv-test-1"
        if "--conversation" in args:
            conv_id = args[args.index("--conversation") + 1]
        sys.stdout.write(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"model": "gemini-4-hydrogen-low"}}) + "\\n")
        sys.stdout.flush()
        for line in sys.stdin:
            msg = json.loads(line)
            if msg.get("event") != "user":
                continue
            txt = msg["message"]["content"][0]["text"]
            assert "--dangerously-skip-permissions" in args
            sys.stdout.write("not json noise\\n")
            sys.stdout.write(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": "notes.md"}}}}) + "\\n")
            sys.stdout.write(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": "notes.md"}}}}) + "\\n")
            sys.stdout.write(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 2, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Echo: " + txt.splitlines()[-1]}}) + "\\n")
            sys.stdout.write(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "Echo: " + txt.splitlines()[-1], "usage": {"total_tokens": 1200}}}) + "\\n")
            sys.stdout.flush()
    """), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_OVERLAY_AGY_CMD", json.dumps([sys.executable, "-u", str(fake)]))
    monkeypatch.setattr(aw, "_MODELS_CACHE_FILE", tmp_path / "cache.json")
    ui_q = queue.Queue()
    w = aw.AgyWorker(ui_q, permission_mode="bypassPermissions", effort="low")
    w.start()
    try:
        w.ask("ping one")
        evts = _drain(ui_q)
        assert ("session", "conv-test-1") in evts
        tools = [p for k, p in evts if k == "tool"]
        assert tools == [("Read", {"file_path": "notes.md"})]   # deduped by step_index
        deltas = "".join(p for k, p in evts if k == "delta")
        assert "Echo: ping one" in deltas
        assert "not json noise" not in deltas
        assert any(k == "result" and not p["is_error"] for k, p in evts)
        assert any(k == "ctx_tokens" and p == 1200 for k, p in evts)

        # Resume path emits resumed with requested session id
        w.resume("conv-resume-99")
        w.ask("after resume")
        evts2 = _drain(ui_q)
        assert ("session", "conv-resume-99") in evts2
        assert ("resumed", None) in evts2
        assert "Echo: after resume" in "".join(p for k, p in evts2 if k == "delta")
    finally:
        w.shutdown()
        w.join(timeout=3)


def test_normalize_permission_mode_maps_claude_modes(monkeypatch):
    monkeypatch.setattr(aw, "AGY_PERMISSION_MODE", "dangerously-skip-permissions")
    assert aw.normalize_permission_mode("bypassPermissions") == "dangerously-skip-permissions"
    assert aw.normalize_permission_mode("acceptEdits") == "accept-edits"
    assert aw.normalize_permission_mode("default") == "dangerously-skip-permissions"
    assert aw.normalize_permission_mode("bypassPermissions", read_only=True) == "plan"
    assert aw.normalize_permission_mode("auto") == "auto"
    assert aw.normalize_permission_mode("unknown-mode") == "dangerously-skip-permissions"


def test_resume_pending_mismatch_emits_resume_lost():
    ui_q = queue.Queue()
    w = aw.AgyWorker(ui_q)
    w._conversation_id = "conv-old"
    w._resume_pending = True
    w._on_event({"event": "init", "conversation_id": "conv-new", "init": {}})
    evts = [ui_q.get_nowait() for _ in range(ui_q.qsize())]
    assert ("resume_lost", None) in evts
    assert w._conversation_id == "conv-new"
    assert w._resume_pending is False


def test_idle_exit_missing_conversation_emits_resume_failed():
    ui_q = queue.Queue()
    w = aw.AgyWorker(ui_q)
    w._conversation_id = "conv-gone"
    w._resume_id = "conv-gone"
    w._resume_pending = True
    w._stderr_tail.append('conversation "conv-gone" not found')
    w._on_exit(1)
    evts = [ui_q.get_nowait() for _ in range(ui_q.qsize())]
    assert ("resume_failed", None) in evts
    assert w._conversation_id is None and w._resume_id is None


def test_pdf_text_respects_max_inline_doc_bytes(monkeypatch, tmp_path):
    pdf = tmp_path / "huge.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(aw, "MAX_INLINE_DOC_BYTES", 4)
    assert aw._pdf_text(pdf, 0) == ("", 0)


def test_remember_attach_dirs_tracks_external_parents(tmp_path):
    ext = tmp_path / "external_docs"
    ext.mkdir()
    doc = ext / "spec.pdf"
    doc.write_bytes(b"%PDF")
    w = aw.AgyWorker(queue.Queue())
    w._remember_attach_dirs([str(doc)])
    assert str(ext.resolve()) in w._extra_add_dirs
    assert str(ext.resolve()) in w._current_launch_sig()[3]


def test_interrupt_proc_skips_stale_generation(monkeypatch):
    calls = []
    monkeypatch.setattr(aw, "_terminate_tree", lambda proc, force=False: calls.append((proc, force)))
    w = aw.AgyWorker(queue.Queue())
    t1 = object()
    w._gen = 2
    w._turn = object()
    w._interrupt_proc("proc-1", gen=1, turn_obj=t1)
    w._interrupt_proc("proc-1", gen=2, turn_obj=t1)
    assert calls == []
    w._interrupt_proc("proc-1", gen=2, turn_obj=w._turn)
    assert calls == [("proc-1", False)]
