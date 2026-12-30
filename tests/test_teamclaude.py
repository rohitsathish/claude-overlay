"""Automatic routing through a local TeamClaude gateway (teamclaude.py) and its wiring into
the Claude worker, the auth gate, the allowance poll and the Codex worker.

A real HTTP server on an ephemeral loopback port plays TeamClaude's /teamclaude/status, so
the probe's own urllib path is what runs. conftest.py turns routing off for the rest of the
suite; every test here turns it back on and points it at this fake."""
import asyncio
import http.server
import json
import os
import queue
import sys
import threading
import time

import pytest

import authstate
import teamclaude
import usage


ROUTING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_OAUTH_TOKEN",
               "CLAUDE_CODE_GATEWAY_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
               "CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN")


def acct(name, provider="anthropic", disabled=False, u5=None, u7=None, r5=None, r7=None):
    a = {"name": name, "disabled": disabled,
         "quota": {"unified5h": u5, "unified7d": u7, "unified5hReset": r5, "unified7dReset": r7}}
    if provider is not None:
        a["provider"] = provider
    return a


def status(*accounts, **extra):
    d = {"server": {"version": "1.1.34", "port": 3456}, "accounts": list(accounts)}
    d.update(extra)
    return d


class FakeTeamClaude:
    """/teamclaude/status from whatever `self.body` holds; counts the hits."""

    def __init__(self):
        self.body = status(acct("a@x", "anthropic"), acct("c@x", "codex"))
        self.hits = 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                fake.hits += 1
                if self.path != "/teamclaude/status":
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = (fake.body if isinstance(fake.body, (bytes, str))
                       else json.dumps(fake.body))
                raw = raw.encode() if isinstance(raw, str) else raw
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def tc(monkeypatch):
    for name in ROUTING_ENV:
        monkeypatch.delenv(name, raising=False)
    fake = FakeTeamClaude()
    monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "1")
    monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", fake.url + "/")   # trailing / stripped
    teamclaude.reset_cache()
    yield fake
    fake.close()
    teamclaude.reset_cache()


def _dead_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── settings ────────────────────────────────────────────────────────────────────

