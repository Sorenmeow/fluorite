from __future__ import annotations

from pathlib import Path

import pytest

from fluorite import hosts as hosts_mod
from fluorite.hosts import (
    BEGIN,
    END,
    HostsError,
    HostsManager,
)

ORIGINAL = "127.0.0.1 localhost\n# keep me\n10.0.0.5 internal.lan\n"


@pytest.fixture()
def hosts_file(tmp_path, monkeypatch):
    monkeypatch.setattr(hosts_mod, "_flush_dns", lambda: None)
    path = tmp_path / "hosts"
    path.write_text(ORIGINAL, encoding="utf-8")
    return path


def make_manager(hosts_file, ipv6=False, log=None):
    manager = HostsManager(["ClientsettingsCDN.roblox.com", "clientsettings.roblox.com"], log)
    manager.path = hosts_file
    manager.ipv6 = ipv6
    return manager


def test_apply_check_remove(hosts_file):
    manager = make_manager(hosts_file)
    assert not manager.is_active()
    assert manager.check()[0] is False
    manager.apply()
    text = hosts_file.read_text(encoding="utf-8")
    assert text.startswith(ORIGINAL)
    assert BEGIN in text and END in text
    assert "127.0.0.1 clientsettingscdn.roblox.com" in text
    assert "127.0.0.1 clientsettings.roblox.com" in text
    assert "::1" not in text
    assert manager.is_active()
    ok, detail = manager.check()
    assert ok and "active" in detail

    # Applying again is idempotent.
    manager.apply()
    assert hosts_file.read_text(encoding="utf-8").count(BEGIN) == 1
    assert hosts_file.read_text(encoding="utf-8").count(END) == 1

    assert manager.remove() is True
    assert hosts_file.read_text(encoding="utf-8") == ORIGINAL
    assert not manager.is_active()
    assert manager.remove() is False


def test_ipv6_entries_follow_flag(hosts_file):
    manager = make_manager(hosts_file, ipv6=True)
    manager.apply()
    text = hosts_file.read_text(encoding="utf-8")
    assert "::1 clientsettingscdn.roblox.com" in text
    assert "::1 clientsettings.roblox.com" in text
    manager.apply(ipv6=False)
    assert "::1" not in hosts_file.read_text(encoding="utf-8")
    # remove() strips the whole managed block.
    manager.remove()
    assert hosts_file.read_text(encoding="utf-8") == ORIGINAL


def test_leftover_and_duplicate_blocks_are_cleaned(hosts_file):
    hosts_file.write_text(
        ORIGINAL
        + "\n"
        + BEGIN
        + "\n127.0.0.1 stale.example\n127.0.0.1 clientsettingscdn.roblox.com\n"
        + END
        + "\n"
        + "y\n",
        encoding="utf-8",
    )
    manager = make_manager(hosts_file)
    assert manager.is_active()
    manager.remove()
    assert hosts_file.read_text(encoding="utf-8") == ORIGINAL + "y\n"
    assert BEGIN not in hosts_file.read_text(encoding="utf-8")


def test_recover_removes_old_block(tmp_path, monkeypatch):
    monkeypatch.setattr(hosts_mod, "_flush_dns", lambda: None)
    path = tmp_path / "hosts"
    path.write_text(ORIGINAL, encoding="utf-8")
    manager = make_manager(path)
    manager.apply()
    assert manager.recover() is True
    assert path.read_text(encoding="utf-8") == ORIGINAL
    assert manager.recover() is False


def test_missing_hosts_file_gets_created(tmp_path, monkeypatch):
    monkeypatch.setattr(hosts_mod, "_flush_dns", lambda: None)
    manager = HostsManager(["example.com"])
    manager.path = tmp_path / "new-hosts"
    assert manager.is_active() is False
    ok, detail = manager.check()
    assert not ok and "not found" in detail
    assert manager.remove() is False
    manager.apply(ipv6=False)
    assert manager.is_active() and manager.path.exists()
    assert "127.0.0.1 example.com" in manager.path.read_text(encoding="utf-8")
    assert manager.remove() is True
    assert manager.path.read_text(encoding="utf-8") == ""


def test_write_failure_raises_hosts_error(tmp_path, monkeypatch, hosts_file):
    manager = make_manager(hosts_file)

    def boom(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(hosts_mod.os, "replace", boom)
    with pytest.raises(HostsError, match="permission denied"):
        manager.apply()
    # The temporary file was cleaned up and the original untouched.
    assert hosts_file.read_text(encoding="utf-8") == ORIGINAL
    assert not list(tmp_path.glob("*.fluorite.tmp"))


def test_check_reports_missing_domains(tmp_path, monkeypatch, hosts_file):
    manager = make_manager(hosts_file)
    manager.apply()
    text = hosts_file.read_text(encoding="utf-8").replace(
        "127.0.0.1 clientsettings.roblox.com", "# removed"
    )
    hosts_file.write_text(text, encoding="utf-8")
    ok, detail = manager.check()
    assert not ok and "clientsettings.roblox.com" in detail


def test_crlf_hosts_file_is_preserved_logically(hosts_file):
    crlf = ORIGINAL.replace("\n", "\r\n")
    hosts_file.write_bytes(crlf.encode("utf-8"))
    manager = make_manager(hosts_file)
    manager.apply()
    assert manager.check()[0] is True
    manager.remove()
    # Content is restored (line endings normalized on non-Windows).
    assert hosts_file.read_text(encoding="utf-8").replace("\r\n", "\n") == ORIGINAL
