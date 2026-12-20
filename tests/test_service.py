from __future__ import annotations

import time

import pytest

from fluorite import trust
from fluorite.config import Config
from fluorite.service import FluoriteService, InstanceLock, ServiceError


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FLUORITE_QUIET", "1")
    # Never touch the real OS trust store from tests.
    monkeypatch.setattr(trust, "install_os_store", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(trust, "uninstall_os_store", lambda *a, **k: False)
    monkeypatch.setattr(trust, "install_system_store", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(trust, "uninstall_system_store", lambda *a, **k: False)
    return tmp_path


def _baseline(service: FluoriteService):
    service.store.set_baseline(
        "PCDesktopClient", {"FFlagExample": "True", "FIntExample": "7"}, source="test"
    )


def test_start_stop_lifecycle_in_proxy_mode(env, config, roblox_dir):
    service = FluoriteService(config)
    try:
        _baseline(service)
        service.store.set_pin("FFlagPinned", "True")
        status = service.start_capture()
        assert service.active is True
        assert service.proxy.running is True
        assert status["mode"] == "proxy"
        port = status["proxy"]["port"]
        assert port > 0
        # Roblox bundle was patched by start_capture.
        assert status["trust"]["total"] == 1
        assert status["trust"]["patched"] == 1
        assert status["roblox"]["bundles"][0]["patched"] is True
        assert status["hosts"]["active"] is False  # proxy mode does not edit hosts
        assert status["store"]["pins"] == 1

        # Starting again is idempotent.
        again = service.start_capture()
        assert again["proxy"]["port"] == port

        stopped = service.stop_capture()
        assert stopped["active"] is False
        assert service.proxy.running is False
        assert service.stop_capture()["active"] is False
    finally:
        service.close()
    assert not (env / "data" / "fluorite" / "fluorite.lock").exists()


def test_default_store_baseline_warmup_does_not_block(env, config, monkeypatch):
    service = FluoriteService(config)
    try:
        _baseline(service)
        called = []
        service.upstream.ensure = lambda key="PCDesktopClient": called.append(key)  # type: ignore[method-assign]
        service.start_capture()
        deadline = time.time() + 2
        while not called and time.time() < deadline:
            time.sleep(0.01)
        assert called == ["PCDesktopClient"]
        service.stop_capture()
    finally:
        service.close()


def test_doctor_reports_healthy_running_capture(env, config, roblox_dir):
    service = FluoriteService(config)
    try:
        _baseline(service)
        service.start_capture()
        result = service.doctor()
        by_name = {c["name"]: c for c in result["checks"]}
        for required in (
            "Data directory",
            "Root CA",
            "Privileges",
            "Listen port",
            "Traffic redirect",
            "Roblox installs",
            "Baseline PCDesktopClient",
            "TLS interception",
            "Live settings response",
        ):
            assert required in by_name, required
        failed = [c for c in result["checks"] if not c["ok"] and not c["skip"]]
        assert failed == []
        assert result["ok"] is True
        assert by_name["Roblox installs"]["ok"] is True
        assert "1 bundle" in by_name["Roblox installs"]["detail"]
        assert by_name["TLS interception"]["ok"] is True
        assert by_name["Live settings response"]["ok"] is True
        assert "flags served" in by_name["Live settings response"]["detail"]
        service.stop_capture()

        stopped = service.doctor()
        by_name = {c["name"]: c for c in stopped["checks"]}
        assert by_name["TLS interception"]["skip"] is True
        assert by_name["Live settings response"]["skip"] is True
        assert stopped["ok"] is True
    finally:
        service.close()


def test_doctor_fails_without_roblox_or_baseline(env, config, monkeypatch):
    monkeypatch.delenv("FLUORITE_ROBLOX_DIR", raising=False)
    # Hide real installs by pointing HOME at the temp folder.
    monkeypatch.setenv("HOME", str(env / "home"))
    service = FluoriteService(config)
    try:
        result = service.doctor()
        assert result["ok"] is False
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["Baseline PCDesktopClient"]["ok"] is False
        # On a machine with no Roblox installation, this check must fail.
        assert by_name["Roblox installs"]["ok"] is False
        # Not running: TLS checks are skipped, not failed.
        assert by_name["TLS interception"]["skip"] is True
    finally:
        service.close()


def test_doctor_reports_corrupt_ca(env, config, roblox_dir):
    import datetime as _dt
    from types import SimpleNamespace

    service = FluoriteService(config)
    try:
        _baseline(service)
        service.start_capture()
        now = _dt.datetime.now(_dt.timezone.utc)
        stub = SimpleNamespace(
            ca_cert=SimpleNamespace(
                not_valid_before_utc=now - _dt.timedelta(days=365),
                not_valid_after_utc=now + _dt.timedelta(days=5),
            ),
            fingerprint="0" * 64,
            ca_cert_path=service.authority.ca_cert_path,
        )
        service.authority = stub  # type: ignore[assignment]
        result = service.doctor()
        ca_check = [c for c in result["checks"] if c["name"] == "Root CA"][0]
        assert ca_check["ok"] is False
        assert result["ok"] is False
    finally:
        service.close()


def test_selftest_passes(env, config):
    service = FluoriteService(config)
    try:
        result = service.selftest()
        assert result["ok"] is True, result["checks"]
        names = [c["name"] for c in result["checks"]]
        assert "Settings request returns HTTP 200" in names
        assert "Override is injected" in names
        assert "Keep-alive serves multiple requests" in names
        assert "HEAD returns headers without a body" in names
        assert all(c["ok"] for c in result["checks"])
    finally:
        service.close()


def test_instance_lock_blocks_second_service_and_handles_stale_pid(env, config, roblox_dir):
    service = FluoriteService(config)
    try:
        with pytest.raises(ServiceError, match="already running"):
            FluoriteService(config)
    finally:
        service.close()

    # After release a new instance can start.
    second = FluoriteService(config)
    second.close()

    # A stale PID is cleaned up automatically.
    lock_path = env / "data" / "fluorite" / "fluorite.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("4194303", encoding="utf-8")
    third = FluoriteService(config)
    try:
        assert lock_path.read_text(encoding="utf-8").strip() == str(__import__("os").getpid())
    finally:
        third.close()
    assert not lock_path.exists()


def test_instance_lock_unit(tmp_path):
    lock = InstanceLock(tmp_path / "x.lock")
    assert lock.acquire() is True
    assert lock.acquire() is False  # our own live pid holds it
    lock.release()
    assert lock.acquire() is True
    lock.release()


def test_leftover_hosts_block_is_recovered(env, config, roblox_dir, tmp_path, monkeypatch):
    from fluorite import hosts as hosts_mod

    monkeypatch.setattr(hosts_mod, "_flush_dns", lambda: None)
    fake_hosts = tmp_path / "hosts"
    fake_hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    monkeypatch.setattr(hosts_mod, "hosts_path", lambda: fake_hosts)

    # Simulate a crash that left the managed block behind, while holding no lock.
    leftover = hosts_mod.HostsManager(config.intercept_hosts)
    leftover.apply(ipv6=False)
    assert leftover.is_active()

    # Remove the lock so the service treats this as a fresh start.
    lock_path = env / "data" / "fluorite" / "fluorite.lock"
    if lock_path.exists():
        lock_path.unlink()

    service = FluoriteService(config)
    try:
        assert not leftover.is_active()
        assert fake_hosts.read_text(encoding="utf-8") == "127.0.0.1 localhost\n"
    finally:
        service.close()


def test_refresh_baseline_and_patch_trust(env, config, roblox_dir):
    service = FluoriteService(config)
    try:
        _baseline(service)
        service.upstream.refresh = lambda key="PCDesktopClient": True  # type: ignore[method-assign]
        result = service.refresh_baseline()
        assert result["ok"] is True and result["key"] == "PCDesktopClient"
        assert result["meta"]["loaded"] is True
        results = service.patch_trust()
        assert results and results[0]["ok"] is True
        assert service.status()["trust"]["patched"] == 1
    finally:
        service.close()


def test_start_capture_in_proxy_mode_needs_no_elevation(env, config, monkeypatch):
    # Ensure no admin rights are required in proxy mode, even when reporting none.
    import fluorite.service as service_mod

    monkeypatch.setattr(service_mod, "is_admin", lambda: False)
    service = FluoriteService(config)
    try:
        _baseline(service)
        status = service.start_capture("proxy")
        assert status["active"] is True
        service.stop_capture()
    finally:
        service.close()


def test_keybind_hotkey_toggles_flag_and_refreshes_listener(env, config, monkeypatch):
    from fluorite import hotkeys as hotkeys_mod

    class FakeBackend:
        name = "fake"
        label = "Fake global hotkeys"
        detail = "fake test backend"

        def __init__(self):
            self.started = []
            self.stops = 0
            self.callback = None

        def start(self, bindings, callback, log=None):
            self.started.append(list(bindings))
            self.callback = callback
            return {bind.flag: (True, "") for bind in bindings}

        def stop(self):
            self.stops += 1

    backend = FakeBackend()
    monkeypatch.setattr(hotkeys_mod, "_backend_candidates", lambda: [backend])
    monkeypatch.delenv("FLUORITE_NO_HOTKEYS", raising=False)

    service = FluoriteService(config, take_lock=False)
    try:
        _baseline(service)
        status = service.start_hotkeys()
        assert status["active"] is True and status["backend"] == "fake"

        payload = service.set_keybind("FFlagExample", "Ctrl+Shift+KeyE")
        assert payload["keybinds"][0]["registered"] is True
        assert [b.combo for b in backend.started[-1]] == ["Ctrl+Shift+KeyE"]

        backend.callback("FFlagExample")
        assert service.store.flag_detail("FFlagExample")["deleted"] is True
        backend.callback("FFlagExample")
        assert service.store.flag_detail("FFlagExample")["deleted"] is False

        events, _ = service.events_since(0)
        toggles = [
            event for event in events
            if event["type"] == "flag_toggled"
            and event["data"].get("name") == "FFlagExample"
        ]
        assert len(toggles) == 2
        assert all(event["data"]["source"] == "keybind" for event in toggles)

        stops_before = backend.stops
        removed = service.remove_keybind("FFlagExample")
        assert removed["removed"] is True and removed["keybinds"] == []
        assert backend.stops > stops_before
    finally:
        service.close()