class TestSettings:
    def test_url_default_and_trailing_slash(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", raising=False)
        monkeypatch.setattr(teamclaude, "_config_value", lambda n, d: d)
        assert teamclaude.base_url() == "http://127.0.0.1:3456"
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://host:9/// ")
        assert teamclaude.base_url() == "http://host:9"

    def test_token_default_and_override(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN", raising=False)
        assert teamclaude.token() == "teamclaude-loopback"
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN", "sekrit")
        assert teamclaude.token() == "sekrit"

    @pytest.mark.parametrize("v", ["0", "false", "OFF", "no"])
    def test_opt_out_values(self, monkeypatch, v):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", v)
        assert teamclaude.enabled() is False
        assert teamclaude.explicitly_enabled() is False

    def test_unset_env_falls_back_to_config(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_OVERLAY_TEAMCLAUDE", raising=False)
        monkeypatch.setattr(teamclaude, "_config_value", lambda n, d: False if n == "TEAMCLAUDE" else d)
        assert teamclaude.enabled() is False
        monkeypatch.setattr(teamclaude, "_config_value", lambda n, d: d)
        assert teamclaude.enabled() is True
        assert teamclaude.explicitly_enabled() is False     # on by default, not explicitly

    def test_config_keys_exist(self):
        import config
        assert config._USER_CONFIG_KEYS["TEAMCLAUDE"] is config._v_bool
        assert config._ENV_BEATS_JSON["TEAMCLAUDE"] == "CLAUDE_OVERLAY_TEAMCLAUDE"
        assert config._ENV_BEATS_JSON["TEAMCLAUDE_URL"] == "CLAUDE_OVERLAY_TEAMCLAUDE_URL"


# ── probe_status ────────────────────────────────────────────────────────────────

class TestProbe:
    def test_valid_status(self, tc):
        d = teamclaude.probe_status()
        assert d["server"]["port"] == 3456 and len(d["accounts"]) == 2

    def test_hit_is_cached_and_force_reprobes(self, tc):
        teamclaude.probe_status()
        teamclaude.probe_status()
        assert tc.hits == 1
        teamclaude.probe_status(force=True)
        assert tc.hits == 2

    @pytest.mark.parametrize("body", [
        "not json", json.dumps([1, 2]), json.dumps({"accounts": []}),
        json.dumps({"server": {}, "accounts": {}}), json.dumps({"server": "x", "accounts": []}),
    ])
    def test_not_teamclaude_is_none(self, tc, body):
        tc.body = body
        assert teamclaude.probe_status() is None

    def test_unreachable_is_none_and_fast(self, tc, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://127.0.0.1:%d" % _dead_port())
        t = time.monotonic()
        assert teamclaude.probe_status() is None
        assert time.monotonic() - t < 2.0

    def test_opted_out_never_asks(self, tc, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "0")
        assert teamclaude.probe_status(force=True) is None
        assert teamclaude.claude_route() is None and teamclaude.codex_route() is None
        assert tc.hits == 0

    def test_miss_is_cached_briefly_then_picked_up(self, tc, monkeypatch):
        tc.body = "down"
        assert teamclaude.probe_status() is None
        tc.body = status(acct("a@x"))
        assert teamclaude.probe_status() is None            # the miss is still cached
        monkeypatch.setattr(teamclaude, "_MISS_TTL", 0.0)
        assert teamclaude.probe_status() is not None        # TeamClaude "came up"

    def test_changed_url_is_not_served_from_cache(self, tc, monkeypatch):
        assert teamclaude.probe_status() is not None
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://127.0.0.1:%d" % _dead_port())
        assert teamclaude.probe_status() is None


# ── claude_route ────────────────────────────────────────────────────────────────

class TestClaudeRoute:
    def test_enabled_anthropic_account(self, tc):
        assert teamclaude.claude_route() == {"base_url": tc.url, "auth_token": "teamclaude-loopback"}

    def test_missing_provider_defaults_to_anthropic(self, tc):
        tc.body = status(acct("a@x", provider=None))
        assert teamclaude.claude_route() is not None

    def test_all_disabled_or_codex_only_is_none(self, tc):
        tc.body = status(acct("a@x", disabled=True), acct("c@x", "codex"))
        assert teamclaude.claude_route() is None

    def test_no_accounts_is_none(self, tc):
        tc.body = status()
        assert teamclaude.claude_route() is None

    def test_token_override(self, tc, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_TOKEN", "proxy-key")
        assert teamclaude.claude_route()["auth_token"] == "proxy-key"

    @pytest.mark.parametrize("name,val", [
        ("ANTHROPIC_API_KEY", "sk-ant-x"),
        ("ANTHROPIC_BEDROCK_BASE_URL", "https://bedrock"),
        ("ANTHROPIC_VERTEX_BASE_URL", "https://vertex"),
        ("CLAUDE_CODE_GATEWAY_URL", "https://gateway"),
        ("ANTHROPIC_BASE_URL", "https://my-gateway.example"),
        ("CLAUDE_CODE_USE_BEDROCK", "1"),
        ("ANTHROPIC_AUTH_TOKEN", "pre-minted"),
    ])
    def test_user_backend_wins(self, tc, monkeypatch, name, val):
        monkeypatch.setenv(name, val)
        assert teamclaude.claude_route() is None

    def test_base_url_already_pointing_at_teamclaude_keeps_user_token(self, tc, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", tc.url.replace("127.0.0.1", "localhost") + "/")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "mine")
        assert teamclaude.claude_route() == {"base_url": tc.url, "auth_token": "mine"}

    def test_force_reprobes(self, tc):
        tc.body = status(acct("a@x", disabled=True))
        assert teamclaude.claude_route() is None
        tc.body = status(acct("a@x"))
        assert teamclaude.claude_route() is None             # cached
        assert teamclaude.claude_route(force=True) is not None

    def test_claude_env_blanks_competing_credentials(self):
        env = teamclaude.claude_env({"base_url": "http://g", "auth_token": "t"})
        assert env == {"ANTHROPIC_BASE_URL": "http://g", "ANTHROPIC_AUTH_TOKEN": "t",
                       "ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": ""}
        assert teamclaude.claude_env(None) == {}


# ── codex_route ─────────────────────────────────────────────────────────────────

class TestCodexRoute:
    def test_enabled_codex_account_exact_args(self, tc):
        r = teamclaude.codex_route()
        assert r["base_url"] == tc.url
        assert r["config_args"] == [
            "-c", 'model_provider="teamclaude"',
            "-c", 'model_providers.teamclaude.name="teamclaude"',
            "-c", f'model_providers.teamclaude.base_url="{tc.url}/backend-api/codex"',
            "-c", 'model_providers.teamclaude.wire_api="responses"',
            "-c", "model_providers.teamclaude.supports_standalone_web_search=true",
            "-c", "model_providers.teamclaude.requires_openai_auth=false",
            "-c", "model_providers.teamclaude.stream_idle_timeout_ms=1620000",
        ]

    def test_hold_seconds_sets_idle_timeout(self, tc):
        tc.body = status(acct("c@x", "codex"), holdSeconds=1000)
        assert r"stream_idle_timeout_ms=1120000" in teamclaude.codex_route()["config_args"][-1]
        tc.body = status(acct("c@x", "codex"), holdSeconds=5)
        teamclaude.reset_cache()
        assert teamclaude.codex_route()["config_args"][-1].endswith("=300000")

    def test_disabled_or_anthropic_only_is_none(self, tc):
        tc.body = status(acct("c@x", "codex", disabled=True), acct("a@x"))
        assert teamclaude.codex_route() is None

    def test_missing_provider_is_not_codex(self, tc):
        tc.body = status(acct("a@x", provider=None))
        assert teamclaude.codex_route() is None

    @pytest.mark.parametrize("name", ["OPENAI_API_KEY", "OPENAI_BASE_URL"])
    def test_user_backend_wins(self, tc, monkeypatch, name):
        monkeypatch.setenv(name, "x")
        assert teamclaude.codex_route() is None


# ── quota_for ───────────────────────────────────────────────────────────────────

class TestQuota:
    def test_active_account_and_units(self, tc):
        tc.body = status(
            acct("idle@x", u5=0.9, u7=0.9, r5=1, r7=1),
            acct("live@x", u5=0.06, u7=0.37, r5=1797399000000, r7=1797465600000),
            acct("c@x", "codex", u5=0.62, u7=0.41, r5=1797410374000, r7=1797942588000),
            currentAccounts={"anthropic": "live@x", "codex": "c@x"})
        assert teamclaude.quota_for("anthropic") == {"windows": {
            "five_hour": {"utilization": 0.06, "resets_at": 1797399000.0},
            "seven_day": {"utilization": 0.37, "resets_at": 1797465600.0}}}
        q = teamclaude.quota_for("codex")["windows"]
        assert q["five_hour"] == {"utilization": 0.62, "resets_at": 1797410374.0}

    def test_disabled_current_account_is_skipped(self, tc):
        tc.body = status(acct("off@x", disabled=True, u5=0.9),
                         acct("on@x", u5=0.2),
                         currentAccounts={"anthropic": "off@x"})
        assert teamclaude.quota_for("anthropic")["windows"]["five_hour"]["utilization"] == 0.2

    def test_no_numbers_is_none(self, tc):
        tc.body = status(acct("a@x"))
        assert teamclaude.quota_for("anthropic") is None
        assert teamclaude.quota_for("codex") is None

    def test_unreachable_is_none(self, tc, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://127.0.0.1:%d" % _dead_port())
        assert teamclaude.quota_for("anthropic") is None


# ── worker._make_options / _auth_recycle ───────────────────────────────────────

class TestClaudeWorker:
    def test_make_options_routes_through_teamclaude(self, tc):
        from worker import ClaudeWorker
        w = ClaudeWorker(queue.Queue())
        opts = w._make_options()
        assert opts.env["ANTHROPIC_BASE_URL"] == tc.url
        assert opts.env["ANTHROPIC_AUTH_TOKEN"] == "teamclaude-loopback"
        assert opts.env["ANTHROPIC_API_KEY"] == "" and opts.env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
        assert w._tc_route == {"base_url": tc.url, "auth_token": "teamclaude-loopback"}

    def test_sdk_env_beats_inherited_credentials(self, tc, monkeypatch):
        # The SDK layers options.env over os.environ; the spawned CLI must see the gateway
        # token and no inherited OAuth token, whatever the parent process carried.
        from claude_agent_sdk._internal.transport import subprocess_cli as sc
        import inspect
        src = inspect.getsource(sc)
        assert "**inherited_env" in src and "**self._options.env" in src
        assert src.index("**inherited_env") < src.index("**self._options.env")

    def test_make_options_direct_when_teamclaude_is_down(self, tc, monkeypatch):
        from worker import ClaudeWorker
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://127.0.0.1:%d" % _dead_port())
        opts = ClaudeWorker(queue.Queue())._make_options()
        assert not (opts.env or {}).get("ANTHROPIC_BASE_URL")

    def test_make_options_direct_when_opted_out(self, tc, monkeypatch):
        from worker import ClaudeWorker
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "0")
        opts = ClaudeWorker(queue.Queue())._make_options()
        assert not (opts.env or {}).get("ANTHROPIC_BASE_URL")
        assert tc.hits == 0

    def test_auth_error_reprobes_and_reconnects_through_teamclaude(self, tc):
        from worker import ClaudeWorker
        w = ClaudeWorker(queue.Queue())
        w._client = object()
        tc.body = "down"
        assert teamclaude.claude_route() is None          # a cached miss from before
        tc.body = status(acct("a@x"))                     # ... then TeamClaude came up
        w._auth_error_seen = True
        seen = {}

        async def fake_reconnect(note=None):
            seen["note"] = note
            seen["env"] = w._make_options().env
        w._reconnect = fake_reconnect
        asyncio.run(w._auth_recycle())
        assert "TeamClaude" in seen["note"]
        assert seen["env"]["ANTHROPIC_BASE_URL"] == tc.url


# ── authstate ───────────────────────────────────────────────────────────────────

class TestAuthstate:
    @pytest.fixture
    def cfgdir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        return tmp_path

    def test_alt_auth_when_routed(self, tc, cfgdir):
        assert authstate.alt_auth_configured() is True

    def test_no_alt_auth_when_teamclaude_has_no_claude_account(self, tc, cfgdir):
        tc.body = status(acct("c@x", "codex"))
        assert authstate.alt_auth_configured() is False

    def test_dead_login_does_not_gate_when_routed(self, tc, cfgdir):
        (cfgdir / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"refreshToken": "", "accessToken": "", "expiresAt": 0}}))
        assert authstate.dead_reason() is None
        tc.body = status()
        teamclaude.reset_cache()
        assert authstate.dead_reason() is not None

    def test_live_login_never_probes(self, tc, cfgdir):
        (cfgdir / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"refreshToken": "rt", "accessToken": "at"}}))
        assert authstate.dead_reason() is None
        assert tc.hits == 0

    @pytest.mark.parametrize("text", [
        "API Error: 403 Your organization has disabled Claude subscription access for "
        "Claude Code · Use an Anthropic API key instead, or ask your admin to enable access",
        "organization has disabled Claude subscription access",
    ])
    def test_org_disabled_is_an_auth_error(self, text):
        assert authstate.is_auth_error_text(text)


