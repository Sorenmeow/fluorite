from __future__ import annotations

import ctypes.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fluorite import hotkeys
from fluorite.hotkeys import (
    BackendError,
    GlobalHotkeys,
    Keybind,
    KeybindStore,
    _EVDEV_CODE_MAP,
    _X11_KEYSYM_NAMES,
    _WINDOWS_VK,
    _backend_candidates,
    _evdev_modifier_mask,
    _modifier_set,
    _windows_modifiers,
    _windows_vk,
    _x11_modifier_mask,
    combo_label,
    normalize_combo,
    parse_combo,
)
from fluorite.store import FlagError


# --------------------------------------------------------------------- chords
def test_parse_combo_normalizes_modifiers_and_labels():
    modifiers, code = parse_combo("shift+ctrl+keye")
    assert modifiers == ("ctrl", "shift")
    assert code == "KeyE"
    assert normalize_combo("ctrl+shift+keye") == "Ctrl+Shift+KeyE"
    assert combo_label("ctrl+shift+keye") == "Ctrl+Shift+E"

    assert normalize_combo("F6") == "F6"
    assert combo_label("F6") == "F6"
    assert normalize_combo("meta+digit1") == "Meta+Digit1"
    assert combo_label("meta+digit1") == "Meta+1"
    assert combo_label("alt+numpadenter") == "Alt+Num Enter"
    assert combo_label("ctrl+space") == "Ctrl+Space"
    assert combo_label("alt+minus") == "Alt+-"
    assert combo_label("ctrl+shift+arrowup") == "Ctrl+Shift+\u2191"
    assert combo_label("ctrl+numpad7") == "Ctrl+Num 7"
    assert combo_label("win+keyq") == "Meta+Q"
    assert _modifier_set("Ctrl+Shift+KeyE") == ({"ctrl", "shift"}, "KeyE")


@pytest.mark.parametrize(
    "combo",
    [
        "",
        "   ",
        "Ctrl",
        "Ctrl+Shift",
        "KeyE",
        "Shift+KeyE",
        "Ctrl+Escape",
        "Ctrl+NotAKey",
        "Ctrl+A+B",
        "Ctrl++",
        "Ctrl+Shift+" + "A" * 200,
    ],
)
def test_parse_combo_rejects_invalid_shortcuts(combo):
    with pytest.raises(FlagError):
        parse_combo(combo)


def test_platform_tables_cover_every_supported_code():
    supported = set(hotkeys._SUPPORTED_CODES.values())
    assert set(_WINDOWS_VK) == supported
    assert set(_X11_KEYSYM_NAMES) == supported
    assert set(_EVDEV_CODE_MAP.values()) == supported


def test_platform_scancode_and_modifier_mappings():
    assert _windows_vk("KeyA") == 0x41
    assert _windows_vk("Digit0") == 0x30
    assert _windows_vk("F12") == 0x7B
    assert _windows_vk("NumpadEnter") == 0x0D
    assert _windows_vk("ArrowUp") == 0x26
    with pytest.raises(BackendError):
        _windows_vk("NotAKey")
    assert _windows_modifiers({"ctrl", "shift"}) == 0x4000 | 0x0002 | 0x0004
    assert _x11_modifier_mask({"ctrl", "alt", "shift", "meta"}) == 0x40 | 0x08 | 0x04 | 0x01
    assert _evdev_modifier_mask({"ctrl", "alt", "shift", "meta"}) == 0x0F


# ---------------------------------------------------------------------- store
def test_keybind_store_persists_and_reloads(tmp_path):
    store = KeybindStore(tmp_path)
    first = store.add("FFlagExample", "ctrl+shift+keye")
    assert first.flag == "FFlagExample"
    assert first.combo == "Ctrl+Shift+KeyE"
    assert first.label == "Ctrl+Shift+E"
    second = store.add("FIntExample", "Alt+KeyB")
    assert [b.flag for b in store.list()] == ["FFlagExample", "FIntExample"]

    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["keybinds"] == [first.to_dict(), second.to_dict()]

    reloaded = KeybindStore(tmp_path)
    assert [b.to_dict() for b in reloaded.list()] == [
        first.to_dict(),
        second.to_dict(),
    ]

    assert reloaded.remove("fflagexample") is True
    assert reloaded.remove("FFlagExample") is False
    assert [b.flag for b in KeybindStore(tmp_path).list()] == ["FIntExample"]


