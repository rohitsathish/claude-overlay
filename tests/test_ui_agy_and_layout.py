"""What the fork adds to the UI around AGY mode: the remembered model, mid-chat switching with user choice,
and responsive layout/spacing/settings popover invariants."""
import json
import time

import pytest

import claude_overlay as co
import agyextra
from conftest import chat_text


def _type(ov, text):
    ov._ph_out()
    ov.entry.delete("1.0", "end")
    ov.entry.insert("1.0", text)
    ov._ph_active = False


def _send_and_reply(ov, user_msg, reply_msg):
    ov.auto_shot = False
    _type(ov, user_msg)
    ov._send_or_stop()
    ov._handle("delta", reply_msg)
    ov._handle("result", {"is_error": False, "subtype": "success"})
    ov._handle("turn_done", None)


def _agy_models(*ids):
    return [{"id": i, "label": lbl, "efforts": ["low", "medium", "high", "xhigh"],
             "default_effort": "high", "is_default": i == "gemini-4-neon"}
            for i, lbl in (("gemini-4-neon", "Gemini Neon"), ("gemini-helium", "Gemini Helium"),
                           ("claude-opus-5-5", "Claude Opus 5.5")) if not ids or i in ids]


# ── AGY palette, menus, persistence & quota ──────────────────────────────────

@pytest.mark.parametrize("theme", ["light", "dark"])
def test_agy_palette_shares_collision_pattern(theme):
    claude, agy = co.THEMES[theme], co.AGY_THEMES[theme]
    roles = sorted(set(claude) & set(agy))
    assert set(claude) <= set(agy)
    for i, a in enumerate(roles):
        for b in roles[i + 1:]:
            assert (claude[a].lower() == claude[b].lower()) == (agy[a].lower() == agy[b].lower()), \
                f"{theme}: {a}/{b} collision mismatch"


def test_switch_to_agy_recolors_and_sets_branding(overlay):
    overlay.switch_provider("agy")
    assert overlay.provider == "agy"
    assert dict(co.T) == overlay._palette_for("agy")
    assert overlay.title_lbl.cget("text") == "AGY"
    assert overlay.entry.get("1.0", "end-1c") == co.AGY_PLACEHOLDER
    assert "▲ AGY" in chat_text(overlay)
    assert co._load_state().get("provider") == "agy"


def test_agy_model_and_effort_menus_and_persistence(overlay):
    overlay.switch_provider("agy")
    overlay._handle("agy_models", _agy_models())
    overlay._handle("model", "gemini-helium")
    assert [lbl for lbl, _ in overlay._menu_models()] == ["Gemini Neon", "Gemini Helium",
                                                          "Claude Opus 5.5"]
    assert overlay._model_label() == "Gemini Helium"
    overlay._handle("effort", "medium")
    assert co._load_state().get("agy_effort") == "medium"
    assert co._startup_effort("agy") == "medium"

    overlay._switch_model("gemini-helium")
    assert co._load_state().get("agy_model") == "gemini-helium"
    assert ("set_model", ("gemini-helium",)) in overlay.worker.calls


def test_agy_menu_before_agy_has_answered_offers_the_last_known_list(overlay, tmp_path, monkeypatch):
    monkeypatch.setattr(agyextra, "_CACHE", tmp_path / "models.json")
    overlay.switch_provider("agy")
    assert ("Gemini Helium", "gemini-helium") in overlay._menu_models()      # built in
    agyextra.remember_models(_agy_models("gemini-4-neon"))
    assert overlay._menu_models() == [("Gemini Neon", "gemini-4-neon")]       # last reported


def test_agy_remembered_model_waits_for_the_list(overlay, tmp_path, monkeypatch):
    # The owner's own state file, as the fork's first AGY worker left it.
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"provider": "agy", "agy_model": "gemini-helium",
                             "agy_effort": "medium", "agy_last_session": {
                                 "id": "0b44eb8c-0000-4000-8000-000000000000",
                                 "ts": time.time(), "cwd": co.WORKING_DIR}}), "utf-8")
    monkeypatch.setattr(co, "STATE_FILE", p)
    overlay.switch_provider("agy")
    assert overlay.effort == "medium"
    assert overlay._resume_btn is not None                 # the saved conversation is offered
    assert not [c for c in overlay.worker.calls if c[0] == "set_model"]
    overlay._handle("agy_models", _agy_models())
    assert ("set_model", ("gemini-helium",)) in overlay.worker.calls


