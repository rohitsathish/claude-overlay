"""winhotkey: the Windows global hotkey on RegisterHotKey, with the `keyboard` fallback.
user32 / kernel32 / keyboard are faked, so these run on every platform; one test at the end
drives the real API on Windows."""
import queue
import sys
import threading

import pytest

import winhotkey as wh


class FakeUser32:
    """Just enough of a thread message queue: PostThreadMessageW feeds GetMessageW."""

    def __init__(self, register_ok=True, vk_scan=-1):
        self.register_ok, self.vk_scan = register_ok, vk_scan
        self.queue = queue.Queue()
        self.calls = []

    def _log(self, name, *args):
        self.calls.append((name, threading.current_thread().name, args))

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    def PeekMessageW(self, *args):
        return 0

    def RegisterHotKey(self, hwnd, hotkey_id, mods, vk):
        self._log("register", hwnd, hotkey_id, mods, vk)
        return int(self.register_ok)

    def UnregisterHotKey(self, hwnd, hotkey_id):
        self._log("unregister", hwnd, hotkey_id)
        return 1

    def GetMessageW(self, ref, *args):
        message, wparam = self.queue.get(timeout=5)
        ref._obj.message, ref._obj.wParam = message, wparam
        return 0 if message == wh.WM_QUIT else 1

    def PostThreadMessageW(self, thread_id, message, wparam, lparam):
        self._log("post", thread_id, message)
        self.queue.put((message, wparam))
        return 1

    def VkKeyScanW(self, char):
        return self.vk_scan


class FakeKernel32:
    def GetCurrentThreadId(self):
        return 4321


class FakeKeyboard:
    def __init__(self, error=None):
        self.error, self.added, self.removed = error, [], []

    def add_hotkey(self, spec, callback):
        if self.error:
            raise self.error
        self.added.append((spec, callback))
        return "kb-handle"

    def remove_hotkey(self, handle):
        self.removed.append(handle)


def make(user32=None, keyboard=None, error_code=0):
    def load_keyboard():
        if keyboard is None:
            raise ImportError("no module named 'keyboard'")
        return keyboard
    return wh.HotKeys(user32=user32 or FakeUser32(), kernel32=FakeKernel32(),
                      last_error=lambda: error_code, load_keyboard=load_keyboard)


def hotkey_threads():
    return [t for t in threading.enumerate() if t.name == "global-hotkey"]


# ── parsing ─────────────────────────────────────────────────────────────────────────────
ALT, CTRL, SHIFT, WIN = wh.MOD_ALT, wh.MOD_CONTROL, wh.MOD_SHIFT, wh.MOD_WIN


@pytest.mark.parametrize("spec, expected", [
    ("alt+`", (ALT, 0xC0)),
    ("alt+grave", (ALT, 0xC0)),
    ("alt+tilde", (ALT, 0xC0)),
    ("ctrl+alt+space", (CTRL | ALT, 0x20)),
    ("alt+shift+space", (ALT | SHIFT, 0x20)),
    ("ctrl+shift+f12", (CTRL | SHIFT, 0x7B)),
    (" Control + ALT +  Space ", (CTRL | ALT, 0x20)),
    ("win+a", (WIN, 0x41)),
    ("windows+super+meta+cmd+0", (WIN, 0x30)),
    ("ctrl+Page  Up", (CTRL, 0x21)),
    ("ctrl+pgdn", (CTRL, 0x22)),
    ("alt+left", (ALT, 0x25)),
    ("f24", (0, 0x87)),
    ("ctrl+-", (CTRL, 0xBD)), ("ctrl+=", (CTRL, 0xBB)), ("ctrl+[", (CTRL, 0xDB)),
    ("ctrl+]", (CTRL, 0xDD)), ("ctrl+\\", (CTRL, 0xDC)), ("ctrl+;", (CTRL, 0xBA)),
    ("ctrl+'", (CTRL, 0xDE)), ("ctrl+,", (CTRL, 0xBC)), ("ctrl+.", (CTRL, 0xBE)),
    ("ctrl+/", (CTRL, 0xBF)),
])
def test_parse_hotkey(spec, expected):
    assert wh.parse_hotkey(spec) == expected