# ── usage ───────────────────────────────────────────────────────────────────────

class TestUsage:
    def test_routed_poll_reads_teamclaude_not_oauth(self, tc, monkeypatch):
        tc.body = status(acct("a@x", u5=0.25, u7=0.5, r5=1800000000000, r7=1800500000000),
                         currentAccounts={"anthropic": "a@x"})
        monkeypatch.setattr(usage, "_fetch", lambda *a, **k: pytest.fail("OAuth endpoint asked"))
        monkeypatch.setattr(usage, "_access_token", lambda: "at")
        assert usage.poll_once() == {"windows": {
            "five_hour": {"utilization": 0.25, "resets_at": 1800000000.0},
            "seven_day": {"utilization": 0.5, "resets_at": 1800500000.0}}}

    def test_routed_without_numbers_is_none_not_oauth(self, tc, monkeypatch):
        tc.body = status(acct("a@x"))
        monkeypatch.setattr(usage, "_fetch", lambda *a, **k: pytest.fail("OAuth endpoint asked"))
        monkeypatch.setattr(usage, "_access_token", lambda: "at")
        assert usage.poll_once() is None

    def test_not_routed_uses_oauth(self, tc, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "0")
        monkeypatch.setattr(usage, "_access_token", lambda: "at")
        monkeypatch.setattr(usage, "_fetch", lambda tok, **k: {"five_hour": {"utilization": 10.0}})
        assert usage.poll_once()["windows"]["five_hour"]["utilization"] == 0.1


