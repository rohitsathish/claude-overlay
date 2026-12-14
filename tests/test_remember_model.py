"""The model picked from the statusline menu is remembered across launches, per agent.

Before, only the ⚡ effort was remembered: a model picked from the menu lasted until the
overlay quit, and every launch went back to the configured MODEL / CODEX_MODEL. These pin
that the pick is saved, that a relaunch (and a switch back to that agent) re-applies it,
and that a stale or hand-edited value never reaches the CLI.
"""
import json

import pytest

import claude_overlay as co


def _state(tmp_path, monkeypatch, **state):
    p = tmp_path / "state.json"
    p.write_text(json.dumps(state), "utf-8")
    monkeypatch.setattr(co, "STATE_FILE", p)
    return p


class TestStartupModel:
    def test_nothing_remembered_means_the_configured_model(self, tmp_path, monkeypatch):
        monkeypatch.setattr(co, "STATE_FILE", tmp_path / "absent.json")
        assert co._startup_model("claude") is None
        assert co._startup_model("codex") is None

    def test_a_claude_pick_the_menu_offers_is_honoured(self, tmp_path, monkeypatch):
        _state(tmp_path, monkeypatch, model="sonnet")
        assert co._startup_model("claude") == "sonnet"

    def test_a_claude_value_the_menu_no_longer_offers_is_ignored(self, tmp_path, monkeypatch):
        _state(tmp_path, monkeypatch, model="claude-retired-1")
        assert co._startup_model("claude") is None

    def test_each_agent_keeps_its_own_pick(self, tmp_path, monkeypatch):
        _state(tmp_path, monkeypatch, model="haiku", codex_model="gpt-6.1-terra")
        assert co._startup_model("claude") == "haiku"
        assert co._startup_model("codex") == "gpt-6.1-terra"

    @pytest.mark.parametrize("bad", ["", "a b", "--model=x", 42, "x" * 101])
    def test_implausible_codex_values_are_ignored(self, tmp_path, monkeypatch, bad):
        _state(tmp_path, monkeypatch, codex_model=bad)
        assert co._startup_model("codex") is None


def test_a_menu_pick_is_saved_for_the_next_launch(overlay, tmp_path, monkeypatch):
    p = _state(tmp_path, monkeypatch)
    busy, chosen = overlay.busy, overlay._chosen_model
    overlay.busy = False
    overlay.worker.calls.clear()
    try:
        overlay._switch_model("sonnet")
        key = co._model_state_key(overlay.provider)
        assert json.loads(p.read_text("utf-8"))[key] == "sonnet"
        assert ("set_model", ("sonnet",)) in overlay.worker.calls
    finally:
        overlay.busy, overlay._chosen_model = busy, chosen


@pytest.fixture
def codex(overlay, tmp_path, monkeypatch):
    overlay.switch_provider("codex", force=True)
    overlay.worker.calls.clear()
    yield overlay
    overlay._pending_model = None
    overlay.switch_provider("claude", force=True)


def test_a_remembered_codex_pick_waits_for_the_model_list(codex, tmp_path, monkeypatch):
    _state(tmp_path, monkeypatch, codex_model="gpt-terra")
    codex._chosen_model = co._startup_model("codex")
    codex._apply_remembered_model()
    assert not [c for c in codex.worker.calls if c[0] == "set_model"]
    codex._handle("codex_models", [{"id": "gpt-terra", "label": "Terra", "efforts": ["medium"]}])
    assert ("set_model", ("gpt-terra",)) in codex.worker.calls
    assert codex._chosen_model == "gpt-terra"


def test_a_codex_pick_no_longer_offered_is_forgotten(codex, tmp_path, monkeypatch):
    p = _state(tmp_path, monkeypatch, codex_model="gpt-retired")
    codex._chosen_model = co._startup_model("codex")
    codex._apply_remembered_model()
    codex._handle("codex_models", [{"id": "gpt-terra", "label": "Terra", "efforts": ["medium"]}])
    assert not [c for c in codex.worker.calls if c[0] == "set_model"]
    assert json.loads(p.read_text("utf-8"))["codex_model"] is None
    assert co._startup_model("codex") is None