@pytest.mark.parametrize("bad", ["", "   ", None, "ctrl+alt", "ctrl+nope", "ctrl+a+b",
                                 "ctrl+", "ctrl++a", "right alt+a", "ctrl+a, b", "ctrl+é"])
def test_parse_hotkey_rejects_what_it_cannot_map(bad):
    with pytest.raises(ValueError):
        wh.parse_hotkey(bad)


def test_parse_hotkey_asks_the_layout_about_other_characters():
    # VkKeyScanW: low byte is the key, high byte what must be held (1 = Shift).
    assert wh.parse_hotkey("ctrl+!", lambda c: 0x0131) == (CTRL | SHIFT, 0x31)
    assert wh.parse_hotkey("alt+é", lambda c: 0x00DE) == (ALT, 0xDE)
    with pytest.raises(ValueError):
        wh.parse_hotkey("alt+é", lambda c: -1)
    # Ctrl, Alt, and both (AltGr).
    assert wh.parse_hotkey("é", lambda c: 0x0245) == (CTRL, 0x45)
    assert wh.parse_hotkey("é", lambda c: 0x0445) == (ALT, 0x45)
    assert wh.parse_hotkey("é", lambda c: 0x0645) == (CTRL | ALT, 0x45)
    with pytest.raises(ValueError):                      # outside the BMP: never asked
        wh.parse_hotkey("alt+\U0001F600", lambda c: 0x0041)


# ── RegisterHotKey ──────────────────────────────────────────────────────────────────────
def test_register_dispatch_and_teardown():
    user32, keyboard = FakeUser32(), FakeKeyboard()
    keys = make(user32, keyboard)
    pressed = queue.Queue()
    handle = keys.add_hotkey("alt+`", lambda: pressed.put(threading.current_thread().name))

    (_, thread, args), = user32.named("register")
    assert thread == "global-hotkey"
    assert args == (None, handle, ALT | wh.MOD_NOREPEAT, 0xC0)

    user32.queue.put((wh.WM_HOTKEY, handle + 99))        # someone else's id: ignored
    user32.queue.put((wh.WM_HOTKEY, handle))
    assert pressed.get(timeout=5) == "global-hotkey"
    assert pressed.empty()

    keys.unhook_all()
    assert ("post", "MainThread", (4321, wh.WM_QUIT)) in user32.calls
    (_, thread, args), = user32.named("unregister")
    assert thread == "global-hotkey" and args == (None, handle)    # only the owner can
    assert not hotkey_threads()
    assert keyboard.added == []


def test_a_failing_callback_does_not_end_the_hotkey():
    user32 = FakeUser32()
    keys = make(user32)
    pressed = queue.Queue()

    def callback():
        pressed.put(1)
        raise RuntimeError("boom")
    handle = keys.add_hotkey("f8", callback)
    for _ in range(2):
        user32.queue.put((wh.WM_HOTKEY, handle))
        assert pressed.get(timeout=5) == 1
    keys.remove_hotkey(handle)
    assert not hotkey_threads()


def test_removing_the_hotkey_from_its_own_callback():
    user32 = FakeUser32()
    keys = make(user32)
    done = threading.Event()
    handle = keys.add_hotkey("f8", lambda: (keys.remove_hotkey(handle), done.set()))
    thread, = hotkey_threads()
    user32.queue.put((wh.WM_HOTKEY, handle))
    assert done.wait(5)
    thread.join(5)
    assert not thread.is_alive() and len(user32.named("unregister")) == 1


# ── fallback ────────────────────────────────────────────────────────────────────────────
def test_falls_back_to_keyboard_when_another_program_has_the_combo():
    user32, keyboard = FakeUser32(register_ok=False), FakeKeyboard()
    keys = make(user32, keyboard, error_code=wh.ERROR_HOTKEY_ALREADY_REGISTERED)
    callback = object()
    handle = keys.add_hotkey("ctrl+alt+space", callback)
    assert keyboard.added == [("ctrl+alt+space", callback)]
    assert not hotkey_threads() and user32.named("unregister") == []
    keys.remove_hotkey(handle)
    assert keyboard.removed == ["kb-handle"]


