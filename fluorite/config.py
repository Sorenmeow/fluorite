"""Configuration, paths and small platform helpers."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "Fluorite"
APP_SLUG = "fluorite"
VERSION = "1.0.0"

# Roblox endpoints that carry the client settings payload.
DEFAULT_INTERCEPT_HOSTS = [
    "clientsettingscdn.roblox.com",
    "clientsettings.roblox.com",
]

# Both the current (/v2/settings/application/...) and legacy paths.
SETTINGS_PATH_PREFIXES = [
    "/settings/application/",
    "/settings-compressed/application/",
]


def _user_home() -> Path:
    """Home directory of the invoking user, even when running under sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            import pwd

            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except Exception:
            pass
    return Path.home()


def config_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(_user_home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return _user_home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(_user_home() / ".config")
    return Path(base) / APP_SLUG


def data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(_user_home() / "AppData" / "Local")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return _user_home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(_user_home() / ".local" / "share")
    return Path(base) / APP_SLUG


def cert_dir() -> Path:
    return data_dir() / "certs"


def cache_dir() -> Path:
    return data_dir() / "cache"


def log_dir() -> Path:
    return data_dir() / "logs"


def state_path() -> Path:
    return data_dir() / "state.json"


def config_path() -> Path:
    return config_dir() / "config.json"


def ensure_dirs() -> None:
    for path in (config_dir(), data_dir(), cert_dir(), cache_dir(), log_dir()):
        path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(cert_dir(), 0o700)
        except OSError:
            pass


def is_admin() -> bool:
    if os.name == "nt":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def is_windows() -> bool:
    return os.name == "nt"


@dataclass
class Config:
    mode: str = "hosts"  # "hosts" or "proxy"
    listen_host: str = "127.0.0.1"
    listen_port: int = 443
    proxy_port: int = 8899
    listen_ipv6: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8787
    open_browser: bool = True

    intercept_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_INTERCEPT_HOSTS))
    upstream_ttl_seconds: int = 300
    upstream_timeout_seconds: int = 20
    # Origin ports used when forwarding non-settings requests (overridable for tests).
    upstream_http_port: int = 80
    upstream_https_port: int = 443
    fallback_dns: list[str] = field(
        default_factory=lambda: ["1.1.1.1", "8.8.8.8", "9.9.9.9"]
    )
    verify_upstream: bool = True
    insecure_upstream: bool = False

    auto_dynamic_reload: bool = True
    dynamic_reload_flag: str = "DFIntSecondsBetweenDynamicVariableReloading"

    keep_alive_timeout: int = 30
    max_log_entries: int = 2000
    repatch_interval_seconds: int = 60
    auto_refresh_baseline: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self) -> None:
        ensure_dirs()
        tmp = config_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, config_path())

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        path = config_path()
        if not path.exists():
            return cfg
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return cfg
        if not isinstance(raw, dict):
            return cfg
        known = {f for f in cfg.to_dict()}
        for key, value in raw.items():
            if key in known:
                setattr(cfg, key, value)
        cfg.sanitize()
        return cfg

    def sanitize(self) -> None:
        if self.mode not in ("hosts", "proxy"):
            self.mode = "hosts"
        if not isinstance(self.intercept_hosts, list):
            self.intercept_hosts = list(DEFAULT_INTERCEPT_HOSTS)
        self.intercept_hosts = [
            str(h).strip().lower()
            for h in self.intercept_hosts
            if str(h).strip()
        ] or list(DEFAULT_INTERCEPT_HOSTS)
        if not isinstance(self.fallback_dns, list) or not self.fallback_dns:
            self.fallback_dns = ["1.1.1.1", "8.8.8.8", "9.9.9.9"]
        self.listen_port = int(self.listen_port)
        self.proxy_port = int(self.proxy_port)
        self.web_port = int(self.web_port)
        self.upstream_http_port = int(self.upstream_http_port)
        self.upstream_https_port = int(self.upstream_https_port)
        self.upstream_ttl_seconds = max(30, int(self.upstream_ttl_seconds))
        self.keep_alive_timeout = max(5, int(self.keep_alive_timeout))

    @property
    def effective_port(self) -> int:
        return self.listen_port if self.mode == "hosts" else self.proxy_port
