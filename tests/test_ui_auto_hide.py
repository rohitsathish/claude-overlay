"""Auto-hide (AUTO_HIDE_SECONDS) and a hidden start (START_HIDDEN).

Auto-hide: the overlay hides itself after N seconds unused — never while it has the
keyboard, has the pointer over it, or Claude is still replying — and the hotkey brings it
back with a fresh countdown; the title-bar pin holds it up. A hidden start launches with
no window until the hotkey.
No test here shows a real window."""
import time

import pytest

import claude_overlay as co
import config

# Taken at collection, before conftest's session fixture stubs it out for the suite.
_REAL_INSTALL_TRAY_ICON = co.Overlay._install_tray_icon


@pytest.fixture
def auto(overlay, monkeypatch):
    calls = []
    monkeypatch.setattr(overlay, "auto_hide_seconds", 30)
    monkeypatch.setattr(overlay, "visible", True)
    monkeypatch.setattr(overlay, "busy", False)
    monkeypatch.setattr(overlay, "_idle_since", 1000.0)
    monkeypatch.setattr(overlay.root, "withdraw", lambda: calls.append("hide"))
    monkeypatch.setattr(overlay.root, "state", lambda *a: "normal")   # the suite's root is withdrawn
    return overlay, calls


def test_off_by_default():
    assert config.AUTO_HIDE_SECONDS == 0


