"""Temporary window restores must respect a hide requested in the meantime."""

from types import SimpleNamespace

import claude_overlay as co


def test_taskbar_nudge_preserves_a_newer_hide(overlay, monkeypatch):
    scheduled = []
    maps = []
    monkeypatch.setattr(co, "IS_MAC", False)
    monkeypatch.setattr(co, "TASKBAR_BUTTON", True)
    monkeypatch.setattr(overlay, "visible", True)
    monkeypatch.setattr(overlay, "_set_taskbar_button", lambda: None)
    monkeypatch.setattr(overlay.root, "withdraw", lambda: None)
    monkeypatch.setattr(overlay.root, "after", lambda delay, callback: scheduled.append(callback))
    monkeypatch.setattr(overlay.root, "deiconify", lambda: maps.append(True))

    overlay._install_taskbar_button()
    assert scheduled
    overlay._hide_window()
    scheduled[0]()

    assert not overlay.visible
    assert maps == []


def test_capture_restore_preserves_hide_during_event_pump(overlay, monkeypatch):
    maps = []
    monkeypatch.setattr(co, "IS_MAC", False)
    monkeypatch.setattr(co, "time", SimpleNamespace(sleep=lambda delay: None))
    monkeypatch.setattr(co, "enumerate_monitors", lambda: [])
    monkeypatch.setattr(overlay, "visible", True)
    monkeypatch.setattr(overlay, "_capture_excluded", False)
    monkeypatch.setattr(overlay, "_grab_shots_scoped", lambda monitors: ([{"path": "shot.png"}], None))
    monkeypatch.setattr(overlay, "_set_taskbar_button", lambda: None)
    monkeypatch.setattr(overlay.root, "withdraw", lambda: None)
    monkeypatch.setattr(overlay.root, "update", overlay._hide_window)
    monkeypatch.setattr(overlay.root, "deiconify", lambda: maps.append(True))
    monkeypatch.setattr(overlay.root, "lift", lambda: None)
    monkeypatch.setattr(overlay.root, "after", lambda *args: None)

    assert overlay.capture(announce=False, quiet=True)

    assert not overlay.visible
    assert maps == []
