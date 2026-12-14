"""The single-instance guard's decisions (singleinstance.SingleInstance), driven through a
fake kernel api, plus one round trip through the real Win32 objects on Windows.

What it must get right: the first launch runs; a second one signals and steps aside; a
restart after an update WAITS for the copy that is quitting instead of signalling it and
leaving nobody running; and any failure lets the launch run rather than block it."""
import sys
import threading
import uuid

import pytest

import singleinstance as si


class FakeApi:
    def __init__(self, first=True, claim_error=None, signals=0):
        self.first, self.claim_error = first, claim_error
        self.claims, self.signals_sent = [], 0
        self._pending = signals

    def claim(self, wait_ms=0):
        self.claims.append(wait_ms)
        if self.claim_error:
            raise self.claim_error
        return self.first

    def signal(self):
        self.signals_sent += 1

    def wait_signal(self):
        if self._pending:
            self._pending -= 1
            return True
        return False


def test_first_launch_runs():
    api = FakeApi(first=True)
    assert si.SingleInstance(api=api, environ={}).claim() is True
    assert api.claims == [0]                  # no waiting on an ordinary launch


def test_second_launch_steps_aside_and_signals():
    api = FakeApi(first=False)
    guard = si.SingleInstance(api=api, environ={})
    assert guard.claim() is False
    guard.signal_running()
    assert api.signals_sent == 1


def test_restart_handoff_waits_for_the_old_copy_and_consumes_the_flag():
    env = {si.HANDOFF_ENV: "1"}
    api = FakeApi(first=True)
    assert si.SingleInstance(api=api, environ=env).claim() is True
    assert api.claims == [si.HANDOFF_WAIT_MS]
    assert si.HANDOFF_ENV not in env          # the agent this copy spawns must not inherit it


def test_an_api_failure_lets_the_launch_run():
    api = FakeApi(claim_error=OSError("no mutex"))
    assert si.SingleInstance(api=api, environ={}).claim() is True


def test_disabled_or_off_windows_never_blocks():
    assert si.SingleInstance(enabled=False, environ={}).claim() is True
    if sys.platform != "win32":
        assert si.SingleInstance(environ={}).claim() is True   # macOS: no guard, as before


def test_signal_failure_is_swallowed():
    api = FakeApi(first=False)
    api.signal = lambda: (_ for _ in ()).throw(OSError("gone"))
    si.SingleInstance(api=api, environ={}).signal_running()   # must not raise


def test_listen_calls_back_once_per_signal():
    api = FakeApi(signals=2)
    seen, done = [], threading.Event()

    def on_show():
        seen.append(1)
        if len(seen) == 2:
            done.set()
    si.SingleInstance(api=api, environ={}).listen(on_show)
    assert done.wait(5)
    assert len(seen) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="real kernel objects are Windows-only")
def test_real_mutex_and_event_round_trip():
    tag = uuid.uuid4().hex                    # never collides with a running overlay
    first, second = si._Win32Api(), si._Win32Api()
    for api in (first, second):
        api._mutex_name = f"Local\\ClaudeOverlayTest-{tag}"
        api._event_name = f"Local\\ClaudeOverlayTest-{tag}-show"
    assert first.claim() is True
    assert second.claim() is False            # same name → already running
    second.signal()
    got = threading.Event()
    threading.Thread(target=lambda: first.wait_signal() and got.set(), daemon=True).start()
    assert got.wait(5)                        # the running copy hears the second launch


@pytest.mark.skipif(sys.platform != "win32", reason="real kernel objects are Windows-only")
def test_no_show_event_means_no_lock_and_the_launch_runs():
    # Owning the mutex without the event would strand every later launch: they would
    # signal nothing and exit. So a failed CreateEventW must fail open, before the mutex.
    api = si._Win32Api()
    api._k = type("K", (), {"CreateEventW": staticmethod(lambda *a: None),
                            "CreateMutexW": staticmethod(lambda *a: pytest.fail("mutex taken"))})()
    with pytest.raises(OSError):
        api.claim()
    assert si.SingleInstance(api=api, environ={}).claim() is True