# ── modelresolve ────────────────────────────────────────────────────────────────

class TestModelResolve:
    def test_probe_env_routes_and_strips_credentials(self, tc, monkeypatch):
        import modelresolve
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "org-token")
        env = modelresolve._cli_env()
        assert env["ANTHROPIC_BASE_URL"] == tc.url
        assert env["ANTHROPIC_AUTH_TOKEN"] == "teamclaude-loopback"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env

    def test_probe_env_inherits_when_not_routed(self, tc, monkeypatch):
        import modelresolve
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "0")
        assert modelresolve._cli_env() is None


# ── codexworker ─────────────────────────────────────────────────────────────────

FAKE = os.path.join(os.path.dirname(__file__), "fake_codex_appserver.py")


@pytest.fixture
def codex(tc, tmp_path, monkeypatch):
    import codexworker as cw
    log = tmp_path / "requests.jsonl"
    monkeypatch.setenv("CLAUDE_OVERLAY_CODEX_CMD", json.dumps([sys.executable, FAKE]))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_POLICY", "open")
    monkeypatch.setenv("FAKE_CODEX_WS", "ok")
    monkeypatch.setattr(cw, "_PROBE_FILE", tmp_path / "probe.json")
    workers = []

    class H:
        def start(self):
            self.q = queue.Queue()
            self.w = cw.CodexWorker(self.q, permission_mode="bypassPermissions", effort="low")
            workers.append(self.w)
            self.w.start()
            self.seen = []
            self.wait("ready")
            return self.w

        def wait(self, kind, timeout=15, pred=None):
            for k, p in self.seen:
                if k == kind and (pred is None or pred(p)):
                    return p
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    k, p = self.q.get(timeout=0.2)
                except queue.Empty:
                    continue
                self.seen.append((k, p))
                if k == kind and (pred is None or pred(p)):
                    return p
            raise AssertionError(f"no {kind!r} within {timeout}s; saw {[k for k, _ in self.seen]}")

        def argv(self):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if log.exists():
                    for line in log.read_text("utf-8").splitlines():
                        e = json.loads(line)
                        if "argv" in e:
                            return e["argv"]
                time.sleep(0.05)
            raise AssertionError("fake app-server never logged its argv")

    yield H()
    for w in workers:
        w.shutdown()
        w.join(5)


