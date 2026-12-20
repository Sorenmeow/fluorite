"""System-wide keyboard shortcuts for toggling flag overrides.

The dashboard records shortcuts in the browser and hands them to the local
Fluorite process.  This module turns those shortcuts into OS-level hotkeys so
they keep working while Roblox (or any other window) has focus:

* Windows: ``RegisterHotKey`` on a dedicated message-loop thread.
* Linux/X11: passive ``XGrabKey`` grabs on the root window (also catches
  XWayland applications).
* Linux input fallback: read-only monitoring of ``/dev/input/event*`` for
  Wayland sessions or systems without X11 (requires read permission, e.g.
  root or the ``input`` group).

Only stdlib modules and the platform libraries already present on the system
are used; there are no extra runtime dependencies.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import glob
import json
import os
import re
import select
import selectors
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .store import FlagError, normalize_name

MAX_KEYBINDS = 64

# --------------------------------------------------------------------- chords
_MODIFIER_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "ctl": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "meta": "meta",
    "win": "meta",
    "super": "meta",
    "cmd": "meta",
    "command": "meta",
}

_MODIFIER_ORDER = ("ctrl", "alt", "shift", "meta")
_MODIFIER_DISPLAY = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "meta": "Meta"}

_CODE_LABELS = {
    "Space": "Space",
    "Enter": "Enter",
    "Tab": "Tab",
    "Backspace": "Backspace",
    "Delete": "Delete",
    "Insert": "Insert",
    "Home": "Home",
    "End": "End",
    "PageUp": "PageUp",
    "PageDown": "PageDown",
    "ArrowUp": "\u2191",
    "ArrowDown": "\u2193",
    "ArrowLeft": "\u2190",
    "ArrowRight": "\u2192",
    "Minus": "-",
    "Equal": "=",
    "BracketLeft": "[",
    "BracketRight": "]",
    "Backslash": "\\",
    "Semicolon": ";",
    "Quote": "'",
    "Comma": ",",
    "Period": ".",
    "Slash": "/",
    "Backquote": "`",
    "NumpadAdd": "Num +",
    "NumpadSubtract": "Num -",
    "NumpadMultiply": "Num *",
    "NumpadDivide": "Num /",
    "NumpadDecimal": "Num .",
    "NumpadEnter": "Num Enter",
}


def _build_supported_codes() -> dict[str, str]:
    codes: list[str] = []
    codes.extend(f"Key{chr(c)}" for c in range(ord("A"), ord("Z") + 1))
    codes.extend(f"Digit{d}" for d in range(10))
    codes.extend(f"F{n}" for n in range(1, 13))
    codes.extend(f"Numpad{d}" for d in range(10))
    codes.extend(
        (
            "NumpadAdd",
            "NumpadSubtract",
            "NumpadMultiply",
            "NumpadDivide",
            "NumpadDecimal",
            "NumpadEnter",
            "Space",
            "Enter",
            "Tab",
            "Backspace",
            "Delete",
            "Insert",
            "Home",
            "End",
            "PageUp",
            "PageDown",
            "ArrowUp",
            "ArrowDown",
            "ArrowLeft",
            "ArrowRight",
            "Minus",
            "Equal",
            "BracketLeft",
            "BracketRight",
            "Backslash",
            "Semicolon",
            "Quote",
            "Comma",
            "Period",
            "Slash",
            "Backquote",
        )
    )
    return {code.lower(): code for code in codes}


_SUPPORTED_CODES = _build_supported_codes()


def parse_combo(value: str) -> tuple[tuple[str, ...], str]:
    """Validate a browser-style shortcut (e.g. ``Ctrl+Shift+KeyE``).

    Returns ``(modifiers, code)`` where modifiers are canonical lowercase
    tokens in Ctrl/Alt/Shift/Meta order.
    """
    text = str(value or "").strip()
    if not text:
        raise FlagError("shortcut is required")
    if len(text) > 180:
        raise FlagError("shortcut is too long")
    parts = [part.strip() for part in text.split("+")]
    if any(not part for part in parts):
        raise FlagError("invalid shortcut")
    modifiers: set[str] = set()
    code: str | None = None
    for part in parts:
        lowered = part.lower()
        modifier = _MODIFIER_ALIASES.get(lowered)
        if modifier is not None:
            modifiers.add(modifier)
            continue
        canonical = _SUPPORTED_CODES.get(lowered)
        if canonical is None:
            raise FlagError(f"unsupported key in shortcut: {part!r}")
        if code is not None:
            raise FlagError("shortcut must have only one non-modifier key")
        code = canonical
    if code is None:
        raise FlagError("shortcut needs a key, not only modifiers")
    is_function_key = bool(re.fullmatch(r"F([1-9]|1[0-2])", code))
    if not (modifiers & {"ctrl", "alt", "meta"}) and not is_function_key:
        raise FlagError("shortcuts need Ctrl, Alt or Meta plus a key, or F1-F12")
    ordered = tuple(mod for mod in _MODIFIER_ORDER if mod in modifiers)
    return ordered, code


def normalize_combo(value: str) -> str:
    modifiers, code = parse_combo(value)
    return "+".join([_MODIFIER_DISPLAY[m] for m in modifiers] + [code])


def combo_label(value: str) -> str:
    modifiers, code = parse_combo(value)
    if code in _CODE_LABELS:
        key_label = _CODE_LABELS[code]
    elif code.startswith("Key"):
        key_label = code[3:]
    elif code.startswith("Digit"):
        key_label = code[5:]
    elif code.startswith("Numpad"):
        key_label = "Num " + code[6:]
    else:
        key_label = code
    return "+".join([_MODIFIER_DISPLAY[m] for m in modifiers] + [key_label])


# ---------------------------------------------------------------------- store
@dataclass(frozen=True)
class Keybind:
    flag: str
    combo: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"flag": self.flag, "combo": self.combo, "label": self.label}


class KeybindStore:
    """Thread-safe JSON store for flag shortcuts in the data directory."""

    def __init__(self, directory: Path, log=None) -> None:
        self.path = Path(directory) / "keybinds.json"
        self.log = log
        self._lock = threading.RLock()
        self._items: list[Keybind] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            if self.log:
                self.log.warn(f"Could not read keybinds.json: {exc}")
            return
        if isinstance(raw, dict):
            raw_items = raw.get("keybinds")
        elif isinstance(raw, list):
            raw_items = raw
        else:
            raw_items = None
        if not isinstance(raw_items, list):
            return
        seen_flags: set[str] = set()
        seen_combos: set[str] = set()
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            try:
                name = normalize_name(str(entry.get("flag") or "").strip())
                combo = normalize_combo(str(entry.get("combo") or ""))
            except FlagError:
                continue
            folded = name.lower()
            if folded in seen_flags or combo in seen_combos:
                continue
            seen_flags.add(folded)
            seen_combos.add(combo)
            self._items.append(Keybind(flag=name, combo=combo, label=combo_label(combo)))
            if len(self._items) >= MAX_KEYBINDS:
                break

    def _save(self) -> None:
        payload = {
            "version": 1,
            "keybinds": [item.to_dict() for item in self._items],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            if self.log:
                self.log.error(f"Could not save keybinds.json: {exc}")

    def list(self) -> list[Keybind]:
        with self._lock:
            return list(self._items)

    def add(self, flag: str, combo: str) -> Keybind:
        name = normalize_name(str(flag or "").strip())
        canonical = normalize_combo(combo)
        label = combo_label(canonical)
        with self._lock:
            retained = [
                item
                for item in self._items
                if item.flag.lower() != name.lower() and item.combo != canonical
            ]
            if len(retained) >= MAX_KEYBINDS:
                raise FlagError(f"at most {MAX_KEYBINDS} keybinds are supported")
            item = Keybind(flag=name, combo=canonical, label=label)
            self._items = retained + [item]
            self._save()
            return item

    def remove(self, flag: str) -> bool:
        name = normalize_name(str(flag or "").strip())
        with self._lock:
            before = len(self._items)
            self._items = [item for item in self._items if item.flag.lower() != name.lower()]
            changed = len(self._items) != before
            if changed:
                self._save()
            return changed

    def clear(self) -> None:
        with self._lock:
            if self._items:
                self._items = []
                self._save()


class BackendError(RuntimeError):
    """Raised when a platform hotkey backend cannot be started."""


# ----------------------------------------------------------- modifier bitmasks
def _modifier_set(combo: str) -> tuple[set[str], str]:
    modifiers, code = parse_combo(combo)
    return set(modifiers), code


# ------------------------------------------------------------------- Windows
_WINDOWS_VK: dict[str, int] = {}
for _c in range(ord("A"), ord("Z") + 1):
    _WINDOWS_VK[f"Key{chr(_c)}"] = _c
for _d in range(10):
    _WINDOWS_VK[f"Digit{_d}"] = ord(str(_d))
    _WINDOWS_VK[f"Numpad{_d}"] = 0x60 + _d
for _n in range(1, 13):
    _WINDOWS_VK[f"F{_n}"] = 0x6F + _n
_WINDOWS_VK.update(
    {
        "NumpadMultiply": 0x6A,
        "NumpadAdd": 0x6B,
        "NumpadSubtract": 0x6D,
        "NumpadDecimal": 0x6E,
        "NumpadDivide": 0x6F,
        "NumpadEnter": 0x0D,
        "Backspace": 0x08,
        "Tab": 0x09,
        "Enter": 0x0D,
        "Space": 0x20,
        "PageUp": 0x21,
        "PageDown": 0x22,
        "End": 0x23,
        "Home": 0x24,
        "ArrowLeft": 0x25,
        "ArrowUp": 0x26,
        "ArrowRight": 0x27,
        "ArrowDown": 0x28,
        "Insert": 0x2D,
        "Delete": 0x2E,
        "Minus": 0xBD,
        "Equal": 0xBB,
        "BracketLeft": 0xDB,
        "BracketRight": 0xDD,
        "Backslash": 0xDC,
        "Semicolon": 0xBA,
        "Quote": 0xDE,
        "Comma": 0xBC,
        "Period": 0xBE,
        "Slash": 0xBF,
        "Backquote": 0xC0,
    }
)

_WINDOWS_MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "shift": 0x0004, "meta": 0x0008}
_WINDOWS_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312


def _windows_vk(code: str) -> int:
    vk = _WINDOWS_VK.get(code)
    if not vk:
        raise BackendError(f"key {code} is not supported on Windows")
    return vk


def _windows_modifiers(modifiers: Iterable[str]) -> int:
    flags = _WINDOWS_MOD_NOREPEAT
    for name in modifiers:
        flags |= _WINDOWS_MODIFIERS[name]
    return flags


if os.name == "nt":  # pragma: no cover - only defined on Windows
    from ctypes import wintypes as _wintypes

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", _wintypes.HWND),
            ("message", _wintypes.UINT),
            ("wParam", _wintypes.WPARAM),
            ("lParam", _wintypes.LPARAM),
            ("time", _wintypes.DWORD),
            ("pt", _POINT),
        ]
else:  # keep the module importable on every platform
    class _POINT(ctypes.Structure):  # type: ignore[no-redef]
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _MSG(ctypes.Structure):  # type: ignore[no-redef]
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_size_t),
            ("lParam", ctypes.c_ssize_t),
            ("time", ctypes.c_ulong),
            ("pt", _POINT),
        ]


class _WindowsBackend:
    name = "windows"
    label = "Windows RegisterHotKey"

    def __init__(self) -> None:
        self.detail = "Windows RegisterHotKey (works in any focused application)"
        self.results: dict[str, tuple[bool, str]] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._user32 = None
        self._tid = 0
        self._callback: Callable[[str], None] | None = None
        self._bindings: list[Keybind] = []
        self._fatal = ""

    def start(
        self,
        bindings: list[Keybind],
        callback: Callable[[str], None],
        log=None,
    ) -> dict[str, tuple[bool, str]]:
        if os.name != "nt":
            raise BackendError("Windows global hotkeys are only available on Windows")
        self._bindings = list(bindings)
        self._callback = callback
        self.results = {}
        self._fatal = ""
        if not bindings:
            return self.results
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="fluorite-hotkeys-win", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(4.0):
            self._stop.set()
            raise BackendError("timed out starting the Windows hotkey listener")
        if self._fatal:
            if self._thread is not None:
                self._thread.join(timeout=1.0)
                self._thread = None
            raise BackendError(self._fatal)
        return dict(self.results)

    def _run(self) -> None:  # pragma: no cover - Windows-only path
        by_id: dict[int, str] = {}
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._user32 = user32
            kernel32.GetCurrentThreadId.restype = ctypes.c_uint
            self._tid = int(kernel32.GetCurrentThreadId())
            user32.RegisterHotKey.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.c_uint,
            ]
            user32.RegisterHotKey.restype = ctypes.c_int
            user32.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.UnregisterHotKey.restype = ctypes.c_int
            user32.GetMessageW.argtypes = [
                ctypes.POINTER(_MSG),
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_uint,
            ]
            user32.GetMessageW.restype = ctypes.c_int
            user32.PeekMessageW.argtypes = [
                ctypes.POINTER(_MSG),
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_uint,
                ctypes.c_uint,
            ]
            user32.PeekMessageW.restype = ctypes.c_int
            user32.PostThreadMessageW.argtypes = [
                ctypes.c_uint,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            ]
            user32.PostThreadMessageW.restype = ctypes.c_int
            # Make sure this thread owns a message queue before stop() posts to it.
            probe = _MSG()
            user32.PeekMessageW(ctypes.byref(probe), None, 0, 0, 0)

            hotkey_id = 1
            for bind in self._bindings:
                try:
                    modifiers, code = _modifier_set(bind.combo)
                    flags = _windows_modifiers(modifiers)
                    vk = _windows_vk(code)
                except Exception as exc:
                    self.results[bind.flag] = (False, str(exc))
                    continue
                ok = user32.RegisterHotKey(None, hotkey_id, flags, vk)
                if ok:
                    by_id[hotkey_id] = bind.flag
                    self.results[bind.flag] = (True, "")
                else:
                    code_num = ctypes.get_last_error()
                    try:
                        detail = ctypes.FormatError(code_num).strip()
                    except Exception:
                        detail = f"error {code_num}"
                    self.results[bind.flag] = (
                        False,
                        detail or "shortcut may be reserved by Windows",
                    )
                hotkey_id += 1
        except Exception as exc:
            self._fatal = f"hotkey listener failed: {exc}"
            for bind in self._bindings:
                self.results.setdefault(bind.flag, (False, self._fatal))
            self._ready.set()
            return
        self._ready.set()
        try:
            msg = _MSG()
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:
                    break
                if msg.message == _WM_HOTKEY:
                    flag = by_id.get(int(msg.wParam))
                    if flag and self._callback:
                        self._callback(flag)
        finally:
            for hk_id in by_id:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        user32 = self._user32
        tid = self._tid
        if user32 is not None and tid:  # pragma: no cover - Windows-only path
            try:
                user32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)


# ----------------------------------------------------------------------- X11
_X11_KEYSYM_NAMES = {
    "Space": "space",
    "Enter": "Return",
    "Tab": "Tab",
    "Backspace": "BackSpace",
    "Delete": "Delete",
    "Insert": "Insert",
    "Home": "Home",
    "End": "End",
    "PageUp": "Prior",
    "PageDown": "Next",
    "ArrowUp": "Up",
    "ArrowDown": "Down",
    "ArrowLeft": "Left",
    "ArrowRight": "Right",
    "Minus": "minus",
    "Equal": "equal",
    "BracketLeft": "bracketleft",
    "BracketRight": "bracketright",
    "Backslash": "backslash",
    "Semicolon": "semicolon",
    "Quote": "apostrophe",
    "Comma": "comma",
    "Period": "period",
    "Slash": "slash",
    "Backquote": "grave",
    "NumpadMultiply": "KP_Multiply",
    "NumpadAdd": "KP_Add",
    "NumpadSubtract": "KP_Subtract",
    "NumpadDivide": "KP_Divide",
    "NumpadDecimal": "KP_Decimal",
    "NumpadEnter": "KP_Enter",
}
for _c in range(ord("A"), ord("Z") + 1):
    _X11_KEYSYM_NAMES[f"Key{chr(_c)}"] = chr(_c).lower()
for _d in range(10):
    _X11_KEYSYM_NAMES[f"Digit{_d}"] = str(_d)
    _X11_KEYSYM_NAMES[f"Numpad{_d}"] = f"KP_{_d}"
for _n in range(1, 13):
    _X11_KEYSYM_NAMES[f"F{_n}"] = f"F{_n}"

_X11_SHIFT_MASK = 1 << 0
_X11_LOCK_MASK = 1 << 1
_X11_CONTROL_MASK = 1 << 2
_X11_MOD1_MASK = 1 << 3
_X11_MOD2_MASK = 1 << 4
_X11_MOD4_MASK = 1 << 6
_X11_LOCK_VARIANTS = (0, _X11_LOCK_MASK, _X11_MOD2_MASK, _X11_LOCK_MASK | _X11_MOD2_MASK)
_X11_STRIP_MASK = ~(_X11_LOCK_MASK | _X11_MOD2_MASK) & 0xFF


def _x11_modifier_mask(modifiers: Iterable[str]) -> int:
    mask = 0
    for name in modifiers:
        if name == "ctrl":
            mask |= _X11_CONTROL_MASK
        elif name == "alt":
            mask |= _X11_MOD1_MASK
        elif name == "shift":
            mask |= _X11_SHIFT_MASK
        elif name == "meta":
            mask |= _X11_MOD4_MASK
    return mask


class _XEvent(ctypes.Union):
    _fields_ = [("type", ctypes.c_int), ("pad", ctypes.c_long * 24)]


class _XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class _X11ErrorState:
    last_error = 0
    handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    callback = None

    @classmethod
    def handle(cls, _display, event_ptr) -> int:  # pragma: no cover - X11 callback
        try:
            event = ctypes.cast(event_ptr, ctypes.POINTER(_XErrorEvent)).contents
            cls.last_error = int(event.error_code)
        except Exception:
            cls.last_error = -1
        return 0


def _configure_xlib(lib) -> None:
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XStringToKeysym.argtypes = [ctypes.c_char_p]
    lib.XStringToKeysym.restype = ctypes.c_ulong
    lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XKeysymToKeycode.restype = ctypes.c_ubyte
    lib.XGrabKey.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.XGrabKey.restype = ctypes.c_int
    lib.XUngrabKey.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_ulong,
    ]
    lib.XUngrabKey.restype = ctypes.c_int
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XSync.restype = ctypes.c_int
    lib.XPending.argtypes = [ctypes.c_void_p]
    lib.XPending.restype = ctypes.c_int
    lib.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XEvent)]
    lib.XNextEvent.restype = ctypes.c_int
    lib.XConnectionNumber.argtypes = [ctypes.c_void_p]
    lib.XConnectionNumber.restype = ctypes.c_int
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.restype = ctypes.c_int
    lib.XSetErrorHandler.argtypes = [_X11ErrorState.handler_type]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    if _X11ErrorState.callback is None:
        _X11ErrorState.callback = _X11ErrorState.handler_type(_X11ErrorState.handle)
    try:
        lib.XSetErrorHandler(_X11ErrorState.callback)
    except Exception:
        pass


def _x11_keysym_code(lib, display, code: str) -> int:
    name = _X11_KEYSYM_NAMES.get(code)
    if not name:
        raise BackendError(f"key {code} is not supported on X11")
    keysym = lib.XStringToKeysym(name.encode("ascii"))
    if not keysym:
        raise BackendError(f"X11 has no keysym for {code}")
    keycode = int(lib.XKeysymToKeycode(display, keysym))
    if not keycode:
        raise BackendError(f"X11 has no keycode for {code}")
    return keycode


class _X11Backend:
    name = "x11"
    label = "X11 key grabs"

    def __init__(self, *, wayland: bool = False) -> None:
        self.wayland = wayland
        self.detail = "X11 key grabs (system-wide on X11 and XWayland apps)"
        if wayland:
            self.detail += "; native Wayland apps are not covered"
        self.results: dict[str, tuple[bool, str]] = {}
        self._lib = None
        self._dpy = None
        self._root = 0
        self._grabbed: list[tuple[int, int]] = []
        self._chord_map: dict[tuple[int, int], str] = {}
        self._callback: Callable[[str], None] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake_r = -1
        self._wake_w = -1
        self._last_fired: dict[str, float] = {}

    def start(
        self,
        bindings: list[Keybind],
        callback: Callable[[str], None],
        log=None,
    ) -> dict[str, tuple[bool, str]]:
        if not sys.platform.startswith("linux"):
            raise BackendError("X11 global hotkeys are only used on Linux")
        if not os.environ.get("DISPLAY"):
            raise BackendError("DISPLAY is not set (no X11 session available)")
        try:
            lib_name = ctypes.util.find_library("X11") or "libX11.so.6"
            lib = ctypes.CDLL(lib_name)
        except OSError as exc:
            raise BackendError(f"could not load libX11: {exc}") from exc
        _configure_xlib(lib)
        dpy = lib.XOpenDisplay(None)
        if not dpy:
            raise BackendError(
                f"could not open X11 display {os.environ.get('DISPLAY', '')!r}"
            )
        self._lib = lib
        self._dpy = dpy
        self._callback = callback
        self.results = {}
        if not bindings:
            lib.XCloseDisplay(dpy)
            self._dpy = None
            return self.results

        root = int(lib.XDefaultRootWindow(dpy))
        grabbed: list[tuple[int, int]] = []
        chord_map: dict[tuple[int, int], str] = {}
        try:
            for bind in bindings:
                try:
                    modifiers, code = _modifier_set(bind.combo)
                    mask = _x11_modifier_mask(modifiers)
                    keycode = _x11_keysym_code(lib, dpy, code)
                except Exception as exc:
                    self.results[bind.flag] = (False, str(exc))
                    continue
                _X11ErrorState.last_error = 0
                for extra in _X11_LOCK_VARIANTS:
                    lib.XGrabKey(
                        dpy,
                        keycode,
                        mask | extra,
                        root,
                        0,  # owner_events
                        1,  # GrabModeAsync
                        1,
                    )
                lib.XSync(dpy, 0)
                error = _X11ErrorState.last_error
                if error:
                    for extra in _X11_LOCK_VARIANTS:
                        lib.XUngrabKey(dpy, keycode, mask | extra, root)
                    lib.XSync(dpy, 0)
                    if error == 10:  # BadAccess
                        message = "shortcut is already in use by another application"
                    else:
                        message = f"X11 grab failed (error {error})"
                    self.results[bind.flag] = (False, message)
                    continue
                grabbed.append((keycode, mask))
                chord_map[(keycode, mask)] = bind.flag
                self.results[bind.flag] = (True, "")
        except Exception:
            for keycode, mask in grabbed:
                for extra in _X11_LOCK_VARIANTS:
                    lib.XUngrabKey(dpy, keycode, mask | extra, root)
            try:
                lib.XCloseDisplay(dpy)
            except Exception:
                pass
            self._dpy = None
            raise

        self._root = root
        self._grabbed = grabbed
        self._chord_map = chord_map
        if not grabbed:
            lib.XCloseDisplay(dpy)
            self._dpy = None
            return dict(self.results)

        self._stop = threading.Event()
        self._last_fired = {}
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._thread = threading.Thread(
            target=self._run, name="fluorite-hotkeys-x11", daemon=True
        )
        self._thread.start()
        return dict(self.results)

    def _run(self) -> None:  # pragma: no cover - exercised via Xvfb smoke tests
        lib = self._lib
        dpy = self._dpy
        if lib is None or not dpy:
            return
        try:
            conn_fd = int(lib.XConnectionNumber(dpy))
        except Exception:
            return
        event = _XEvent()
        while not self._stop.is_set():
            try:
                while int(lib.XPending(dpy)) > 0:
                    lib.XNextEvent(dpy, ctypes.byref(event))
                    key = ctypes.cast(ctypes.byref(event), ctypes.POINTER(_XKeyEvent)).contents
                    if int(key.type) == 2:  # KeyPress
                        state = int(key.state) & _X11_STRIP_MASK
                        state &= ~(_X11_LOCK_MASK | _X11_MOD2_MASK)
                        flag = self._chord_map.get((int(key.keycode), state))
                        if flag:
                            now = time.monotonic()
                            if now - self._last_fired.get(flag, 0.0) >= 0.25:
                                self._last_fired[flag] = now
                                if self._callback:
                                    self._callback(flag)
                try:
                    readable, _, _ = select.select(
                        [conn_fd, self._wake_r], [], [], 0.25
                    )
                except (OSError, ValueError):
                    break
                if self._wake_r in readable:
                    try:
                        os.read(self._wake_r, 64)
                    except OSError:
                        pass
                    if self._stop.is_set():
                        break
            except Exception:
                break

    def stop(self) -> None:
        self._stop.set()
        if self._wake_w >= 0:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        for fd in (self._wake_r, self._wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._wake_r = self._wake_w = -1
        lib = self._lib
        dpy = self._dpy
        if lib is not None and dpy:
            try:
                for keycode, mask in self._grabbed:
                    for extra in _X11_LOCK_VARIANTS:
                        lib.XUngrabKey(dpy, keycode, mask | extra, self._root)
                lib.XSync(dpy, 0)
                lib.XCloseDisplay(dpy)
            except Exception:
                pass
        self._dpy = None
        self._lib = None
        self._grabbed = []


# --------------------------------------------------------------------- evdev
# Linux evdev key codes (linux/input-event-codes.h) -> browser KeyboardEvent.code
_EVDEV_MODIFIER_KEYS = {
    29: "ctrl",  # KEY_LEFTCTRL
    97: "ctrl",  # KEY_RIGHTCTRL
    56: "alt",  # KEY_LEFTALT
    100: "alt",  # KEY_RIGHTALT
    42: "shift",  # KEY_LEFTSHIFT
    54: "shift",  # KEY_RIGHTSHIFT
    125: "meta",  # KEY_LEFTMETA
    126: "meta",  # KEY_RIGHTMETA
}
_EVDEV_CODE_MAP: dict[int, str] = {
    2: "Digit1", 3: "Digit2", 4: "Digit3", 5: "Digit4", 6: "Digit5",
    7: "Digit6", 8: "Digit7", 9: "Digit8", 10: "Digit9", 11: "Digit0",
    12: "Minus", 13: "Equal", 14: "Backspace", 15: "Tab",
    16: "KeyQ", 17: "KeyW", 18: "KeyE", 19: "KeyR", 20: "KeyT",
    21: "KeyY", 22: "KeyU", 23: "KeyI", 24: "KeyO", 25: "KeyP",
    26: "BracketLeft", 27: "BracketRight", 28: "Enter",
    30: "KeyA", 31: "KeyS", 32: "KeyD", 33: "KeyF", 34: "KeyG",
    35: "KeyH", 36: "KeyJ", 37: "KeyK", 38: "KeyL",
    39: "Semicolon", 40: "Quote", 41: "Backquote", 43: "Backslash",
    44: "KeyZ", 45: "KeyX", 46: "KeyC", 47: "KeyV", 48: "KeyB",
    49: "KeyN", 50: "KeyM",
    51: "Comma", 52: "Period", 53: "Slash",
    55: "NumpadMultiply", 57: "Space",
    59: "F1", 60: "F2", 61: "F3", 62: "F4", 63: "F5", 64: "F6",
    65: "F7", 66: "F8", 67: "F9", 68: "F10",
    71: "Numpad7", 72: "Numpad8", 73: "Numpad9", 74: "NumpadSubtract",
    75: "Numpad4", 76: "Numpad5", 77: "Numpad6", 78: "NumpadAdd",
    79: "Numpad1", 80: "Numpad2", 81: "Numpad3", 82: "Numpad0",
    83: "NumpadDecimal",
    87: "F11", 88: "F12",
    96: "NumpadEnter", 98: "NumpadDivide",
    102: "Home", 103: "ArrowUp", 104: "PageUp", 105: "ArrowLeft",
    106: "ArrowRight", 107: "End", 108: "ArrowDown", 109: "PageDown",
    110: "Insert", 111: "Delete",
}
_EVDEV_INPUT_EVENT = struct.Struct("llHHi")
_EVDEV_EV_KEY = 1
_EVDEV_KEY_RELEASE = 0
_EVDEV_KEY_PRESS = 1
_EVDEV_KEY_REPEAT = 2
_EVDEV_MOD_BITS = {"ctrl": 1, "alt": 2, "shift": 4, "meta": 8}
_EVDEV_DETAIL = (
    "Linux input-device monitor (works on X11 and Wayland; "
    "needs read access to /dev/input)"
)


def _evdev_modifier_mask(modifiers: Iterable[str]) -> int:
    mask = 0
    for name in modifiers:
        mask |= _EVDEV_MOD_BITS[name]
    return mask


def _readable_event_devices() -> list[str]:
    readable: list[str] = []
    for path in sorted(glob.glob("/dev/input/event*")):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        os.close(fd)
        readable.append(path)
    return readable


class _EvdevBackend:
    name = "evdev"
    label = "Linux input-device monitor"

    def __init__(self) -> None:
        self.detail = _EVDEV_DETAIL
        self.results: dict[str, tuple[bool, str]] = {}
        self._chords: dict[tuple[int, str], str] = {}
        self._callback: Callable[[str], None] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._selector: selectors.BaseSelector | None = None
        self._devices: dict[int, dict[str, Any]] = {}
        self._open_paths: set[str] = set()
        self._last_fired: dict[str, float] = {}

    def _open_device(self, selector, path: str) -> int | None:
        if path in self._open_paths:
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return None
        info: dict[str, Any] = {"path": path, "pressed": set(), "buf": b""}
        try:
            selector.register(fd, selectors.EVENT_READ, info)
        except Exception:
            os.close(fd)
            return None
        self._devices[fd] = info
        self._open_paths.add(path)
        return fd

    def start(
        self,
        bindings: list[Keybind],
        callback: Callable[[str], None],
        log=None,
    ) -> dict[str, tuple[bool, str]]:
        if not sys.platform.startswith("linux"):
            raise BackendError("the Linux input-device backend is only available on Linux")
        paths = _readable_event_devices()
        if not paths:
            raise BackendError(
                "no readable /dev/input/event* devices "
                "(run as root or add your user to the input group)"
            )
        self.results = {}
        self._callback = callback
        self._chords = {}
        self._devices = {}
        self._open_paths = set()
        self._last_fired = {}
        if not bindings:
            return self.results

        for bind in bindings:
            try:
                modifiers, code = _modifier_set(bind.combo)
            except Exception as exc:
                self.results[bind.flag] = (False, str(exc))
                continue
            if code not in _EVDEV_CODE_MAP.values():
                self.results[bind.flag] = (False, f"key {code} is not supported on Linux input devices")
                continue
            self._chords[(_evdev_modifier_mask(modifiers), code)] = bind.flag
            self.results[bind.flag] = (True, "")

        if not self._chords:
            return dict(self.results)

        self._selector = selectors.DefaultSelector()
        for path in paths:
            self._open_device(self._selector, path)
        if not self._devices:
            self._selector.close()
            self._selector = None
            raise BackendError(
                "no readable /dev/input/event* devices "
                "(run as root or add your user to the input group)"
            )
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="fluorite-hotkeys-evdev", daemon=True
        )
        self._thread.start()
        return dict(self.results)

    def _active_modifiers(self) -> int:
        mask = 0
        for info in self._devices.values():
            for code in info["pressed"]:
                mod = _EVDEV_MODIFIER_KEYS.get(code)
                if mod:
                    mask |= _EVDEV_MOD_BITS[mod]
        return mask

    def _close_device(self, selector, fd: int) -> None:
        info = self._devices.pop(fd, None)
        if info is not None:
            self._open_paths.discard(info["path"])
        try:
            selector.unregister(fd)
        except Exception:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _on_key(self, info: dict[str, Any], code: int, value: int) -> None:
        pressed = info["pressed"]
        if code in _EVDEV_MODIFIER_KEYS:
            if value == _EVDEV_KEY_PRESS:
                pressed.add(code)
            elif value == _EVDEV_KEY_RELEASE:
                pressed.discard(code)
            return
        browser = _EVDEV_CODE_MAP.get(code)
        if browser is None or value != _EVDEV_KEY_PRESS:
            return
        mask = self._active_modifiers()
        flag = self._chords.get((mask, browser))
        if not flag:
            return
        now = time.monotonic()
        if now - self._last_fired.get(flag, 0.0) < 0.25:
            return
        self._last_fired[flag] = now
        if self._callback:
            self._callback(flag)

    def _read_device(self, selector, fd: int, info: dict[str, Any]) -> None:
        try:
            data = os.read(fd, _EVDEV_INPUT_EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:
            self._close_device(selector, fd)
            return
        if not data:
            self._close_device(selector, fd)
            return
        buf = info.get("buf", b"") + data
        size = _EVDEV_INPUT_EVENT.size
        offset = 0
        while offset + size <= len(buf):
            _sec, _usec, ev_type, code, value = _EVDEV_INPUT_EVENT.unpack_from(buf, offset)
            offset += size
            if ev_type == _EVDEV_EV_KEY:
                self._on_key(info, int(code), int(value))
        info["buf"] = buf[offset:]

    def _run(self) -> None:  # pragma: no cover - timing-dependent device loop
        selector = self._selector
        if selector is None:
            return
        last_scan = time.monotonic()
        while not self._stop.is_set():
            try:
                events = selector.select(timeout=0.25)
            except (OSError, ValueError):
                break
            for key, _mask in events:
                fd = int(key.fd)
                info = self._devices.get(fd)
                if info is not None:
                    self._read_device(selector, fd, info)
            now = time.monotonic()
            if now - last_scan >= 2.0:
                last_scan = now
                for path in _readable_event_devices():
                    self._open_device(selector, path)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        selector = self._selector
        if selector is not None:
            for fd in list(self._devices):
                try:
                    selector.unregister(fd)
                except Exception:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                selector.close()
            except Exception:
                pass
        self._devices = {}
        self._open_paths = set()
        self._selector = None


# -------------------------------------------------------------------- manager
def _wayland_session() -> bool:
    session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    return session == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


def _backend_candidates() -> list[Any]:
    if os.name == "nt":
        return [_WindowsBackend()]
    if sys.platform.startswith("linux"):
        wayland = _wayland_session()
        has_display = bool(os.environ.get("DISPLAY"))
        evdev_readable = bool(_readable_event_devices())
        candidates: list[Any] = []
        if wayland:
            if evdev_readable:
                candidates.append(_EvdevBackend())
            if has_display:
                candidates.append(_X11Backend(wayland=True))
            if not evdev_readable:
                candidates.append(_EvdevBackend())
        else:
            if has_display:
                candidates.append(_X11Backend())
            if evdev_readable:
                candidates.append(_EvdevBackend())
            elif not has_display:
                candidates.append(_EvdevBackend())
        return candidates
    return []


class GlobalHotkeys:
    """Owns the active OS backend and maps its triggers to flag toggles."""

    def __init__(
        self,
        store: KeybindStore,
        toggle_callback: Callable[[str], None],
        log=None,
    ) -> None:
        self.store = store
        self.toggle_callback = toggle_callback
        self.log = log
        self._lock = threading.RLock()
        self._enabled = False
        self._active = False
        self._backend: Any = None
        self._backend_name = "none"
        self._backend_label = "none"
        self._detail = "Global hotkeys have not been started."
        self._results: dict[str, tuple[bool, str]] = {}
        self._env_disabled = str(os.environ.get("FLUORITE_NO_HOTKEYS", "")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if self._env_disabled:
            self._backend_name = "disabled"
            self._detail = "Global hotkeys are disabled by FLUORITE_NO_HOTKEYS."

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._env_disabled:
                self._enabled = False
                self._active = False
                return self._status_locked()
            if self._enabled:
                return self._status_locked()
            self._enabled = True
            self._restart_locked()
            return self._status_locked()

    def refresh(self) -> None:
        with self._lock:
            if not self._enabled:
                return
            self._restart_locked()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._stop_backend_locked()
            self._active = False
            if not self._env_disabled:
                self._backend_name = "none"
                self._backend_label = "none"
                self._detail = "Global hotkeys are stopped."
                self._results = {}

    def _stop_backend_locked(self) -> None:
        backend = self._backend
        self._backend = None
        if backend is not None:
            try:
                backend.stop()
            except Exception as exc:
                if self.log:
                    self.log.debug(f"hotkey backend stop failed: {exc}")

    def _restart_locked(self) -> None:
        self._stop_backend_locked()
        bindings = self.store.list()
        self._results = {}
        candidates = _backend_candidates()
        if not candidates:
            self._active = False
            self._backend_name = "none"
            self._backend_label = "none"
            self._detail = f"Global hotkeys are not supported on {sys.platform}."
            self._results = {b.flag: (False, self._detail) for b in bindings}
            if self.log:
                self.log.warn(self._detail)
            return
        errors: list[str] = []
        for backend in candidates:
            try:
                results = backend.start(bindings, self._on_hotkey, self.log) or {}
            except BackendError as exc:
                errors.append(f"{backend.label}: {exc}")
                try:
                    backend.stop()
                except Exception:
                    pass
                continue
            except Exception as exc:
                errors.append(f"{backend.label}: {exc}")
                try:
                    backend.stop()
                except Exception:
                    pass
                continue
            self._backend = backend
            self._active = True
            self._backend_name = backend.name
            self._backend_label = backend.label
            self._detail = backend.detail
            self._results = {
                b.flag: tuple(results.get(b.flag, (False, "not registered")))  # type: ignore[misc]
                for b in bindings
            }
            if self.log:
                self.log.info(f"Global hotkeys active via {backend.label}")
                for bind in bindings:
                    ok, err = self._results[bind.flag]
                    if not ok:
                        self.log.warn(
                            f"Global shortcut {bind.label} for {bind.flag} was not registered: {err}"
                        )
            return
        self._active = False
        self._backend_name = "none"
        self._backend_label = "none"
        self._detail = "; ".join(errors) or "no global hotkey backend is available."
        self._results = {b.flag: (False, self._detail) for b in bindings}
        if self.log:
            self.log.warn(f"Global hotkeys unavailable: {self._detail}")

    def _on_hotkey(self, flag: str) -> None:
        try:
            self.toggle_callback(flag)
        except Exception as exc:
            if self.log:
                self.log.error(f"Keybind toggle for {flag} failed: {exc}")

    def _status_locked(self) -> dict[str, Any]:
        platform = "windows" if os.name == "nt" else ("linux" if sys.platform.startswith("linux") else sys.platform)
        return {
            "enabled": bool(self._enabled),
            "active": bool(self._active),
            "platform": platform,
            "backend": self._backend_name,
            "label": self._backend_label,
            "detail": self._detail,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def bindings_payload(self, bindings: list[Keybind] | None = None) -> dict[str, Any]:
        with self._lock:
            status = self._status_locked()
            if bindings is None:
                bindings = self.store.list()
            items: list[dict[str, Any]] = []
            for bind in bindings:
                if self._env_disabled:
                    ok, error = False, self._detail
                elif not self._enabled:
                    ok, error = False, "Global hotkeys have not been started."
                elif not self._active:
                    ok, error = False, self._detail
                else:
                    ok, error = self._results.get(bind.flag, (False, "not registered"))
                entry = bind.to_dict()
                entry["registered"] = bool(ok)
                entry["error"] = "" if ok else str(error or "not registered")
                items.append(entry)
            return {"keybinds": items, "global": status}