def test_agy_forgets_a_model_it_no_longer_offers(overlay):
    co._save_state(agy_model="gemini-old")
    overlay.switch_provider("agy")
    overlay._handle("agy_models", _agy_models())
    assert not [c for c in overlay.worker.calls if c[0] == "set_model"]
    assert co._load_state().get("agy_model") is None


def test_a_model_picked_before_the_list_beats_the_remembered_one(overlay):
    co._save_state(agy_model="gemini-helium")
    overlay.switch_provider("agy")
    overlay._switch_model("gemini-4-neon")
    overlay.worker.calls.clear()
    overlay._handle("agy_models", _agy_models())
    assert not [c for c in overlay.worker.calls if c[0] == "set_model"]
    assert overlay._chosen_model == "gemini-4-neon"


def test_agy_usage_panel_names_the_other_allowance(overlay):
    overlay.switch_provider("agy")
    overlay._handle("model", "gemini-helium")
    mine = {"seven_day": {"utilization": 0.74, "resets_at": None}}
    overlay._handle("agy_quota", {"windows": mine, "status": None, "pools": {
        "gemini": mine, "claude_gpt": {"seven_day": {"utilization": 0.10, "resets_at": None}}}})
    assert "week 74%" in overlay.quota_lbl.cget("text")
    panel = overlay._usage_panel_text()
    assert "74%" in panel and "Claude/GPT" in panel and "week 10%" in panel


def test_agy_auth_gate_holds_sends_and_recovers(overlay):
    overlay.switch_provider("agy")
    overlay._handle("agy_auth", {"ok": False, "detail": "signed out"})
    assert overlay._auth_dead is True
    assert "agy login" in chat_text(overlay)
    _type(overlay, "hello")
    assert overlay._auth_blocks_send() is True
    assert overlay._entry_text() == "hello"
    overlay._handle("agy_auth", {"ok": True, "detail": "ok"})
    assert overlay._auth_dead is False
    assert overlay._auth_blocks_send() is False


# ── Mid-chat provider switching (user choice, NO forced clear) ───────────────

def test_empty_chat_switches_immediately_without_prompt(overlay):
    assert overlay.switch_provider("agy") is True
    assert overlay.provider == "agy"
    assert overlay._switch_panel is None


def test_active_chat_opens_choice_card_and_cancel_keeps_state(overlay):
    _send_and_reply(overlay, "Hello Claude", "Hi from Claude")
    old_worker = overlay.worker
    assert overlay.switch_provider("agy") is False
    assert overlay._switch_panel is not None
    assert overlay.provider == "claude"
    assert overlay.worker is old_worker

    # Cancel restores state untouched
    overlay._dismiss_switch_prompt()
    assert overlay._switch_panel is None
    assert overlay.provider == "claude"
    assert "Hi from Claude" in chat_text(overlay)
    assert overlay._chat_history[0]["text"] == "Hello Claude"
    assert overlay._chat_history[1]["text"] == "Hi from Claude"
    assert len(overlay._chat_history) == 2


def test_transfer_context_preserves_chat_and_sends_transcript_once(overlay):
    _send_and_reply(overlay, "What is 2+2?", "2+2 is 4.")
    old_worker = overlay.worker
    # Trigger choice card, then pick Transfer context
    assert overlay.switch_provider("agy") is False
    assert overlay._switch_panel is not None
    overlay.switch_provider("agy", mode="transfer")

    assert overlay.provider == "agy"
    assert overlay.worker is not old_worker
    assert ("shutdown", ()) in old_worker.calls
    assert overlay._switch_panel is None
    assert "2+2 is 4." in chat_text(overlay)
    assert "context transferred" in chat_text(overlay)
    assert overlay._handoff_pending is True

    # First prompt to AGY receives transferred context + user message
    overlay.auto_shot = False
    _type(overlay, "Now multiply that by 5")
    overlay._send_or_stop()
    first_prompt = [c[1][0] for c in overlay.worker.calls if c[0] == "ask"][0]
    assert "Conversation context transferred" in first_prompt
    assert "What is 2+2?" in first_prompt
    assert "2+2 is 4." in first_prompt
    assert "Now multiply that by 5" in first_prompt
    assert overlay._handoff_pending is False

    # Finish turn and send second turn natively (no repeated transcript!)
    overlay._handle("delta", "20.")
    overlay._handle("result", {"is_error": False, "subtype": "success"})
    overlay._handle("turn_done", None)
    overlay.worker.calls.clear()
    _type(overlay, "And add 1?")
    overlay._send_or_stop()
    second_prompt = [c[1][0] for c in overlay.worker.calls if c[0] == "ask"][0]
    assert "Conversation context transferred" not in second_prompt
    assert "And add 1?" in second_prompt


