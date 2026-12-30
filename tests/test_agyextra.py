"""agyextra: this fork's additions to AGY mode, and their hooks in agyworker."""
import json
import queue
import sys

import pytest

import agyextra
import agyworker as aw

USAGE = json.dumps({"command": {"data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.9, "reset_time": None}]},
    {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.0, "reset_time": None}]}]}}})


def _worker(model):
    w = aw.AgyWorker(queue.Queue())
    w._model = model
    return w


def _events(w, kind):
    return [p for k, p in list(w.ui.queue) if k == kind]


def test_the_allowance_is_the_one_the_model_in_use_draws_on():
    # A spent Claude/GPT allowance must not read as "limit reached" while a Gemini model runs.
    w = _worker("gemini-helium")
    w._bg_done(None, "quota", (0, USAGE, ""))
    q = _events(w, "agy_quota")[-1]
    assert q["status"] is None and round(q["windows"]["seven_day"]["utilization"], 2) == 0.1
    assert set(q["pools"]) == {"gemini", "claude_gpt"}


def test_two_groups_in_one_pool_keep_the_reading_furthest_along():
    group = lambda name, left: {"name": name, "buckets": [
        {"window": "weekly", "remaining_fraction": left, "reset_time": None}]}
    pools = agyextra.usage_pools(json.dumps({"command": {"data": {"groups": [
        group("Gemini Pro", 0.05), group("Gemini Flash", 0.80),
        group("Claude", 0.0), group("GPT", 0.90)]}}}), aw._parse_usage)
    assert round(pools["gemini"]["seven_day"]["utilization"], 2) == 0.95
    assert pools["claude_gpt"]["seven_day"]["utilization"] == 1.0


def test_changing_the_model_changes_the_allowance_shown():
    w = _worker("gemini-helium")
    w._bg_done(None, "quota", (0, USAGE, ""))
    w._step(("set_model", "claude-opus-5-5"))
    assert _events(w, "agy_quota")[-1]["status"] == "rejected"


@pytest.mark.parametrize("bad", ["", "not json", "[]", '{"command": {"data": {"groups": 3}}}'])
def test_unreadable_usage_shows_nothing(bad):
    w = _worker("gemini-helium")
    w._bg_done(None, "quota", (0, bad, ""))
    assert _events(w, "agy_quota") == []


def test_known_models_falls_back_when_nothing_usable_is_saved(monkeypatch, tmp_path):
    f = tmp_path / "models.json"
    monkeypatch.setattr(agyextra, "_CACHE", f)
    builtin = agyextra.known_models()
    assert "gemini-helium" in [m["id"] for m in builtin]
    # the shape the fork's first AGY worker saved: one entry per model AND level
    for old in ('{"models": [{"id": "gemini-helium-low", "label": "x", "effort": "low"}]}',
                "{broken", '{"models": 3}'):
        f.write_text(old, "utf-8")
        assert agyextra.known_models() == builtin


def test_the_list_agy_reports_is_kept_for_the_next_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(agyextra, "_CACHE", tmp_path / "sub" / "models.json")
    w = _worker(None)
    w._adopt_config([{"id": "model", "currentValue": "gem-a",
                      "options": [{"value": "gem-a", "name": "Gem A"}]}])
    assert [(m["id"], m["label"]) for m in agyextra.known_models()] == [("gem-a", "Gem A")]


@pytest.mark.skipif(sys.platform != "win32", reason="WinGet is Windows-only")
def test_a_winget_install_is_found_without_path(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_OVERLAY_AGY_CMD", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(aw.shutil, "which", lambda *a, **k: None)
    assert aw.agy_command() is None
    exe = tmp_path / "Microsoft/WinGet/Packages/Google.AntigravityCLI_x_8wekyb/agy.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert aw.agy_command() == [str(exe)]
