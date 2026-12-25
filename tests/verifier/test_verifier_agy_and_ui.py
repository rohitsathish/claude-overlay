"""Verifier regression tests for AntiGravity worker and UI edge cases."""
import json
import queue
import subprocess

import agyworker as aw
import claude_overlay as co


def _type(ov, text):
    ov._ph_out()
    ov.entry.delete("1.0", "end")
    ov.entry.insert("1.0", text)
    ov._ph_active = False


def test_agy_build_turn_cmd_honours_bypass_permissions_mode(monkeypatch):
    """Overlay passes Claude's full-access name ('bypassPermissions') to AgyWorker."""
    monkeypatch.setattr(aw, "AGY_PERMISSION_MODE", "dangerously-skip-permissions")
    cmd = aw.build_turn_cmd(
        ["agy"],
        model="gemini-4-hydrogen-low",
        read_only=False,
        permission_mode="bypassPermissions",
    )
    assert "--dangerously-skip-permissions" in cmd
    assert "--mode" not in cmd


def test_agy_worker_compact_preserves_resume_id_when_cli_raises(monkeypatch):
    """_teardown() already killed the live process; a failed compact must not drop the conversation."""
    ui_q = queue.Queue()
    w = aw.AgyWorker(ui_q)
    w._conversation_id = "conv-keep-1"
    w._resume_id = None
    monkeypatch.setattr(aw, "agy_command", lambda: ["agy"])
    monkeypatch.setattr(w, "_teardown", lambda: None)

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=120)

    monkeypatch.setattr(aw.subprocess, "run", boom)
    w._do_compact()
    assert w._resume_id == "conv-keep-1"


def test_agy_worker_exit_with_missing_conversation_clears_ids():
    """Exiting with 'conversation ... not found' must reset IDs so the next send starts fresh."""
    ui_q = queue.Queue()
    w = aw.AgyWorker(ui_q)
    w._conversation_id = "conv-gone"
    w._resume_id = "conv-gone"
    w._turn = {"started": 0.0, "last": 0.0, "texted": False, "tools": 0, "tool_steps": set()}
    w._stderr_tail.append("Error: conversation conv-gone not found")
    w._on_exit(1)
    assert w._conversation_id is None
    assert w._resume_id is None


def test_manual_agy_model_pick_before_catalog_is_not_overwritten(overlay, tmp_path, monkeypatch):
    """Picking a model from the fallback catalog before agy_models arrives must win over saved state."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"agy_model": "gemini-helium"}), "utf-8")
    monkeypatch.setattr(co, "STATE_FILE", state)
    overlay.switch_provider("agy")
    overlay._chosen_model = co._startup_model("agy")
    overlay._apply_remembered_model()
    overlay._switch_model("gemini-4-neon")
    overlay.worker.calls.clear()
    overlay._handle("agy_models", [
        {
            "id": "gemini-helium-low",
            "label": "Gemini Helium (Low)",
            "family_id": "gemini-helium",
            "family_label": "Gemini Helium",
            "effort": "low",
        },
        {
            "id": "gemini-4-neon-low",
            "label": "Gemini Neon (Low)",
            "family_id": "gemini-4-neon",
            "family_label": "Gemini Neon",
            "effort": "low",
        },
    ])
    assert ("set_model", ("gemini-helium",)) not in overlay.worker.calls
    assert overlay._chosen_model == "gemini-4-neon"


def test_handoff_context_survives_rate_limited_first_turn(overlay):
    """If the first transferred turn fails before reaching the provider, retry must keep the handoff."""
    overlay.auto_shot = False
    _type(overlay, "First question")
    overlay._send_or_stop()
    overlay._handle("delta", "First answer")
    overlay._handle("result", {"is_error": False, "subtype": "success"})
    overlay._handle("turn_done", None)

    assert overlay.switch_provider("agy", mode="transfer") is True
    assert overlay._handoff_pending is True
    overlay.worker.calls.clear()

    _type(overlay, "Follow up")
    overlay._send_or_stop()
    overlay._handle("result", {"is_error": True, "subtype": "rate_limit_error", "result": "limit reached"})
    overlay._handle("turn_done", None)

    assert overlay._entry_text() == "Follow up"
    assert overlay._handoff_pending is True