def test_multi_switch_chain_a_to_b_to_c_and_back_to_a_no_duplication(overlay):
    _send_and_reply(overlay, "Q1", "A1")
    overlay.switch_provider("codex", mode="transfer")
    _send_and_reply(overlay, "Q2", "A2")
    overlay.switch_provider("agy", mode="transfer")
    _send_and_reply(overlay, "Q3", "A3")
    overlay.switch_provider("claude", mode="transfer")
    overlay.auto_shot = False
    _type(overlay, "Q4")
    overlay._send_or_stop()

    prompt = [c[1][0] for c in overlay.worker.calls if c[0] == "ask"][0]
    assert prompt.count("User: Q1") == 1
    assert prompt.count("Assistant (Claude): A1") == 1
    assert prompt.count("User: Q2") == 1
    assert prompt.count("Assistant (Codex): A2") == 1
    assert prompt.count("User: Q3") == 1
    assert prompt.count("Assistant (AGY): A3") == 1
    assert prompt.count("Conversation context transferred") == 1
    assert "Q4" in prompt


def test_start_fresh_chat_clears_history_and_transcript(overlay):
    _send_and_reply(overlay, "Old question", "Old answer")
    overlay._queue = [{"text": "queued note", "images": [], "docs": [], "shots": []}]
    overlay.switch_provider("codex", mode="fresh")
    assert overlay.provider == "codex"
    assert overlay._chat_history == []
    assert overlay._handoff_pending is False
    assert "Old answer" not in chat_text(overlay)
    assert "queued note" in chat_text(overlay)


def test_streaming_switch_warns_and_stops_cleanly(overlay):
    overlay.add_user("Write something long")
    overlay._chat_history.append({"role": "user", "provider": "claude", "text": "Write something long"})
    overlay._turn_raw = "Partial reply so far"
    overlay._set_busy(True)
    old_worker = overlay.worker

    # Opens choice card with streaming copy; does NOT kill turn yet
    assert overlay.switch_provider("agy") is False
    assert overlay._switch_panel is not None
    assert overlay._switch_panel._streaming is True
    assert overlay.busy is True
    assert ("interrupt", ()) not in old_worker.calls

    # Choosing Stop & transfer cleanly interrupts, records partial reply, swaps provider
    overlay.switch_provider("agy", mode="transfer")
    assert ("interrupt", ()) in old_worker.calls
    assert ("shutdown", ()) in old_worker.calls
    assert overlay.provider == "agy"
    assert overlay.busy is False
    assert any("Partial reply so far [stopped]" in m["text"] for m in overlay._chat_history)


def test_format_handoff_context_caps_large_history():
    history = [
        {"role": "user", "provider": "claude", "text": f"msg {i} " + ("x" * 400)}
        for i in range(20)
    ]
    out = co._format_handoff_context(history, max_chars=2000)
    assert len(out) <= 2050
    assert "omitted for brevity" in out
    assert "msg 19" in out
    assert "msg 0 " not in out


# ── UI spacing, settings popover & responsive invariants ─────────────────────

def test_settings_popover_opens_and_closes(overlay):
    overlay._gear_menu()
    assert overlay._settings_panel is not None
    overlay._close_settings_panel()
    assert overlay._settings_panel is None