def test_keybind_store_replaces_same_flag_or_same_shortcut(tmp_path):
    store = KeybindStore(tmp_path)
    store.add("FFlagA", "Ctrl+Shift+KeyE")
    store.add("FFlagB", "Alt+KeyB")

    # Same flag with a new shortcut replaces the old shortcut.
    store.add("FFlagA", "Ctrl+Alt+KeyA")
    assert [(b.flag, b.combo) for b in store.list()] == [
        ("FFlagB", "Alt+KeyB"),
        ("FFlagA", "Ctrl+Alt+KeyA"),
    ]

    # Same shortcut assigned to another flag replaces the previous owner.
    store.add("FFlagC", "Alt+KeyB")
    assert [(b.flag, b.combo) for b in store.list()] == [
        ("FFlagA", "Ctrl+Alt+KeyA"),
        ("FFlagC", "Alt+KeyB"),
    ]


def test_keybind_store_ignores_malformed_entries_and_enforces_limit(tmp_path):
    store = KeybindStore(tmp_path)
    store.path.write_text("{not json", encoding="utf-8")
    assert KeybindStore(tmp_path).list() == []

    store.path.write_text(
        json.dumps(
            {
                "keybinds": [
                    {"flag": "FFlagGood", "combo": "Ctrl+Shift+KeyE"},
                    {"flag": "bad-name", "combo": "Alt+KeyA"},
                    {"flag": "FFlagBadShortcut", "combo": "KeyE"},
                    {"flag": "FFlagGood", "combo": "Alt+KeyA"},
                    {"flag": "FFlagDupShortcut", "combo": "ctrl+shift+keye"},
                ]
            }
        ),
        encoding="utf-8",
    )
    loaded = KeybindStore(tmp_path).list()
    assert [(b.flag, b.combo) for b in loaded] == [
        ("FFlagGood", "Ctrl+Shift+KeyE")
    ]

    full = KeybindStore(tmp_path / "full")
    prefixes = ("Alt", "Ctrl", "Ctrl+Alt")
    for index in range(hotkeys.MAX_KEYBINDS):
        combo = prefixes[index // 26] + "+Key" + chr(ord("A") + index % 26)
        full.add(f"FFlag{index}", combo)
    assert len(full.list()) == hotkeys.MAX_KEYBINDS
    with pytest.raises(FlagError, match="at most"):
        full.add("FFlagOverflow", "Ctrl+Shift+KeyZ")
    with pytest.raises(FlagError):
        full.add("bad-name", "Ctrl+Shift+KeyY")


# -------------------------------------------------------------------- manager
class FakeBackend:
    def __init__(self, fail: str = "", results: dict[str, tuple[bool, str]] | None = None) -> None:
        self.name = "fake"
        self.label = "Fake backend"
        self.detail = "fake global hotkeys"
        self.fail = fail
        self.results = results or {}
        self.started: list[list[Keybind]] = []
        self.stops = 0
        self.callback = None

    def start(self, bindings, callback, log=None):
        self.started.append(list(bindings))
        if self.fail:
            raise BackendError(self.fail)
        self.callback = callback
        return {
            bind.flag: self.results.get(bind.flag, (True, "")) for bind in bindings
        }

    def stop(self) -> None:
        self.stops += 1

    def trigger(self, flag: str) -> None:
        assert self.callback is not None
        self.callback(flag)


def test_global_hotkeys_registers_reports_and_toggles(tmp_path, monkeypatch):
    monkeypatch.delenv("FLUORITE_NO_HOTKEYS", raising=False)
    store = KeybindStore(tmp_path)
    store.add("FFlagA", "Ctrl+Shift+KeyE")
    store.add("FFlagB", "Alt+KeyB")
    backend = FakeBackend(results={"FFlagB": (False, "already registered by another app")})
    monkeypatch.setattr(hotkeys, "_backend_candidates", lambda: [backend])
    toggles: list[str] = []
    manager = GlobalHotkeys(store, toggles.append)

    status = manager.start()
    assert status["enabled"] is True
    assert status["active"] is True
    assert status["backend"] == "fake"
    assert status["label"] == "Fake backend"
    assert status["detail"] == "fake global hotkeys"
    assert status["platform"] in ("linux", "windows", "darwin")

    payload = manager.bindings_payload()
    by_flag = {item["flag"]: item for item in payload["keybinds"]}
    assert by_flag["FFlagA"]["registered"] is True
    assert by_flag["FFlagA"]["error"] == ""
    assert by_flag["FFlagB"]["registered"] is False
    assert by_flag["FFlagB"]["error"] == "already registered by another app"

    backend.trigger("FFlagA")
    assert toggles == ["FFlagA"]

    # Changing the persisted bindings restarts the backend with the new list.
    store.add("FFlagA", "Ctrl+Alt+KeyA")
    manager.refresh()
    assert backend.stops >= 1
    assert [b.combo for b in backend.started[-1]] == ["Alt+KeyB", "Ctrl+Alt+KeyA"]
    payload = manager.bindings_payload()
    by_flag = {item["flag"]: item for item in payload["keybinds"]}
    assert by_flag["FFlagA"]["combo"] == "Ctrl+Alt+KeyA"

    manager.stop()
    stopped = manager.status()
    assert stopped["enabled"] is False
    assert stopped["active"] is False
    assert backend.stops >= 2
    payload = manager.bindings_payload()
    assert all(not item["registered"] for item in payload["keybinds"])


def test_global_hotkeys_falls_back_and_reports_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv("FLUORITE_NO_HOTKEYS", raising=False)
    store = KeybindStore(tmp_path)
    store.add("FFlagA", "Ctrl+Shift+KeyE")
    broken = FakeBackend(fail="no display available")
    working = FakeBackend()
    monkeypatch.setattr(hotkeys, "_backend_candidates", lambda: [broken, working])
    manager = GlobalHotkeys(store, lambda _flag: None)
    status = manager.start()
    assert status["active"] is True
    assert status["backend"] == "fake"
    assert [b.flag for b in working.started[0]] == ["FFlagA"]
    manager.stop()

    first = FakeBackend(fail="X11 unavailable")
    second = FakeBackend(fail="no readable input devices")
    monkeypatch.setattr(hotkeys, "_backend_candidates", lambda: [first, second])
    failed = GlobalHotkeys(store, lambda _flag: None)
    status = failed.start()
    assert status["enabled"] is True
    assert status["active"] is False
    assert status["backend"] == "none"
    assert "X11 unavailable" in status["detail"]
    assert "no readable input devices" in status["detail"]
    payload = failed.bindings_payload()
    assert payload["keybinds"][0]["registered"] is False
    assert "X11 unavailable" in payload["keybinds"][0]["error"]

    monkeypatch.setattr(hotkeys, "_backend_candidates", lambda: [])
    none = GlobalHotkeys(store, lambda _flag: None)
    status = none.start()
    assert status["active"] is False
    assert "not supported on" in status["detail"]


def test_global_hotkeys_can_be_disabled_by_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUORITE_NO_HOTKEYS", "1")
    store = KeybindStore(tmp_path)
    store.add("FFlagA", "Ctrl+Shift+KeyE")
    called = False

    def candidates():
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(hotkeys, "_backend_candidates", candidates)
    manager = GlobalHotkeys(store, lambda _flag: None)
    status = manager.start()
    assert status["enabled"] is False
    assert status["active"] is False
    assert status["backend"] == "disabled"
    assert "FLUORITE_NO_HOTKEYS" in status["detail"]
    assert called is False
    payload = manager.bindings_payload()
    assert payload["keybinds"][0]["registered"] is False
    assert "FLUORITE_NO_HOTKEYS" in payload["keybinds"][0]["error"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux backend selection")
def test_linux_backend_candidate_order(monkeypatch):
    monkeypatch.setattr(hotkeys, "_readable_event_devices", lambda: [])
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    assert [b.name for b in _backend_candidates()] == ["x11"]

    monkeypatch.setattr(hotkeys, "_readable_event_devices", lambda: ["/dev/input/event0"])
    assert [b.name for b in _backend_candidates()] == ["x11", "evdev"]

    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    candidates = _backend_candidates()
    assert [b.name for b in candidates] == ["evdev", "x11"]
    assert candidates[1].wayland is True

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(hotkeys, "_readable_event_devices", lambda: [])
    candidates = _backend_candidates()
    assert [b.name for b in candidates] == ["evdev"]


def test_evdev_key_state_matching_and_debounce():
    backend = hotkeys._EvdevBackend()
    backend._chords = {
        (_evdev_modifier_mask({"ctrl", "shift"}), "KeyE"): "FFlagExample"
    }
    info = {"pressed": set(), "path": "/dev/input/event0", "buf": b""}
    backend._devices = {0: info}
    fired: list[str] = []
    backend._callback = fired.append

    # KEY_LEFTCTRL=29, KEY_LEFTSHIFT=42, KEY_E=18
    backend._on_key(info, 29, 1)
    backend._on_key(info, 42, 1)
    backend._on_key(info, 18, 1)
    assert fired == ["FFlagExample"]
    backend._on_key(info, 18, 2)  # auto-repeat
    backend._on_key(info, 18, 1)  # duplicate within debounce window
    assert fired == ["FFlagExample"]

    # Releases clear modifier state, and a new combo timing is accepted.
    backend._on_key(info, 29, 0)
    backend._on_key(info, 42, 0)
    backend._last_fired.clear()
    backend._on_key(info, 18, 1)
    assert fired == ["FFlagExample"]


# ------------------------------------------------------- optional live X11 test
def _x11_available() -> bool:
    return bool(
        shutil.which("xvfb-run")
        and ctypes.util.find_library("X11")
        and ctypes.util.find_library("Xtst")
    )


_X11_SMOKE = r'''
import ctypes, ctypes.util, threading, time
from fluorite.hotkeys import Keybind, _X11Backend

fired = []
fired_event = threading.Event()

def callback(flag):
    fired.append(flag)
    fired_event.set()

backend = _X11Backend()
binding = Keybind("FFlagExample", "Ctrl+Shift+KeyE", "Ctrl+Shift+E")
results = backend.start([binding], callback)
assert results[binding.flag][0], results

lib = ctypes.CDLL(ctypes.util.find_library("X11"))
xtst = ctypes.CDLL(ctypes.util.find_library("Xtst"))
lib.XOpenDisplay.restype = ctypes.c_void_p
lib.XStringToKeysym.argtypes = [ctypes.c_char_p]
lib.XStringToKeysym.restype = ctypes.c_ulong
lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
lib.XKeysymToKeycode.restype = ctypes.c_ubyte
lib.XFlush.argtypes = [ctypes.c_void_p]
xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
xtst.XTestFakeKeyEvent.restype = ctypes.c_int
dpy = lib.XOpenDisplay(None)
assert dpy

def key(name, down):
    sym = lib.XStringToKeysym(name.encode("ascii"))
    code = int(lib.XKeysymToKeycode(dpy, sym))
    assert xtst.XTestFakeKeyEvent(dpy, code, 1 if down else 0, 0)
    lib.XFlush(dpy)
    time.sleep(0.02)

key("Control_L", True)
key("Shift_L", True)
key("e", True)
key("e", False)
key("Shift_L", False)
key("Control_L", False)
assert fired_event.wait(2.0), "X11 hotkey callback did not fire"
assert fired == ["FFlagExample"], fired

fired.clear()
fired_event.clear()
key("Control_L", True)
key("e", True)
key("e", False)
key("Control_L", False)
time.sleep(0.25)
assert fired == [], fired
backend.stop()
'''


@pytest.mark.skipif(not _x11_available(), reason="Xvfb or X11/Xtst libraries unavailable")
def test_x11_backend_grabs_shortcuts_under_xvfb():
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        ["xvfb-run", "-a", sys.executable, "-c", _X11_SMOKE],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