def test_falls_back_to_keyboard_for_a_string_it_cannot_map():
    user32, keyboard = FakeUser32(), FakeKeyboard()
    keys = make(user32, keyboard)
    keys.add_hotkey("right alt+space", print)
    assert keyboard.added == [("right alt+space", print)]
    assert user32.named("register") == []
    keys.unhook_all()
    assert keyboard.removed == ["kb-handle"]


@pytest.mark.parametrize("keyboard", [None, FakeKeyboard(error=ValueError("nope"))],
                         ids=["absent", "refuses"])
def test_both_failing_raises_one_clear_error(keyboard):
    keys = make(FakeUser32(register_ok=False), keyboard,
                error_code=wh.ERROR_HOTKEY_ALREADY_REGISTERED)
    with pytest.raises(OSError) as err:
        keys.add_hotkey("ctrl+alt+space", print)
    assert "1409" in str(err.value) and "fallback failed" in str(err.value)
    assert not hotkey_threads()
    keys.unhook_all()                                    # nothing registered: a no-op


def test_works_without_keyboard_installed():
    keys = make(FakeUser32(), keyboard=None)
    keys.add_hotkey("ctrl+alt+space", print)
    keys.unhook_all_hotkeys()
    assert not hotkey_threads()


def test_a_start_that_timed_out_never_registers():
    release = threading.Event()

    class SlowUser32(FakeUser32):
        def PeekMessageW(self, *args):
            release.wait(5)
            return 0

    user32 = SlowUser32()
    keys = make(user32)
    keys.START_TIMEOUT = 0.05
    timer = threading.Timer(0.3, release.set)
    timer.start()
    try:
        with pytest.raises(OSError):
            keys.add_hotkey("ctrl+alt+space", print)
    finally:
        release.set()
        timer.cancel()
        for thread in hotkey_threads():
            thread.join(5)
    assert user32.named("register") == [] and not hotkey_threads()


def test_one_failed_removal_does_not_stop_the_others():
    class FlakyKeyboard(FakeKeyboard):
        def remove_hotkey(self, handle):
            self.removed.append(handle)
            raise RuntimeError("hook gone")

    user32, keyboard = FakeUser32(), FlakyKeyboard()
    keys = make(user32, keyboard)
    keys.add_hotkey("f8", print)
    keys.add_hotkey("right alt+space", print)
    keys.add_hotkey("left alt+space", print)
    keys.remove_hotkey(9999)                             # unknown handle: a no-op
    keys.unhook_all()
    assert len(keyboard.removed) == 2 and len(user32.named("unregister")) == 1
    assert not hotkey_threads()


# ── the real API ────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(sys.platform != "win32", reason="real Win32 RegisterHotKey")
def test_real_register_dispatch_and_release():
    def no_keyboard():
        raise ImportError("fallback disabled for this test")
    first = wh.HotKeys(load_keyboard=no_keyboard)
    second = wh.HotKeys(load_keyboard=no_keyboard)
    pressed = threading.Event()
    spec = "ctrl+alt+shift+win+f23"                      # nobody's shortcut
    try:
        handle = first.add_hotkey(spec, pressed.set)
    except OSError as e:
        if "error 1459" in str(e):   # a service session (CI, WSL interop) has no desktop
            pytest.skip("no interactive window station to register a hotkey on")
        raise
    try:
        reg = first._native[handle]
        first._user32.PostThreadMessageW(reg.thread_id, wh.WM_HOTKEY, handle, 0)
        assert pressed.wait(5)
        with pytest.raises(OSError, match="1409"):
            second.add_hotkey(spec, print)
    finally:
        first.unhook_all()
    second.add_hotkey(spec, print)                       # released, so it registers now
    second.unhook_all()
    assert not hotkey_threads()
