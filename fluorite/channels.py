"""Settings channel parsing (PCDesktopClient, zflag buckets, ...)."""

from __future__ import annotations

import hashlib
import re

DEFAULT_CHANNEL = "PCDesktopClient"
_SETTINGS_RE = re.compile(
    r"^/(?:v\d+/)?(?:settings|settings-compressed)/application"
    r"(?:/(?P<channel>[^/]+))?"
    r"(?:/bucket/(?P<bucket>[^/]+))?$"
)


def clean_path(path: str) -> str:
    if not path:
        return "/"
    path = path.split("?", 1)[0].split("#", 1)[0]
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"


def parse_settings_path(path: str) -> tuple[str, str] | None:
    """Return (channel, key) for a settings request path, or None.

    key is "PCDesktopClient" for the default channel and
    "PCDesktopClient/bucket/zflag" for bucket channels.
    """
    match = _SETTINGS_RE.match(clean_path(path))
    if not match:
        return None
    channel = match.group("channel") or DEFAULT_CHANNEL
    bucket = match.group("bucket")
    key = f"{channel}/bucket/{bucket}" if bucket else channel
    return channel, key


def is_settings_path(path: str) -> bool:
    return parse_settings_path(path) is not None


def upstream_path(key: str) -> str:
    """Canonical current upstream path for a channel key."""
    return f"/v2/settings/application/{key}"


def cache_filename(key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)[:40]
    return f"baseline-{safe}-{digest}.json"
