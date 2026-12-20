"""Flag stack: live baseline + ordered layers + pinned overrides.

The stack is evaluated in this order on every settings response:

    baseline  ->  enabled layers (in listed order)  ->  pins  ->  deletions

Pins are single-flag edits from the flag table and always win. Layers are
named bundles of flags that can be toggled and reordered independently, so
several "profiles" can be active at once.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .channels import DEFAULT_CHANNEL, cache_filename

STATE_VERSION = 3
FLAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,255}$")
BOOL_PREFIXES = ("FFlag", "DFFlag", "SFFlag")
INT_PREFIXES = ("FInt", "DFInt")
STRING_PREFIXES = ("FString", "DFString")


class FlagError(ValueError):
    pass


def flag_type(name: str) -> str:
    if name.startswith(BOOL_PREFIXES):
        return "bool"
    if name.startswith(INT_PREFIXES):
        return "int"
    if name.startswith(STRING_PREFIXES):
        return "string"
    return "raw"


def normalize_name(name: str) -> str:
    name = str(name).strip()
    if not FLAG_RE.match(name):
        raise FlagError(
            "flag names must start with a letter and contain only letters, "
            "digits and underscores"
        )
    return name


def normalize_safe(value: Any) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if value is None:
        return ""
    return str(value)


def normalize_value(name: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise FlagError("invalid numeric value")
        return format(value, "g")
    text = str(value).strip()
    if len(text) > 4096:
        raise FlagError("value is too long")
    if "\x00" in text:
        raise FlagError("value contains a NUL byte")
    if flag_type(name) == "int":
        try:
            int(text, 10)
        except ValueError as exc:
            raise FlagError(f"{name} expects an integer, got {text!r}") from exc
    if flag_type(name) == "bool" and ";" not in text and text.lower() in ("true", "false"):
        return text.capitalize()
    return text


def stringify_settings(data: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, bool):
            result[key] = "True" if value else "False"
        elif value is None:
            continue
        elif isinstance(value, (int, float, str)):
            result[key] = str(value)
        else:
            result[key] = json.dumps(value, separators=(",", ":"))
    return result


@dataclass
class Pin:
    value: str
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "enabled": bool(self.enabled)}

    @classmethod
    def from_any(cls, data: Any) -> "Pin | None":
        if isinstance(data, dict):
            value = data.get("value", "")
            if not isinstance(value, str):
                value = normalize_safe(value)
            return cls(value=value, enabled=bool(data.get("enabled", True)))
        if isinstance(data, (str, int, float, bool)):
            return cls(value=normalize_safe(data), enabled=True)
        return None


@dataclass
class Layer:
    id: str
    name: str
    flags: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    description: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": bool(self.enabled),
            "description": self.description,
            "flags": dict(self.flags),
            "created_at": self.created_at,
        }

    def summary(self) -> dict[str, Any]:
        data = self.to_dict()
        data["count"] = len(self.flags)
        return data


_LAYER_TEXT_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]{0,255})\s*=\s*(.*?)\s*$")


def parse_layer_text(text: str) -> dict[str, str]:
    """"NAME = VALUE" per line; '#' starts a comment line."""
    flags: dict[str, str] = {}
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LAYER_TEXT_RE.match(line)
        if not match:
            raise FlagError(f"expected NAME = VALUE, got {line!r}")
        name = normalize_name(match.group(1))
        flags[name] = normalize_value(name, match.group(2))
    return flags


def format_layer_text(flags: dict[str, str]) -> str:
    return "\n".join(f"{name} = {value}" for name, value in sorted(flags.items())) + (
        "\n" if flags else ""
    )


def parse_flag_text(text: str) -> dict[str, str]:
    """Lenient pasted-text parser: ``NAME = VALUE`` or ``NAME VALUE`` lines."""
    flags: dict[str, str] = {}
    for lineno, raw_line in enumerate(str(text).splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith(("#", "//", ";")):
            continue
        if "=" in line:
            name_text, value_text = line.split("=", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) != 2:
                raise FlagError(f"line {lineno}: expected NAME = VALUE")
            name_text, value_text = parts
        try:
            name = normalize_name(name_text)
            flags[name] = normalize_value(name, value_text.strip())
        except FlagError as exc:
            raise FlagError(f"line {lineno}: {exc}") from exc
    return flags


STACK_KEYS = ("pins", "overrides", "layers", "presets", "deleted")


def parse_import_text(text: str) -> dict[str, Any]:
    """Parse pasted JSON or text into either a stack payload or a flat flag map.

    Returns ``{"kind": "stack", "payload": {...}}`` for full exports, or
    ``{"kind": "flags", "flags": {...}, "format": "json"|"text"}`` for flat
    JSON maps, ``applicationSettings`` / ``flags`` wrappers and line-based text.
    """
    raw = str(text or "").lstrip("\ufeff").strip()
    if not raw:
        raise FlagError("nothing to import")

    if raw[0] in "{[":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise FlagError(
                f"invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}"
            ) from exc
        if not isinstance(data, dict):
            raise FlagError("JSON must be an object of flags or a Fluorite stack")
        if any(key in data for key in STACK_KEYS):
            if "pins" in data and data["pins"] is not None and not isinstance(data["pins"], dict):
                raise FlagError("import payload has no pins/overrides object")
            if "overrides" in data and data["overrides"] is not None and not isinstance(data["overrides"], dict):
                raise FlagError("import payload has no pins/overrides object")
            return {"kind": "stack", "payload": data, "format": "json"}

        raw_flags: Any = data
        if isinstance(data.get("flags"), dict):
            raw_flags = data["flags"]
        elif isinstance(data.get("applicationSettings"), dict):
            raw_flags = data["applicationSettings"]
        if not isinstance(raw_flags, dict):
            raise FlagError("JSON object does not contain flags")
        flags: dict[str, str] = {}
        skipped = 0
        for name, value in raw_flags.items():
            if not isinstance(name, str) or not FLAG_RE.match(name):
                skipped += 1
                continue
            if isinstance(value, (dict, list)):
                skipped += 1
                continue
            try:
                flags[name] = normalize_value(name, value)
            except FlagError as exc:
                raise FlagError(f"{name}: {exc}") from exc
        if not flags:
            raise FlagError("no usable flags found in that JSON")
        return {"kind": "flags", "flags": flags, "format": "json", "skipped": skipped}

    flags = parse_flag_text(raw)
    if not flags:
        raise FlagError("no flags found in that text")
    return {"kind": "flags", "flags": flags, "format": "text", "skipped": 0}


def inspect_import_text(text: str) -> dict[str, Any]:
    """Return a small, JSON-safe preview of what a paste would import."""
    parsed = parse_import_text(text)
    if parsed["kind"] == "stack":
        data = parsed["payload"]
        raw_pins = data.get("pins", data.get("overrides"))
        pins = len(raw_pins) if isinstance(raw_pins, dict) else 0
        raw_layers = data.get("layers")
        layer_names: list[str] = []
        if isinstance(raw_layers, list):
            for entry in raw_layers:
                if isinstance(entry, dict) and str(entry.get("name") or "").strip():
                    layer_names.append(str(entry["name"]).strip()[:80])
        presets = data.get("presets")
        if isinstance(presets, dict):
            layer_names.extend(str(name).strip()[:80] for name in presets if str(name).strip())
        deleted = data.get("deleted")
        deleted_count = len(deleted) if isinstance(deleted, list) else 0
        return {
            "kind": "stack",
            "format": "json",
            "pins": pins,
            "layers": len(layer_names),
            "layer_names": layer_names[:8],
            "deleted": deleted_count,
        }
    flags = parsed["flags"]
    sample = [{"name": name, "value": flags[name]} for name in list(flags)[:6]]
    return {
        "kind": "flags",
        "format": parsed["format"],
        "count": len(flags),
        "skipped": parsed.get("skipped", 0),
        "sample": sample,
    }


def _new_layer_id() -> str:
    return "l_" + secrets.token_hex(4)


class FlagStore:
    """Thread-safe owner of state.json, baseline caches and payloads."""

    def __init__(self, data_dir: Path, config, log=None) -> None:
        self.data_dir = Path(data_dir)
        self.cache_dir = self.data_dir / "cache"
        self.state_path = self.data_dir / "state.json"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.log = log

        self._lock = threading.RLock()
        self._revision = 0
        self.pins: dict[str, Pin] = {}
        self.deleted: set[str] = set()
        self.layers: list[Layer] = []
        self._baselines: dict[str, dict[str, str]] = {}
        self._baseline_meta: dict[str, dict[str, Any]] = {}
        self._payload_cache: dict[tuple[str, int], bytes] = {}
        self._effective_cache: dict[tuple[str, int], dict[str, str]] = {}
        self._load_state()
        self._load_cached_baselines()

    # ------------------------------------------------------------------ state
    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            if self.log:
                self.log.warn(f"Could not read state.json, starting fresh: {exc}")
            return
        if not isinstance(raw, dict):
            return
        pins = raw.get("pins")
        if pins is None:
            pins = raw.get("overrides")  # older layout
        for name, value in (pins or {}).items():
            if not isinstance(name, str) or not FLAG_RE.match(name):
                continue
            pin = Pin.from_any(value)
            if pin is not None:
                self.pins[name] = pin
        deleted = raw.get("deleted") or []
        if isinstance(deleted, list):
            self.deleted = {
                n for n in deleted if isinstance(n, str) and FLAG_RE.match(n)
            }

        layers = raw.get("layers")
        if isinstance(layers, list):
            for entry in layers:
                layer = self._layer_from_dict(entry)
                if layer is not None:
                    self.layers.append(layer)
        presets = raw.get("presets")  # older layout
        if isinstance(presets, dict):
            for name, entry in presets.items():
                if isinstance(name, str) and name.strip():
                    layer = self._legacy_preset(name, entry)
                    if layer is not None:
                        self.layers.append(layer)

    @classmethod
    def _legacy_preset(cls, name: str, entry: Any) -> "Layer | None":
        if not isinstance(entry, dict):
            return None
        # Two old shapes exist: {"flags": {...}} bundles and bare flag maps.
        if "flags" not in entry and "name" not in entry and entry:
            flags = {}
            for fname, fvalue in entry.items():
                if isinstance(fname, str) and FLAG_RE.match(fname):
                    flags[fname] = normalize_safe(fvalue)
            return Layer(id=_new_layer_id(), name=name.strip()[:80], flags=flags)
        merged = dict(entry)
        merged.setdefault("name", name)
        return cls._layer_from_dict(merged)

    @staticmethod
    def _layer_from_dict(entry: Any) -> "Layer | None":
        if not isinstance(entry, dict):
            return None
        name = str(entry.get("name") or "").strip()[:80]
        if not name:
            return None
        flags: dict[str, str] = {}
        raw_flags = entry.get("flags")
        if isinstance(raw_flags, dict):
            for fname, fvalue in raw_flags.items():
                if isinstance(fname, str) and FLAG_RE.match(fname):
                    flags[fname] = normalize_safe(fvalue)
        layer_id = str(entry.get("id") or "").strip()
        if not layer_id:
            layer_id = _new_layer_id()
        return Layer(
            id=layer_id,
            name=name,
            flags=flags,
            enabled=bool(entry.get("enabled", True)),
            description=str(entry.get("description") or "")[:500],
            created_at=float(entry.get("created_at") or time.time()),
        )

    def _save_state(self) -> None:
        payload = {
            "version": STATE_VERSION,
            "pins": {n: p.to_dict() for n, p in sorted(self.pins.items())},
            "deleted": sorted(self.deleted),
            "layers": [layer.to_dict() for layer in self.layers],
            "updated_at": time.time(),
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(
                json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
            )
            os.replace(tmp, self.state_path)
        except OSError as exc:
            if self.log:
                self.log.error(f"Could not save state.json: {exc}")
            try:
                tmp.unlink()
            except OSError:
                pass

    def _bump(self) -> None:
        self._revision += 1
        self._payload_cache.clear()
        self._effective_cache.clear()

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _save_pins_and_deleted(self) -> None:
        self._save_state()

    # --------------------------------------------------------------- baseline
    def _load_cached_baselines(self) -> None:
        for path in sorted(self.cache_dir.glob("baseline-*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                key = str(raw.get("key") or "")
                data = raw.get("applicationSettings")
                if not key or not isinstance(data, dict):
                    continue
                self._baselines[key] = stringify_settings(data)
                self._baseline_meta[key] = {
                    "fetched_at": float(raw.get("fetched_at", 0) or 0),
                    "source": str(raw.get("source", "")),
                    "path": str(raw.get("path", "")),
                }
            except Exception:
                continue

    def set_baseline(
        self,
        key: str,
        settings: dict[str, Any],
        source: str = "",
        path: str = "",
        fetched_at: float | None = None,
    ) -> None:
        cleaned = stringify_settings(settings)
        with self._lock:
            self._baselines[key] = cleaned
            self._baseline_meta[key] = {
                "fetched_at": float(fetched_at if fetched_at is not None else time.time()),
                "source": source,
                "path": path,
            }
            self._bump()
        cache_file = self.cache_dir / cache_filename(key)
        payload = {
            "key": key,
            "fetched_at": self._baseline_meta[key]["fetched_at"],
            "source": source,
            "path": path,
            "applicationSettings": cleaned,
        }
        tmp = cache_file.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, cache_file)
        except OSError as exc:
            if self.log:
                self.log.warn(f"Could not cache baseline: {exc}")

    def baseline(self, key: str = DEFAULT_CHANNEL) -> dict[str, str]:
        with self._lock:
            return dict(self._baselines.get(key, {}))

    def baseline_meta(self, key: str = DEFAULT_CHANNEL) -> dict[str, Any]:
        with self._lock:
            meta = dict(self._baseline_meta.get(key, {}))
            loaded = key in self._baselines
            count = len(self._baselines.get(key, {}))
        meta["key"] = key
        meta["loaded"] = loaded
        meta["count"] = count
        return meta

    def channels(self) -> list[str]:
        with self._lock:
            keys = set(self._baselines) | {DEFAULT_CHANNEL}
            keys.update(self._baseline_meta)
        return sorted(keys)

    def has_baseline(self, key: str) -> bool:
        with self._lock:
            return bool(self._baselines.get(key))

    # ------------------------------------------------------------------ merge
    def _source_for(self, name: str, baseline: dict[str, str]) -> tuple[str, str | None]:
        """Return (source, layer_name) without locks; caller holds the lock."""
        if name in self.deleted:
            return "removed", None
        pin = self.pins.get(name)
        if pin is not None and pin.enabled:
            return "pin", None
        for layer in reversed(self.layers):
            if layer.enabled and name in layer.flags:
                return "layer", layer.name
        if name in baseline:
            return "baseline", None
        if pin is not None:
            return "pin-disabled", None
        return "new", None

    def effective(self, key: str = DEFAULT_CHANNEL) -> dict[str, str]:
        rev = self.revision
        cache_key = (key, rev)
        cached = self._effective_cache.get(cache_key)
        if cached is not None:
            return cached
        with self._lock:
            result = dict(self._baselines.get(key, {}))
            for layer in self.layers:
                if not layer.enabled:
                    continue
                for name, value in layer.flags.items():
                    result[name] = value
            for name, pin in self.pins.items():
                if pin.enabled:
                    result[name] = pin.value
            for name in self.deleted:
                result.pop(name, None)
            if self.config.auto_dynamic_reload:
                result[self.config.dynamic_reload_flag] = "1"
            result = dict(sorted(result.items()))
            self._effective_cache[cache_key] = result
            if len(self._effective_cache) > 8:
                self._effective_cache = {cache_key: result}
            return result

    def payload(self, key: str = DEFAULT_CHANNEL) -> bytes:
        cache_key = (key, self.revision)
        cached = self._payload_cache.get(cache_key)
        if cached is not None:
            return cached
        body = json.dumps(
            {"applicationSettings": self.effective(key)},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        with self._lock:
            self._payload_cache = {cache_key: body}
        return body

    # -------------------------------------------------------------------- pins
    def set_pin(self, name: str, value: Any, enabled: bool = True) -> Pin:
        name = normalize_name(name)
        if name == self.config.dynamic_reload_flag and self.config.auto_dynamic_reload:
            raise FlagError(
                f"{name} is managed automatically while auto_dynamic_reload is on"
            )
        pin = Pin(value=normalize_value(name, value), enabled=bool(enabled))
        with self._lock:
            self.pins[name] = pin
            self.deleted.discard(name)
            self._bump()
        self._save_pins_and_deleted()
        return pin

    def set_pin_enabled(self, name: str, enabled: bool) -> Pin:
        name = normalize_name(name)
        with self._lock:
            pin = self.pins.get(name)
            if pin is None:
                raise FlagError(f"{name} has no pin to toggle")
            pin.enabled = bool(enabled)
            self._bump()
        self._save_pins_and_deleted()
        return pin

    def toggle_flag(self, name: str) -> str:
        """Toggle a flag override and return what changed.

        Enabled pins get disabled, disabled pins get enabled, removed flags get
        restored, and unpinned flags get removed from the payload.
        """
        name = normalize_name(name)
        with self._lock:
            if name in self.deleted:
                self.deleted.discard(name)
                action = "restored"
            elif name in self.pins:
                pin = self.pins[name]
                pin.enabled = not pin.enabled
                action = "pin_enabled" if pin.enabled else "pin_disabled"
            else:
                self.deleted.add(name)
                action = "removed"
            self._bump()
        self._save_pins_and_deleted()
        return action

    def reset_flag(self, name: str) -> None:
        """Remove the pin and un-delete the flag. Layers are untouched."""
        name = normalize_name(name)
        changed = False
        with self._lock:
            changed = self.pins.pop(name, None) is not None
            if name in self.deleted:
                self.deleted.discard(name)
                changed = True
            if changed:
                self._bump()
        if changed:
            self._save_pins_and_deleted()

    def delete_flag(self, name: str) -> None:
        name = normalize_name(name)
        with self._lock:
            self.pins.pop(name, None)
            self.deleted.add(name)
            self._bump()
        self._save_pins_and_deleted()

    def restore_flag(self, name: str) -> None:
        name = normalize_name(name)
        with self._lock:
            if name in self.deleted:
                self.deleted.discard(name)
                self._bump()
        self._save_pins_and_deleted()

    def clear_pins(self) -> None:
        with self._lock:
            self.pins.clear()
            self.deleted.clear()
            self._bump()
        self._save_pins_and_deleted()

    # ------------------------------------------------------------------ layers
    def layers_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [layer.summary() for layer in self.layers]

    def get_layer(self, layer_id: str) -> Layer | None:
        with self._lock:
            for layer in self.layers:
                if layer.id == layer_id:
                    return layer
        return None

    def _check_layer_name(self, name: str, exclude_id: str | None = None) -> str:
        name = str(name).strip()
        if not name:
            raise FlagError("layer name is required")
        if len(name) > 80:
            raise FlagError("layer name is too long")
        if any(c in name for c in "\r\n\t"):
            raise FlagError("layer name contains control characters")
        with self._lock:
            for layer in self.layers:
                if layer.id != exclude_id and layer.name.lower() == name.lower():
                    raise FlagError(f"a layer named {name!r} already exists")
        return name

    def create_layer(
        self,
        name: str,
        flags: dict[str, Any] | None = None,
        description: str = "",
        from_pins: bool = False,
        enabled: bool = True,
    ) -> Layer:
        name = self._check_layer_name(name)
        cleaned: dict[str, str] = {}
        with self._lock:
            if flags is None or from_pins:
                source = {n: p.value for n, p in self.pins.items() if p.enabled}
            else:
                source = dict(flags)
            for fname, fvalue in source.items():
                fname_clean = normalize_name(fname)
                cleaned[fname_clean] = normalize_value(fname_clean, fvalue)
            layer = Layer(
                id=_new_layer_id(),
                name=name,
                flags=cleaned,
                enabled=bool(enabled),
                description=str(description or "")[:500],
                created_at=time.time(),
            )
            self.layers.append(layer)
            self._bump()
        self._save_state()
        return layer

    def update_layer(
        self,
        layer_id: str,
        *,
        name: str | None = None,
        flags: dict[str, Any] | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Layer:
        with self._lock:
            layer = self.get_layer(layer_id)
            if layer is None:
                raise FlagError(f"layer {layer_id!r} does not exist")
            if name is not None:
                layer.name = self._check_layer_name(name, exclude_id=layer_id)
            if description is not None:
                layer.description = str(description)[:500]
            if enabled is not None:
                layer.enabled = bool(enabled)
            if flags is not None:
                cleaned: dict[str, str] = {}
                for fname, fvalue in flags.items():
                    fname_clean = normalize_name(fname)
                    cleaned[fname_clean] = normalize_value(fname_clean, fvalue)
                layer.flags = cleaned
            self._bump()
        self._save_state()
        return layer

    def toggle_layer(self, layer_id: str, enabled: bool | None = None) -> Layer:
        with self._lock:
            layer = self.get_layer(layer_id)
            if layer is None:
                raise FlagError(f"layer {layer_id!r} does not exist")
            layer.enabled = (not layer.enabled) if enabled is None else bool(enabled)
            self._bump()
        self._save_state()
        return layer

    def move_layer(self, layer_id: str, direction: str) -> list[dict[str, Any]]:
        if direction not in ("up", "down", "top", "bottom"):
            raise FlagError("direction must be up, down, top or bottom")
        with self._lock:
            index = next((i for i, l in enumerate(self.layers) if l.id == layer_id), -1)
            if index < 0:
                raise FlagError(f"layer {layer_id!r} does not exist")
            layer = self.layers.pop(index)
            if direction == "up":
                index = max(0, index - 1)
            elif direction == "down":
                index = min(len(self.layers), index + 1)
            elif direction == "top":
                index = len(self.layers)
            elif direction == "bottom":
                index = 0
            self.layers.insert(index, layer)
            self._bump()
        self._save_state()
        return self.layers_list()

    def delete_layer(self, layer_id: str) -> bool:
        with self._lock:
            before = len(self.layers)
            self.layers = [l for l in self.layers if l.id != layer_id]
            removed = len(self.layers) != before
            if removed:
                self._bump()
        if removed:
            self._save_state()
        return removed

    # ---------------------------------------------------------------- queries
    def _describe(self, name: str, baseline: dict[str, str]) -> dict[str, Any]:
        with self._lock:
            pin = self.pins.get(name)
            deleted = name in self.deleted
            source, layer_name = self._source_for(name, baseline)
            if deleted:
                value = ""
            elif pin is not None and pin.enabled:
                value = pin.value
            elif source == "layer":
                value = ""
                for layer in reversed(self.layers):
                    if layer.enabled and name in layer.flags:
                        value = layer.flags[name]
                        break
            else:
                value = baseline.get(name, "")
            in_layers = [l.name for l in self.layers if name in l.flags]
            return {
                "name": name,
                "value": value,
                "baseline": baseline.get(name),
                "type": flag_type(name),
                "pin": pin is not None and not deleted,
                "pin_enabled": bool(pin.enabled) if pin is not None else False,
                "enabled": bool(pin.enabled) if (pin is not None and not deleted) else False,
                "deleted": deleted,
                "source": "removed" if deleted else source,
                "layer": layer_name,
                "layers": in_layers,
                "modified": source != "baseline" and source != "new" or deleted,
            }

    def flag_detail(self, name: str, key: str = DEFAULT_CHANNEL) -> dict[str, Any]:
        name = normalize_name(name)
        baseline = self.baseline(key)
        detail = self._describe(name, baseline)
        pin = self.pins.get(name)
        detail["has_pin"] = pin is not None
        detail["in_baseline"] = name in baseline
        detail["channel"] = key
        detail["revision"] = self.revision
        return detail

    def list_flags(
        self,
        key: str = DEFAULT_CHANNEL,
        query: str = "",
        filter_name: str = "all",
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        baseline = self.baseline(key)
        query = (query or "").strip().lower()
        filter_name = (filter_name or "all").strip().lower()
        page = max(1, int(page))
        per_page = max(1, min(500, int(per_page)))

        with self._lock:
            names = set(baseline) | set(self.pins) | set(self.deleted)
            for layer in self.layers:
                names.update(layer.flags)
            rows: list[dict[str, Any]] = []
            for name in sorted(names, key=str.lower):
                pin = self.pins.get(name)
                deleted = name in self.deleted
                source, _layer = self._source_for(name, baseline)
                if filter_name == "modified" and not (
                    pin is not None or deleted or source == "layer"
                ):
                    continue
                if filter_name == "pinned" and not (pin is not None and not deleted):
                    continue
                if filter_name == "layered" and not (
                    source == "layer" and pin is None and not deleted
                ):
                    continue
                if filter_name == "disabled" and not (
                    pin is not None and not pin.enabled and not deleted
                ):
                    continue
                if filter_name == "deleted" and not deleted:
                    continue
                if query:
                    if deleted:
                        value = ""
                    elif pin is not None and pin.enabled:
                        value = pin.value
                    elif source == "layer":
                        value = ""
                        for layer in reversed(self.layers):
                            if layer.enabled and name in layer.flags:
                                value = layer.flags[name]
                                break
                    else:
                        value = baseline.get(name, "")
                    if query not in name.lower() and query not in value.lower():
                        continue
                rows.append(self._describe(name, baseline))

        total = len(rows)
        start = (page - 1) * per_page
        return {
            "items": rows[start : start + per_page],
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": max(1, (total + per_page - 1) // per_page),
            "channel": key,
            "channels": self.channels(),
            "catalog": len(baseline),
            "revision": self.revision,
        }

    def search_catalog(
        self, key: str = DEFAULT_CHANNEL, query: str = "", limit: int = 12
    ) -> dict[str, Any]:
        """Search the live baseline catalog for fast flag-name suggestions."""
        baseline = self.baseline(key)
        query = str(query or "").strip()
        limit = max(1, min(50, int(limit or 12)))
        if not query:
            return {
                "query": "",
                "catalog": len(baseline),
                "total": 0,
                "items": [],
                "channel": key,
            }
        needle = query.lower()
        ranked: list[tuple[int, int, str, str]] = []
        for name in baseline:
            lowered = name.lower()
            if lowered == needle:
                rank = 0
            elif lowered.startswith(needle):
                rank = 1
            elif needle in lowered:
                rank = 2
            else:
                continue
            ranked.append((rank, len(name), lowered, name))
        ranked.sort()
        return {
            "query": query,
            "catalog": len(baseline),
            "total": len(ranked),
            "items": [self._describe(name, baseline) for _, _, _, name in ranked[:limit]],
            "channel": key,
        }

    def import_flags(
        self,
        flags: dict[str, Any],
        target: str = "pins",
        layer_name: str = "",
        layer_description: str = "",
    ) -> dict[str, Any]:
        """Import a flat flag map either as pins or as a new layer."""
        if target not in ("pins", "layer"):
            raise FlagError("target must be 'pins' or 'layer'")
        cleaned: dict[str, str] = {}
        skipped = 0
        for fname, fvalue in flags.items():
            if not isinstance(fname, str) or not FLAG_RE.match(fname):
                skipped += 1
                continue
            try:
                value = normalize_value(fname, fvalue)
            except FlagError as exc:
                raise FlagError(f"{fname}: {exc}") from exc
            if (
                fname == self.config.dynamic_reload_flag
                and self.config.auto_dynamic_reload
            ):
                skipped += 1
                continue
            cleaned[fname] = value
        if not cleaned:
            raise FlagError("no usable flags to import")
        if target == "layer":
            layer = self.create_layer(
                layer_name,
                flags=cleaned,
                description=layer_description,
            )
            return {
                "imported": len(cleaned),
                "skipped": skipped,
                "target": "layer",
                "layer": layer.summary(),
            }
        with self._lock:
            for name, value in cleaned.items():
                self.pins[name] = Pin(value=value, enabled=True)
                self.deleted.discard(name)
            self._bump()
        self._save_pins_and_deleted()
        return {"imported": len(cleaned), "skipped": skipped, "target": "pins"}

    def stats(self) -> dict[str, Any]:
        with self._lock:
            layer_flags = sum(len(l.flags) for l in self.layers)
            return {
                "pins": len(self.pins),
                "pins_enabled": sum(1 for p in self.pins.values() if p.enabled),
                "deleted": len(self.deleted),
                "layers": len(self.layers),
                "layers_enabled": sum(1 for l in self.layers if l.enabled),
                "layer_flags": layer_flags,
                "revision": self._revision,
                "channels": {key: self.baseline_meta(key) for key in self.channels()},
            }

    # ----------------------------------------------------------- import/export
    def export_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "format": "fluorite",
                "version": STATE_VERSION,
                "exported_at": time.time(),
                "pins": {n: p.to_dict() for n, p in sorted(self.pins.items())},
                "deleted": sorted(self.deleted),
                "layers": [layer.to_dict() for layer in self.layers],
            }

    def import_payload(self, data: dict[str, Any], merge: bool = True) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise FlagError("import payload must be a JSON object")
        raw_pins = data.get("pins", data.get("overrides", data.get("applicationSettings")))
        if raw_pins is None:
            # No fluorite wrapper keys found: treat the top-level object as a
            # flat flag map, e.g. {"FFlagExample": "True", "FIntExample": "42"}.
            # Skip known metadata keys.
            meta_keys = {"format", "version", "exported_at", "deleted", "layers", "presets"}
            raw_pins = {k: v for k, v in data.items() if k not in meta_keys}
        if not isinstance(raw_pins, dict):
            raise FlagError("import payload has no pins/overrides object")
        pins: dict[str, Pin] = {}
        skipped = 0
        for name, value in raw_pins.items():
            if not isinstance(name, str) or not FLAG_RE.match(name):
                skipped += 1
                continue
            pin = Pin.from_any(value)
            if pin is None:
                skipped += 1
                continue
            pins[name] = pin
        deleted = {
            n
            for n in (data.get("deleted") or [])
            if isinstance(n, str) and FLAG_RE.match(n)
        }
        layers: list[Layer] = []
        raw_layers = data.get("layers")
        if isinstance(raw_layers, list):
            for entry in raw_layers:
                layer = self._layer_from_dict(entry)
                if layer is not None:
                    layers.append(layer)
        raw_presets = data.get("presets")
        if isinstance(raw_presets, dict):
            for name, entry in raw_presets.items():
                if isinstance(entry, dict):
                    merged = dict(entry)
                    merged.setdefault("name", name)
                    layer = self._layer_from_dict(merged)
                    if layer is not None:
                        layers.append(layer)
        seen_ids: set[str] = set()
        for layer in layers:
            if layer.id in seen_ids:
                layer.id = _new_layer_id()
            seen_ids.add(layer.id)
        with self._lock:
            if not merge:
                self.pins.clear()
                self.deleted.clear()
                self.layers = []
            self.pins.update(pins)
            self.deleted |= deleted
            existing_ids = {l.id for l in self.layers}
            existing_names = {l.name.lower() for l in self.layers}
            for layer in layers:
                if layer.id in existing_ids or layer.name.lower() in existing_names:
                    layer.id = _new_layer_id()
                    base = layer.name
                    suffix = 2
                    while layer.name.lower() in existing_names:
                        layer.name = f"{base} ({suffix})"
                        suffix += 1
                self.layers.append(layer)
                existing_ids.add(layer.id)
                existing_names.add(layer.name.lower())
            self._bump()
        self._save_state()
        return {
            "imported_pins": len(pins),
            "imported_deleted": len(deleted),
            "imported_layers": len(layers),
            "skipped": skipped,
        }

    # ----------------------------------------------------------- snapshots
    def _snapshots_dir(self) -> Path:
        d = self.data_dir / "snapshots"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def snapshot_path(self, name: str) -> Path:
        safe = "".join(c for c in name if c.isalnum() or c in ("-", "_", "."))
        if not safe:
            safe = "snapshot"
        return self._snapshots_dir() / f"{safe}.json"

    def snapshot_list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path in sorted(self._snapshots_dir().glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                out.append({
                    "name": path.stem,
                    "created_at": float(raw.get("created_at", 0) or 0),
                    "pins": len(raw.get("pins", {})),
                    "layers": len(raw.get("layers", [])),
                    "deleted": len(raw.get("deleted", [])),
                })
            except Exception:
                continue
        return out

    def snapshot_save(self, name: str) -> dict[str, Any]:
        payload = {
            "name": name,
            "created_at": time.time(),
            "pins": {n: p.to_dict() for n, p in sorted(self.pins.items())},
            "deleted": sorted(self.deleted),
            "layers": [layer.to_dict() for layer in self.layers],
        }
        path = self.snapshot_path(name)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return payload

    def snapshot_load(self, name: str, merge: bool = True) -> dict[str, Any]:
        path = self.snapshot_path(name)
        if not path.exists():
            raise FlagError(f"snapshot {name!r} does not exist")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return self.import_payload(raw, merge=merge)

    def snapshot_delete(self, name: str) -> bool:
        path = self.snapshot_path(name)
        if not path.exists():
            return False
        path.unlink()
        return True