def test_no_overlay_method_is_defined_twice():
    # A second `def` with an existing name silently replaces the first. Adding auto-hide once
    # did exactly that to _overlay_in_use, the auto-updater's "has the user started?" guard.
    import ast
    import collections
    tree = ast.parse(open(co.__file__, encoding="utf-8").read())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Overlay")
    names = collections.Counter(n.name for n in cls.body
                                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    assert [n for n, c in names.items() if c > 1] == []


def test_config_json_value_is_clamped_not_rejected():
    check = config._USER_CONFIG_KEYS["AUTO_HIDE_SECONDS"]
    assert check(30) == 30 and check(-5) == 0 and check(99999) == 3600


def test_hides_once_idle_for_the_set_time(auto, monkeypatch):
    ov, calls = auto
    monkeypatch.setattr(ov, "_auto_hide_paused", lambda: False)
    ov._auto_hide_check(now=1029.0)
    assert calls == [] and ov.visible is True
    ov._auto_hide_check(now=1030.0)
    assert calls == ["hide"] and ov.visible is False


def test_being_used_restarts_the_countdown(auto, monkeypatch):
    ov, calls = auto
    in_use = {"v": True}
    monkeypatch.setattr(ov, "_auto_hide_paused", lambda: in_use["v"])
    ov._auto_hide_check(now=1100.0)        # in use long past the limit: stays, countdown restarts
    assert calls == []
    in_use["v"] = False
    ov._auto_hide_check(now=1129.0)
    assert calls == []
    ov._auto_hide_check(now=1130.0)
    assert calls == ["hide"]


def test_never_hides_while_claude_is_replying(auto, monkeypatch):
    ov, calls = auto
    ov.busy = True
    monkeypatch.setattr(ov.root, "winfo_containing", lambda *a: None)   # pointer elsewhere
    monkeypatch.setattr(co._user32, "GetForegroundWindow", lambda: 0)    # keyboard elsewhere
    ov._auto_hide_check(now=5000.0)
    assert calls == []


@pytest.mark.parametrize("away", ["withdrawn", "mac_capture"])
def test_never_hides_while_something_else_has_it_out_of_the_way(auto, monkeypatch, away):
    # A screenshot (or, on Windows, the startup taskbar nudge) takes the window away and puts
    # it back itself; hiding in between would leave it on screen with visible False.
    ov, calls = auto
    if away == "withdrawn":
        monkeypatch.setattr(ov.root, "state", lambda *a: "withdrawn")
    else:
        monkeypatch.setattr(ov, "_capturing", True, raising=False)
    monkeypatch.setattr(ov.root, "winfo_containing", lambda *a: None)
    monkeypatch.setattr(co._user32, "GetForegroundWindow", lambda: 0)
    ov._auto_hide_check(now=5000.0)
    assert calls == [] and ov.visible is True


def test_a_screenshot_leaves_a_hidden_overlay_hidden(overlay, monkeypatch):
    # An armed retry can take a shot while the overlay is hidden; taking it away for the shot
    # and mapping it back after would put it on screen with visible False.
    calls = []
    monkeypatch.setattr(overlay, "visible", False)
    monkeypatch.setattr(overlay, "_capture_excluded", False)
    monkeypatch.setattr(overlay, "_grab_shots_scoped",
                        lambda mons: ([{"path": "x.png", "primary": True, "index": 1}], None))
    for name in ("withdraw", "deiconify"):
        monkeypatch.setattr(overlay.root, name, lambda n=name: calls.append(n))
    monkeypatch.setattr(overlay, "_mac_hide_for_capture", lambda: calls.append("mac_hide"),
                        raising=False)
    overlay._capture(announce=False, hide=True, quiet=True)
    assert calls == []


def test_pointer_or_keyboard_in_the_overlay_counts_as_in_use(auto, monkeypatch):
    ov, _ = auto
    monkeypatch.setattr(ov, "_hwnd", lambda: 111)
    monkeypatch.setattr(co._user32, "GetForegroundWindow", lambda: 0)
    monkeypatch.setattr(ov.root, "winfo_containing", lambda *a: ov.root)
    assert ov._auto_hide_paused() is True                                  # pointer over it
    monkeypatch.setattr(ov.root, "winfo_containing", lambda *a: None)
    assert ov._auto_hide_paused() is False                                 # nothing: idle
    monkeypatch.setattr(co._user32, "GetForegroundWindow", lambda: 111)
    assert ov._auto_hide_paused() is True                                  # keyboard in it


def test_hidden_overlay_does_not_count_down(auto, monkeypatch):
    ov, calls = auto
    monkeypatch.setattr(ov, "_auto_hide_paused", lambda: False)
    ov.visible = False
    ov._auto_hide_check(now=9000.0)
    assert calls == [] and ov._idle_since == 9000.0


def test_summoning_gives_the_full_time_again(auto, monkeypatch):
    ov, _ = auto
    monkeypatch.setattr(ov.root, "deiconify", lambda: None)    # keep the test window hidden
    monkeypatch.setattr(ov, "_force_foreground", lambda: None)
    monkeypatch.setattr(ov, "_raise_to_front", lambda focus=False: None)
    ov.visible = False
    ov._show_window()
    assert time.monotonic() - ov._idle_since < 1.0


# ── START_HIDDEN: a sign-in launch that waits for the hotkey ─────────────────────────────

def test_start_hidden_is_off_by_default():
    assert config.START_HIDDEN is False


def test_hidden_start_skips_the_startup_taskbar_nudge(overlay, monkeypatch):
    # The nudge is a withdraw -> deiconify; on a hidden start it would put the window up.
    calls = []
    monkeypatch.setattr(co, "IS_MAC", False)   # the nudge is Windows-only; a Mac's Dock tile needs none
    monkeypatch.setattr(co, "TASKBAR_BUTTON", True)
    monkeypatch.setattr(overlay, "visible", False)
    monkeypatch.setattr(overlay, "_taskbar_nudge_pending", False)
    monkeypatch.setattr(overlay.root, "withdraw", lambda: calls.append("withdraw"))
    monkeypatch.setattr(overlay.root, "deiconify", lambda: calls.append("deiconify"))
    overlay._install_taskbar_button()
    assert calls == [] and overlay._taskbar_nudge_pending is True


def test_first_show_after_a_hidden_start_stamps_the_taskbar_style_before_mapping(overlay, monkeypatch):
    calls = []
    monkeypatch.setattr(overlay, "visible", False)
    monkeypatch.setattr(overlay, "_taskbar_nudge_pending", True)
    monkeypatch.setattr(overlay, "_set_taskbar_button", lambda: calls.append("style"))
    monkeypatch.setattr(overlay.root, "deiconify", lambda: calls.append("map"))
    monkeypatch.setattr(overlay, "_force_foreground", lambda: None)
    monkeypatch.setattr(overlay, "_raise_to_front", lambda focus=False: None)
    overlay._show_window()
    assert calls[:2] == ["style", "map"] and overlay._taskbar_nudge_pending is False


# ── the title-bar pin: auto-hide paused while it's on ─────────────────────────────────────

def test_pin_holds_the_overlay_up(auto, monkeypatch):
    ov, calls = auto
    monkeypatch.setattr(ov, "pinned", True)
    monkeypatch.setattr(ov.root, "winfo_containing", lambda *a: None)   # pointer elsewhere
    monkeypatch.setattr(co._user32, "GetForegroundWindow", lambda: 0)    # keyboard elsewhere
    assert ov._auto_hide_paused() is True
    ov._auto_hide_check(now=5000.0)
    assert calls == []


def test_toggling_the_pin_remembers_it_and_restarts_the_countdown(overlay, monkeypatch):
    monkeypatch.setattr(overlay, "pinned", False)
    monkeypatch.setattr(overlay, "_idle_since", 0.0)
    overlay.toggle_pin()
    assert overlay.pinned is True and co._load_state().get("pinned") is True
    overlay.toggle_pin()
    assert overlay.pinned is False and co._load_state().get("pinned") is False
    assert time.monotonic() - overlay._idle_since < 1.0


def test_no_pin_button_while_auto_hide_is_off(overlay):
    # The suite builds the overlay with the committed default (auto-hide off).
    assert config.AUTO_HIDE_SECONDS == 0 and overlay.auto_hide_seconds == 0
    assert not overlay.pin_btn.winfo_manager()


def test_auto_hide_off_never_hides(auto, monkeypatch):
    ov, calls = auto
    ov.auto_hide_seconds = 0
    monkeypatch.setattr(ov, "_auto_hide_paused", lambda: False)
    ov._auto_hide_check(now=99999.0)
    assert calls == [] and ov.visible is True


# ── the ⚙ menu's auto-hide delay ──────────────────────────────────────────────────────────

def _auto_hide_row(ov):
    return next((lbl, cmd) for lbl, cmd in ov._gear_items() if "Auto-hide" in lbl)


def test_gear_menu_offers_the_delays_and_ticks_the_active_one(overlay, monkeypatch):
    monkeypatch.setattr(overlay, "auto_hide_seconds", 20)
    lbl, sub = _auto_hide_row(overlay)
    assert lbl.strip() == "Auto-hide: 20 s"
    assert [l.strip("✓ ") for l, _ in sub] == ["Off", "10 s", "20 s", "30 s", "1 min",
                                                "2 min", "5 min"]
    assert [l.strip(" ") for l, _ in sub if "✓" in l] == ["✓  20 s"]


def test_choosing_a_delay_applies_now_and_is_remembered(overlay, monkeypatch):
    monkeypatch.setattr(overlay, "auto_hide_seconds", 0)
    monkeypatch.setattr(overlay, "_idle_since", 0.0)
    _, sub = _auto_hide_row(overlay)
    dict((l.strip("✓ "), c) for l, c in sub)["1 min"]()
    assert overlay.auto_hide_seconds == 60 and co._load_state().get("auto_hide_seconds") == 60
    assert time.monotonic() - overlay._idle_since < 1.0         # a full countdown from now
    assert overlay.pin_btn.winfo_manager() == "pack"           # the pin comes with it
    overlay.set_auto_hide(0)
    assert co._load_state().get("auto_hide_seconds") == 0 and not overlay.pin_btn.winfo_manager()


def test_remembered_delay_wins_over_config_at_launch(monkeypatch):
    monkeypatch.setattr(co, "AUTO_HIDE_SECONDS", 20)
    co._save_state(auto_hide_seconds=120)
    assert co._startup_auto_hide() == 120
    co._save_state(auto_hide_seconds=0)                          # "Off" is a real choice too
    assert co._startup_auto_hide() == 0


@pytest.mark.parametrize("bad", [45, -10, "30", True, None, 30.0])
def test_invalid_remembered_delay_falls_back_to_config(monkeypatch, bad):
    monkeypatch.setattr(co, "AUTO_HIDE_SECONDS", 20)
    co._save_state(auto_hide_seconds=bad)
    assert co._startup_auto_hide() == 20


# ── the title-bar —: hide to the tray ─────────────────────────────────────────────────────

@pytest.mark.parametrize("tray_shown, mac, expect", [(True, False, "hide"),
                                                     (False, False, "collapse"),
                                                     (True, True, "collapse")])
def test_minimize_hides_to_the_tray_only_when_its_icon_is_up(overlay, monkeypatch,
                                                              tray_shown, mac, expect):
    # No tray icon (TRAY_ICON off, or the shell refused it) or macOS: — keeps the orb, so
    # the window can't be lost.
    calls = []
    monkeypatch.setattr(co, "IS_MAC", mac)
    monkeypatch.setattr(co, "tray_icon_shown", lambda: tray_shown, raising=False)
    monkeypatch.setattr(overlay, "visible", True)
    monkeypatch.setattr(overlay.root, "withdraw", lambda: calls.append("hide"))
    monkeypatch.setattr(overlay, "toggle_collapse", lambda: calls.append("collapse"))
    overlay.minimize()
    assert calls == [expect] and overlay.visible is (expect != "hide")


def test_tray_icon_off_installs_no_icon_to_minimize_to(overlay, monkeypatch):
    calls = []
    monkeypatch.setattr(co, "IS_MAC", False)
    monkeypatch.setattr(co, "TRAY_ICON", False)
    monkeypatch.setattr(co, "install_tray_icon", lambda **kw: calls.append(1), raising=False)
    _REAL_INSTALL_TRAY_ICON(overlay)
    assert calls == []


def test_delay_labels():
    assert [co._auto_hide_label(s) for s in (0, 10, 60, 90, 300)] == [
        "Off", "10 s", "1 min", "90 s", "5 min"]