def test_settings_popover_fits_short_window_and_escape_priority(overlay):
    before = overlay.root.geometry()
    try:
        overlay.root.geometry(f"{co.UI_WIN_MIN[0]}x{co.UI_WIN_MIN[1]}+40+40")
        overlay.root.update_idletasks()
        overlay._gear_menu()
        panel = overlay._settings_panel
        assert panel is not None
        panel.update_idletasks()
        top_y = int(panel.place_info()["y"])
        panel_h = int(panel.place_info()["height"])
        assert top_y >= overlay.px(co.UI_TITLEBAR_H)
        assert top_y + panel_h <= overlay.root.winfo_height()

        # Escape dismisses popover first even while busy / queued (does not Stop or drop queue).
        overlay._queue = [{"text": "keep me", "images": [], "docs": []}]
        overlay._set_busy(True)
        assert overlay._on_escape() == "break"
        assert overlay._settings_panel is None
        assert overlay.busy is True
        assert len(overlay._queue) == 1

        # Same Escape priority for mid-chat switch card.
        overlay._show_switch_prompt("agy", streaming=True)
        assert overlay._on_escape() == "break"
        assert overlay._switch_panel is None
        assert overlay.busy is True
    finally:
        overlay._set_busy(False)
        overlay._queue = []
        overlay.root.geometry(before)


def test_settings_popover_outside_click_dismisses(overlay):
    overlay._gear_menu()
    assert overlay._settings_panel is not None
    overlay._on_outside_click(type("E", (), {"widget": overlay.chat})())
    assert overlay._settings_panel is None


def test_handoff_context_retry_does_not_duplicate_user_turn(overlay):
    overlay.auto_shot = False
    _type(overlay, "Q1")
    overlay._send_or_stop()
    overlay._handle("delta", "A1")
    overlay._handle("result", {"is_error": False, "subtype": "success"})
    overlay._handle("turn_done", None)

    assert overlay.switch_provider("agy", mode="transfer") is True
    overlay.worker.calls.clear()
    _type(overlay, "Q2")
    overlay._send_or_stop()
    overlay._handle("result", {"is_error": True, "subtype": "rate_limit_error", "result": "limit"})
    overlay._handle("turn_done", None)
    assert overlay._handoff_pending is True
    assert [m["text"] for m in overlay._chat_history] == ["Q1", "A1"]

    # Re-sending Q2 must include Q1/A1 handoff again and record Q2 once.
    overlay.worker.calls.clear()
    overlay._send_or_stop()
    prompt = [c[1][0] for c in overlay.worker.calls if c[0] == "ask"][0]
    assert "Q1" in prompt and "A1" in prompt and "Q2" in prompt
    assert [m["text"] for m in overlay._chat_history] == ["Q1", "A1", "Q2"]


def test_unmapped_titlebar_keeps_full_labels_and_statusline(overlay, monkeypatch):
    """Before first map Tk reports winfo_width()==1; never hide labels for that."""
    overlay._model = "claude-opus-4-8"
    overlay._quota_polled = {"windows": {"seven_day": {"utilization": 0.58}}}
    monkeypatch.setattr(overlay.titlebar, "winfo_width", lambda: 1)
    monkeypatch.setattr(overlay.statusline_frame, "winfo_width", lambda: 1)
    overlay._last_switch_tight = None
    overlay._on_titlebar_configure()
    overlay._fit_statusline_text()
    assert f"v{co.__version__}" in overlay.ver_lbl.cget("text")


