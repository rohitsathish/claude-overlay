# -*- coding: utf-8 -*-
"""The Windows global hotkey, on Win32 RegisterHotKey.

The `keyboard` library listens through a low-level hook (WH_KEYBOARD_LL), which Windows
drops without a word when the hooking thread stalls for a moment (a wake from sleep, a long
GC pause), and which hears nothing while an Administrator window has the keyboard.
RegisterHotKey has neither problem: the system itself owns the combination and posts
WM_HOTKEY to the registering thread.

`keyboard` stays as the fallback, for a string this module can't map or a combination
another program has already registered.

Importable on every platform (the DLLs are loaded on first use), so the tests run anywhere;
win32utils re-exports `hotkeys` for the app."""

import ctypes
import ctypes.wintypes as wt
import itertools
import threading

from debuglog import dbg

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000          # one WM_HOTKEY per press, however long the keys are held

WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
PM_NOREMOVE = 0x0000
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

_MODS = {"alt": MOD_ALT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL, "shift": MOD_SHIFT,
         "win": MOD_WIN, "windows": MOD_WIN, "super": MOD_WIN, "meta": MOD_WIN,
         "cmd": MOD_WIN}

# Virtual-key codes for the keys a hotkey string can name. The punctuation rows are the US
# layout's OEM keys.
_KEYS = {
    "`": 0xC0, "grave": 0xC0, "tilde": 0xC0,
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23,
    "page up": 0x21, "pageup": 0x21, "pgup": 0x21,
    "page down": 0x22, "pagedown": 0x22, "pgdn": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "-": 0xBD, "minus": 0xBD, "=": 0xBB, "plus": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF,
}
_KEYS.update({c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"})
_KEYS.update({c: ord(c) for c in "0123456789"})
_KEYS.update({f"f{n}": 0x70 + n - 1 for n in range(1, 25)})


def parse_hotkey(spec, vk_key_scan=None):
    """"ctrl+alt+space" (the `keyboard` library's syntax, which HOTKEY is written in) ->
    (modifier mask, virtual-key code). `vk_key_scan` is VkKeyScanW, asked about a single
    character the table doesn't have, since where it sits depends on the keyboard layout.
    Raises ValueError on anything that can't be mapped."""
    text = str(spec or "").strip()
    if not text:
        raise ValueError("empty hotkey")
    mods, key = 0, None
    for raw in text.split("+"):
        part = " ".join(raw.split()).lower()
        if part in _MODS:
            mods |= _MODS[part]
            continue
        vk = _KEYS.get(part)
        if vk is None and vk_key_scan and len(part) == 1 and part.isprintable() \
                and ord(part) <= 0xFFFF:             # VkKeyScanW takes one WCHAR
            scan = vk_key_scan(part) & 0xFFFF
            if scan != 0xFFFF:                  # -1: no key on this layout types it
                vk, state = scan & 0xFF, scan >> 8
                for bit, mod in ((1, MOD_SHIFT), (2, MOD_CONTROL), (4, MOD_ALT)):
                    if state & bit:             # what has to be held to type it
                        mods |= mod
        if vk is None:
            raise ValueError(f"unknown key {part!r} in hotkey {spec!r}")
        if key is not None:
            raise ValueError(f"hotkey {spec!r} names more than one key")
        key = vk
    if key is None:
        raise ValueError(f"hotkey {spec!r} names no key")
    return mods, key


def _load_user32():
    u = ctypes.WinDLL("user32", use_last_error=True)    # private: its argtypes are ours alone
    msg = ctypes.POINTER(wt.MSG)
    u.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
    u.RegisterHotKey.restype = wt.BOOL
    u.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
    u.UnregisterHotKey.restype = wt.BOOL
    u.GetMessageW.argtypes = [msg, wt.HWND, wt.UINT, wt.UINT]
    u.GetMessageW.restype = wt.BOOL
    u.PeekMessageW.argtypes = [msg, wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    u.PeekMessageW.restype = wt.BOOL
    u.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.PostThreadMessageW.restype = wt.BOOL
    u.VkKeyScanW.argtypes = [wt.WCHAR]
    u.VkKeyScanW.restype = ctypes.c_short
    return u


def _load_kernel32():
    k = ctypes.WinDLL("kernel32")
    k.GetCurrentThreadId.restype = wt.DWORD
    return k


def _load_keyboard():
    import keyboard
    return keyboard


class _Registration:
    """One hotkey and the thread that owns it. Windows ties a hotkey to the thread that
    registered it: only that thread receives WM_HOTKEY, and only it can unregister."""

    def __init__(self, owner, hotkey_id, mods, vk, callback):
        self._user32, self._kernel32 = owner._user32, owner._kernel32
        self._last_error = owner._last_error
        self.id, self.mods, self.vk, self.callback = hotkey_id, mods, vk, callback
        self.thread_id = None
        self.error = None                # why it didn't register
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="global-hotkey", daemon=True)

    def start(self, timeout):
        """Register on the new thread and wait for the verdict. Raises OSError."""
        self.thread.start()
        if not self._ready.wait(timeout):
            self.stop()
            raise OSError("the hotkey thread didn't start in time")
        if self.error:
            self.thread.join(timeout)
            raise OSError(self.error)

    def stop(self, timeout=1.0):
        self._stopping.set()
        if self.thread_id is not None and self.thread.is_alive():
            self._user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)

    def _run(self):
        registered = False
        try:
            msg = wt.MSG()
            # Creates this thread's message queue, so a WM_QUIT posted the moment start()
            # returns has somewhere to land.
            self._user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
            self.thread_id = self._kernel32.GetCurrentThreadId()
            if self._stopping.is_set():      # start() already gave up and fell back
                return
            registered = bool(self._user32.RegisterHotKey(
                None, self.id, self.mods | MOD_NOREPEAT, self.vk))
            if not registered:
                code = self._last_error()
                why = (" - another program already has it"
                       if code == ERROR_HOTKEY_ALREADY_REGISTERED else "")
                self.error = f"RegisterHotKey failed (error {code}){why}"
                return
            self._ready.set()
            while (not self._stopping.is_set()
                   and self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0):
                if msg.message == WM_HOTKEY and msg.wParam == self.id:
                    try:
                        self.callback()
                    except Exception as e:      # one bad press must not end the hotkey
                        dbg("hotkey", f"callback failed: {e!r}")
        except Exception as e:
            self.error = f"{e.__class__.__name__}: {e}"
        finally:
            if registered:
                self._user32.UnregisterHotKey(None, self.id)
            self._ready.set()


class HotKeys:
    """The calls the UI makes on the `keyboard` module (add_hotkey, unhook_all), plus
    removal of a single hotkey. The callback runs on the hotkey's own thread, so it must
    only set a flag for the UI pump to act on."""

    START_TIMEOUT = 2.0

    def __init__(self, user32=None, kernel32=None, last_error=None, load_keyboard=None):
        # All four are for the tests; the app takes the defaults.
        self._user32, self._kernel32 = user32, kernel32
        self._last_error = last_error or getattr(ctypes, "get_last_error", lambda: 0)
        self._load_keyboard = load_keyboard or _load_keyboard
        self._ids = itertools.count(1)
        self._native = {}            # handle -> _Registration
        self._fallback = {}          # handle -> what keyboard.add_hotkey returned
        self._keyboard = None

    def _add_native(self, spec, callback):
        if self._user32 is None:
            self._user32 = _load_user32()
        if self._kernel32 is None:
            self._kernel32 = _load_kernel32()
        mods, vk = parse_hotkey(spec, self._user32.VkKeyScanW)
        hotkey_id = next(self._ids)
        reg = _Registration(self, hotkey_id, mods, vk, callback)
        reg.start(self.START_TIMEOUT)
        self._native[hotkey_id] = reg
        return hotkey_id

    def add_hotkey(self, spec, callback):
        """Register `spec`; returns a handle for remove_hotkey. Raises OSError when neither
        RegisterHotKey nor the `keyboard` library can take it."""
        try:
            return self._add_native(spec, callback)
        except Exception as native_error:
            try:
                keyboard = self._load_keyboard()
                theirs = keyboard.add_hotkey(spec, callback)
            except Exception as e:
                raise OSError(f"{spec!r}: {native_error}; the `keyboard` fallback failed "
                              f"too: {e}") from native_error
            dbg("hotkey", f"{spec!r}: {native_error}; using the `keyboard` hook instead")
            self._keyboard = keyboard
            handle = next(self._ids)
            self._fallback[handle] = theirs
            return handle

    def remove_hotkey(self, handle):
        reg = self._native.pop(handle, None)
        if reg is not None:
            reg.stop()
        elif handle in self._fallback:
            self._keyboard.remove_hotkey(self._fallback.pop(handle))

    def unhook_all(self):
        for handle in [*self._native, *self._fallback]:
            try:
                self.remove_hotkey(handle)
            except Exception as e:
                dbg("hotkey", f"couldn't remove a hotkey: {e!r}")

    unhook_all_hotkeys = unhook_all


hotkeys = HotKeys()