class TestCodexWorker:
    def test_config_args_follow_app_server(self, codex, tc):
        codex.start()
        argv = codex.argv()
        i = argv.index("app-server")
        assert argv[i + 1:] == teamclaude.codex_route()["config_args"]
        assert codex.w._tc_route["base_url"] == tc.url

    def test_fake_server_is_not_routed_unless_explicit(self, codex, monkeypatch):
        import codexworker as cw
        monkeypatch.delenv("CLAUDE_OVERLAY_TEAMCLAUDE", raising=False)   # on by default...
        assert cw._teamclaude_route() is None                            # ...but not for a fake
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "1")
        assert cw._teamclaude_route() is not None

    def test_teamclaude_down_starts_direct(self, codex, monkeypatch):
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE_URL", "http://127.0.0.1:%d" % _dead_port())
        codex.start()
        assert codex.argv()[-1] == "app-server"
        assert codex.w._tc_route is None
        assert codex.wait("codex_quota")["windows"]["five_hour"]["utilization"] == 0.4

    def test_failed_rate_limits_fall_back_to_teamclaude(self, codex, tc, monkeypatch):
        monkeypatch.setenv("FAKE_CODEX_RL_FAIL", "1")
        tc.body = status(acct("c@x", "codex", u5=0.62, u7=0.41,
                              r5=1797410374000, r7=1797942588000),
                         currentAccounts={"codex": "c@x"})
        codex.start()
        q = codex.wait("codex_quota")
        assert q["windows"]["five_hour"] == {"utilization": 0.62, "resets_at": 1797410374.0}
        assert q["windows"]["seven_day"]["utilization"] == pytest.approx(0.41)

    def test_failed_rate_limits_without_route_stay_empty(self, codex, monkeypatch):
        import codexworker as cw
        monkeypatch.setenv("FAKE_CODEX_RL_FAIL", "1")
        monkeypatch.setenv("CLAUDE_OVERLAY_TEAMCLAUDE", "0")
        w = codex.start()
        time.sleep(1.0)
        assert not any(k == "codex_quota" for k, _ in codex.seen) \
            and all(k != "codex_quota" for k, _ in list(_drain(codex.q)))
        assert w._tc_route is None


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


# ── edge cases (from the review pass) ───────────────────────────────────────────

def test_quota_legacy_current_account_zero_and_bool(tc):
    # No currentAccounts: the older single currentAccount names the Claude account. A 0.0
    # reading is a reading, and a bool where a number belongs is not.
    other = acct("other@x", u5=0.9, u7=0.8)
    legacy = acct("legacy@x", u5=0.0, r5=1797399000000)
    legacy["quota"]["unified7d"] = True
    tc.body = status(other, legacy, currentAccount="legacy@x")
    assert teamclaude.quota_for("anthropic") == {"windows": {
        "five_hour": {"utilization": 0.0, "resets_at": 1797399000.0}}}


def test_codex_idle_timeout_ignores_bool_hold_seconds(tc):
    tc.body = status(acct("c@x", "codex"), holdSeconds=False)
    tc.body["server"]["holdSeconds"] = True
    assert teamclaude.codex_route()["config_args"][-1] == (
        f"model_providers.teamclaude.stream_idle_timeout_ms={teamclaude.DEFAULT_CODEX_IDLE_MS}")