@pytest.mark.parametrize("w,h", [(340, 480), (440, 640), (760, 720)])
def test_responsive_layout_invariants_across_sizes(overlay, monkeypatch, w, h):
    overlay._model = "claude-opus-4-8"
    overlay._quota_polled = {"windows": {"seven_day": {"utilization": 0.58}}}
    pw, ph = overlay.px(w), overlay.px(h)
    before = overlay.root.geometry()
    try:
        overlay.root.geometry(f"{pw}x{ph}+40+40")
        overlay.root.update_idletasks()
        # On withdrawn Tk roots (notably Windows), child frames may stay at 1px
        # until mapped. Drive the laid-out width deterministically across OSes.
        if overlay.titlebar.winfo_width() <= 1 or not overlay.root.winfo_ismapped():
            monkeypatch.setattr(overlay.titlebar, "winfo_width", lambda: pw)
        if overlay.statusline_frame.winfo_width() <= 1 or not overlay.root.winfo_ismapped():
            monkeypatch.setattr(overlay.statusline_frame, "winfo_width", lambda: pw)
        overlay._last_switch_tight = None
        overlay._on_titlebar_configure()
        overlay._fit_statusline_text()
        assert overlay.provider_switch.winfo_reqwidth() > 0
        assert overlay.entry.winfo_width() >= 0
        if w < 400:
            assert overlay.ver_lbl.cget("text") == ""
        elif w >= 700:
            assert f"v{co.__version__}" in overlay.ver_lbl.cget("text")

        def _assert_fits():
            avail = overlay.statusline_frame.winfo_width()
            if avail > 1:
                f = overlay.f_small
                parts = [
                    overlay.statusline.cget("text"),
                    overlay.effort_lbl.cget("text"),
                    overlay.ctx_lbl.cget("text"),
                    overlay.quota_lbl.cget("text"),
                    overlay.ver_lbl.cget("text"),
                    overlay.busy_lbl.cget("text"),
                ]
                used = sum(f.measure(p) for p in parts if p)
                assert used <= avail - 2 * overlay.px(co.UI_SPACE_LG) + overlay.px(4)

        _assert_fits()

        # Turning busy on ("thinking…") must immediately re-fit the statusline within budget.
        overlay._set_busy(True)
        assert overlay.busy_lbl.cget("text") == "thinking…"
        _assert_fits()
    finally:
        overlay._set_busy(False)
        overlay.root.geometry(before)


# ── an error during the first turn after Transfer context ────────────────────

def _transferred(ov):
    ov.auto_shot = False
    _send_and_reply(ov, "Q1", "A1")
    assert ov.switch_provider("agy", mode="transfer") is True
    _type(ov, "Q2")
    ov._send_or_stop()


def test_a_reply_cut_off_by_an_error_keeps_its_question(overlay):
    _transferred(overlay)
    overlay._handle("delta", "partial reply")
    overlay._handle("error", "AGY stopped unexpectedly")
    overlay._handle("turn_done", None)
    assert [m["text"] for m in overlay._chat_history] == ["Q1", "A1", "Q2", "partial reply"]
    assert overlay._handoff_pending is False


def test_an_error_before_any_reply_sends_the_context_again(overlay):
    _transferred(overlay)
    overlay._handle("error", "AGY couldn't start")
    overlay._handle("turn_done", None)
    assert [m["text"] for m in overlay._chat_history] == ["Q1", "A1"]
    assert overlay._handoff_pending is True


def test_a_skipped_attachment_does_not_send_the_context_twice(overlay):
    _transferred(overlay)
    overlay._handle("error", "Not sent:\n  huge.png")       # the message itself went out
    overlay._handle("delta", "A2")
    overlay._handle("result", {"is_error": False, "subtype": "success"})
    overlay._handle("turn_done", None)
    assert [m["text"] for m in overlay._chat_history] == ["Q1", "A1", "Q2", "A2"]
    assert overlay._handoff_pending is False


def test_narrow_titlebar_hides_the_title_even_before_the_first_show(overlay, monkeypatch):
    monkeypatch.setattr(overlay.titlebar, "winfo_width", lambda: overlay.px(340))
    overlay._last_switch_tight = None
    try:
        overlay._on_titlebar_configure()
        assert overlay.title_lbl.winfo_manager() == ""
    finally:
        monkeypatch.undo()
        overlay._sync_title_lbl_visibility(overlay.px(440))
        overlay._last_switch_tight = None
    assert overlay.title_lbl.winfo_manager() == "pack"


def test_the_wheel_scrolls_a_clipped_settings_panel_from_any_row(overlay, monkeypatch):
    monkeypatch.setattr(overlay.root, "winfo_height", lambda: overlay.px(co.UI_WIN_MIN[1]))
    overlay._gear_menu()
    under = [overlay._settings_panel]
    for w in under:
        under.extend(w.winfo_children())
    assert len(under) > 30 and all(w.bind("<MouseWheel>") for w in under)
