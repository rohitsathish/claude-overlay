# -*- coding: utf-8 -*-
"""One overlay per user session: a second launch asks the running copy to come forward
and exits instead of opening a second window.

Windows only. Two kernel objects, both in the session's Local\\ namespace (so another
user on the same machine has their own):

  * a named MUTEX the first copy owns for its whole life. The kernel releases it when
    the owner dies, however it dies, so a crash can never leave a stale lock that blocks
    the next launch (a lock FILE can).
  * a named auto-reset EVENT a later launch sets to say "show yourself". It is created
    at claim time, before the UI exists, so a launch that arrives while the first copy is
    still starting is not lost: the event stays set until the listener gets to it.

macOS keeps today's behaviour (no guard). Anything that fails here lets the launch run:
a second window is a nuisance, an overlay that won't start is a bug.

Stdlib only, and importable anywhere, so the decision logic is testable with a fake api."""

import os
import sys
import threading

HANDOFF_ENV = "CLAUDE_OVERLAY_HANDOFF"   # set by relaunch_overlay: the old copy is quitting
HANDOFF_WAIT_MS = 20000                  # how long a restarted copy waits for it to finish


class _Win32Api:
    """The four kernel calls the guard needs. Handles live as long as the process."""

    ERROR_ALREADY_EXISTS = 183
    WAIT_OBJECT_0, WAIT_ABANDONED = 0x0, 0x80
    INFINITE = 0xFFFFFFFF

    def __init__(self):
        import ctypes
        import ctypes.wintypes as wt
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = wt.HANDLE
        k.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        k.CreateEventW.restype = wt.HANDLE
        k.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
        k.SetEvent.argtypes = [wt.HANDLE]
        k.WaitForSingleObject.restype = wt.DWORD
        k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        self._k, self._ctypes = k, ctypes
        tag = "".join(c for c in (os.environ.get("USERNAME") or "user") if c.isalnum())
        self._mutex_name = f"Local\\ClaudeOverlay-{tag}"
        self._event_name = f"Local\\ClaudeOverlay-{tag}-show"
        self._mutex = self._event = None

    def claim(self, wait_ms=0):
        """True when this process now owns the mutex. Owning it initially is atomic with
        creating it; when it already exists, wait up to wait_ms for the owner to exit (an
        ABANDONED wait still hands us ownership)."""
        k = self._k
        self._event = k.CreateEventW(None, False, False, self._event_name)
        if not self._event:     # no way to be summoned: owning the lock would strand later
            raise OSError(self._ctypes.get_last_error(), "CreateEventW failed")   # launches
        self._ctypes.set_last_error(0)     # a new mutex need not clear it
        self._mutex = k.CreateMutexW(None, True, self._mutex_name)
        if not self._mutex:
            raise OSError(self._ctypes.get_last_error(), "CreateMutexW failed")
        if self._ctypes.get_last_error() != self.ERROR_ALREADY_EXISTS:
            return True
        if wait_ms <= 0:
            return False
        r = k.WaitForSingleObject(self._mutex, wait_ms)
        return r in (self.WAIT_OBJECT_0, self.WAIT_ABANDONED)

    def signal(self):
        if self._event:
            self._k.SetEvent(self._event)

    def wait_signal(self):
        """Block until a later launch signals. Returns False if waiting is impossible."""
        if not self._event:
            return False
        return self._k.WaitForSingleObject(self._event, self.INFINITE) == self.WAIT_OBJECT_0


class SingleInstance:
    """claim() once at startup; if it returns False, signal_running() and exit. Otherwise
    listen(callback) once the UI can take the request."""

    def __init__(self, api=None, enabled=True, environ=None):
        self._environ = os.environ if environ is None else environ
        self._api = api
        if self._api is None and enabled and sys.platform == "win32":
            try:
                self._api = _Win32Api()
            except Exception:
                self._api = None

    def claim(self):
        """Is this launch the one that should run? Never raises."""
        if self._api is None:
            return True
        # A restart after an update: the old copy still holds the mutex while it quits, so
        # wait for it rather than signalling it and leaving nobody running. Consumed here,
        # so the agent this copy spawns doesn't inherit it.
        handoff = bool(self._environ.pop(HANDOFF_ENV, ""))
        try:
            return bool(self._api.claim(HANDOFF_WAIT_MS if handoff else 0))
        except Exception:
            return True     # can't tell: run rather than refuse to start

    def signal_running(self):
        try:
            if self._api is not None:
                self._api.signal()
        except Exception:
            pass

    def listen(self, on_show):
        """Call on_show() (on a daemon thread: it should only set a flag) each time a later
        launch asks the running copy to come forward."""
        if self._api is None:
            return

        def loop():
            try:
                while self._api.wait_signal():
                    try:
                        on_show()
                    except Exception:
                        pass
            except Exception:
                pass

        threading.Thread(target=loop, name="single-instance", daemon=True).start()
