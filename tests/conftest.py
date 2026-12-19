"""Shared fixtures for the Fluorite test suite."""

from __future__ import annotations

import shutil
import socket
import threading
import time
from pathlib import Path

import pytest

from fluorite.certs import Authority
from fluorite.config import Config
from fluorite.logbus import LogBus
from fluorite.store import FlagStore


@pytest.fixture()
def config(tmp_path) -> Config:
    cfg = Config()
    cfg.mode = "proxy"
    cfg.listen_ipv6 = False
    cfg.proxy_port = 0
    cfg.web_port = 0
    cfg.auto_refresh_baseline = False
    cfg.repatch_interval_seconds = 3600
    return cfg


@pytest.fixture(scope="session")
def authority(tmp_path_factory) -> Authority:
    directory = tmp_path_factory.mktemp("fluorite-ca")
    return Authority(directory, None)


@pytest.fixture()
def log() -> LogBus:
    return LogBus(capacity=300, echo=False)


@pytest.fixture()
def store(tmp_path, config, log) -> FlagStore:
    s = FlagStore(tmp_path / "store", config, log)
    s.set_baseline(
        "PCDesktopClient",
        {
            "FFlagExample": "True",
            "FIntExample": "42",
            "FStringExample": "hello",
            "DFIntSecondsBetweenDynamicVariableReloading": "30",
        },
        source="test",
    )
    return s


class LocalResolver:
    """Resolve every hostname to loopback so tests never touch the network."""

    def __init__(self, ip: str = "127.0.0.1") -> None:
        self.ip = ip
        self.calls: list[str] = []

    def resolve(self, host: str, force: bool = False) -> list[str]:
        self.calls.append(host)
        return [self.ip]

    def resolve_one(self, host: str, force: bool = False) -> str:
        self.calls.append(host)
        return self.ip


class FakeUpstream:
    def __init__(self) -> None:
        self.ensured: list[str] = []
        self.fetch_ok = True

    def ensure(self, key: str = "PCDesktopClient") -> None:
        self.ensured.append(key)

    def refresh(self, key: str = "PCDesktopClient") -> bool:
        return self.fetch_ok

    def refresh_stale(self) -> None:
        return None

    def status(self) -> dict:
        return {}

    def last_error(self, key: str) -> str:
        return ""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_port(port: int, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)
    raise AssertionError(f"port {port} did not open")


@pytest.fixture()
def roblox_dir(tmp_path, monkeypatch):
    """A fake Roblox Versions tree with one bundle."""
    versions = tmp_path / "Roblox" / "Versions"
    version = versions / "version-test0001"
    ssl_dir = version / "ssl"
    ssl_dir.mkdir(parents=True)
    cacert = ssl_dir / "cacert.pem"
    import certifi
    import re

    text = Path(certifi.where()).read_text(encoding="utf-8", errors="replace")
    blocks = re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.DOTALL
    )
    cacert.write_text(blocks[0] + "\n" + blocks[1] + "\n", encoding="utf-8")
    monkeypatch.setenv("FLUORITE_ROBLOX_DIR", str(versions))
    return versions, cacert
