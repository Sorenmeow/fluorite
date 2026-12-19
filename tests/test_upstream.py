from __future__ import annotations

import json
import threading
import time

import pytest

from fluorite import upstream as upstream_mod
from fluorite.channels import DEFAULT_CHANNEL, upstream_path
from fluorite.upstream import (
    PinnedHTTPSConnection,
    Upstream,
    UpstreamError,
    client_ssl_context,
)
from .conftest import FakeUpstream, LocalResolver


class FakeResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self, _limit=None) -> bytes:
        return self._body


class FakeConn:
    """Stands in for PinnedHTTPSConnection and records what was requested."""

    instances: list["FakeConn"] = []
    behavior: dict = {}

    def __init__(self, host, ip, port=443, timeout=20, context=None):
        self.host = host
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.context = context
        self.requests: list[tuple[str, str, dict]] = []
        self.closed = False
        FakeConn.instances.append(self)

    def request(self, method, path, headers=None):
        self.requests.append((method, path, dict(headers or {})))
        behavior = list(FakeConn.behavior.get("queue", []))
        if behavior:
            FakeConn.behavior["last"] = behavior.pop(0)
            FakeConn.behavior["queue"] = behavior
        if FakeConn.behavior.get("raise") is not None:
            raise FakeConn.behavior["raise"]

    def getresponse(self):
        item = FakeConn.behavior.get("last", (200, b"{}"))
        if callable(item):
            item = item()
        status, body = item
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        if isinstance(body, str):
            body = body.encode()
        return FakeResponse(status, body)

    def close(self):
        self.closed = True


@pytest.fixture()
def fake_conn(monkeypatch):
    FakeConn.instances = []
    FakeConn.behavior = {"queue": [], "last": (200, b"{}"), "raise": None}
    monkeypatch.setattr(upstream_mod, "PinnedHTTPSConnection", FakeConn)
    return FakeConn


def make_upstream(config, store, log=None):
    return Upstream(config, LocalResolver("203.0.113.10"), store, log)


def test_fetch_parses_settings_and_caches_baseline(config, store, fake_conn):
    up = make_upstream(config, store)
    payload = {"applicationSettings": {"FFlagFetched": "True", "DFIntN": 12, "FFlagBool": True}}
    fake_conn.behavior["last"] = (200, json.dumps(payload).encode())
    assert up.fetch() is True

    conn = fake_conn.instances[-1]
    assert conn.host == "clientsettingscdn.roblox.com"
    assert conn.ip == "203.0.113.10"
    assert conn.port == 443
    method, path, headers = conn.requests[0]
    assert method == "GET" and path == "/v2/settings/application/PCDesktopClient"
    assert headers["Accept"] == "application/json"
    assert headers["Accept-Encoding"] == "identity"
    assert conn.closed is True

    assert store.baseline() == {"FFlagFetched": "True", "DFIntN": "12", "FFlagBool": "True"}
    meta = store.baseline_meta()
    assert meta["source"] == "https://clientsettingscdn.roblox.com/v2/settings/application/PCDesktopClient"
    assert meta["path"] == "/v2/settings/application/PCDesktopClient"
    assert up.is_fresh(DEFAULT_CHANNEL) is True
    assert up.last_error(DEFAULT_CHANNEL) == ""
    assert up.age(DEFAULT_CHANNEL) is not None and up.age(DEFAULT_CHANNEL) < 5
    status = up.status()
    assert status[DEFAULT_CHANNEL]["fresh"] is True
    assert status[DEFAULT_CHANNEL]["loaded"] is True


def test_fetch_bucket_channel_path(config, store, fake_conn):
    up = make_upstream(config, store)
    fake_conn.behavior["last"] = (200, json.dumps({"applicationSettings": {"FFlagZ": "True"}}))
    assert up.fetch("PCDesktopClient/bucket/zflag") is True
    assert fake_conn.instances[-1].requests[0][1] == "/v2/settings/application/PCDesktopClient/bucket/zflag"
    assert store.baseline("PCDesktopClient/bucket/zflag") == {"FFlagZ": "True"}


def test_fetch_retries_and_reports_errors(config, store, fake_conn):
    up = make_upstream(config, store)
    # First attempt fails with a connection error, second succeeds.
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionResetError("reset")
        return 200, json.dumps({"applicationSettings": {"FFlagOk": "True"}})

    fake_conn.behavior["queue"] = [flaky, lambda: (200, json.dumps({"applicationSettings": {"FFlagOk": "True"}}))]
    # The first request() raises, so fetch's attempt loop reconnects.
    assert up.fetch() is True
    assert len(fake_conn.instances) == 2
    assert up.last_error(DEFAULT_CHANNEL) == ""
    assert store.baseline()["FFlagOk"] == "True"


def test_fetch_failure_records_error_and_keeps_old_baseline(config, store, fake_conn):
    up = make_upstream(config, store)
    old = store.baseline()
    fake_conn.behavior["last"] = (503, b"unavailable")
    assert up.fetch() is False
    assert "HTTP 503" in up.last_error(DEFAULT_CHANNEL)
    assert store.baseline() == old
    assert "HTTP 503" in up.status()[DEFAULT_CHANNEL]["last_error"]
    assert len(fake_conn.instances) == 2  # two attempts


def test_fetch_rejects_bad_payloads(config, store, fake_conn):
    up = make_upstream(config, store)
    for body in (b"not json", b"[]", b'{"applicationSettings": []}', b'{"other": 1}'):
        fake_conn.behavior["last"] = (200, body)
        assert up.fetch() is False
        assert up.last_error(DEFAULT_CHANNEL) != ""


def test_fetch_error_from_connection_is_reported(config, store, fake_conn):
    up = make_upstream(config, store)
    fake_conn.behavior["raise"] = OSError("network down")
    assert up.fetch() is False
    assert "network down" in up.last_error(DEFAULT_CHANNEL)
    assert len(fake_conn.instances) == 2


def test_ensure_fetches_synchronously_when_missing(config, tmp_path, log, fake_conn):
    from fluorite.store import FlagStore

    s = FlagStore(tmp_path / "emptystore", config, log)
    up = Upstream(config, LocalResolver(), s, log)
    assert not s.has_baseline(DEFAULT_CHANNEL)
    fake_conn.behavior["last"] = (200, json.dumps({"applicationSettings": {"FFlagFirst": "True"}}))
    up.ensure()
    assert s.has_baseline(DEFAULT_CHANNEL) and s.baseline()["FFlagFirst"] == "True"
    assert len(fake_conn.instances) == 1


def test_ensure_fresh_does_not_fetch_and_stale_refreshes_in_background(config, store, fake_conn, log):
    up = make_upstream(config, store, log)
    fetched = threading.Event()
    original_fetch = up.fetch

    def tracking_fetch(key=DEFAULT_CHANNEL, timeout=None):
        try:
            return original_fetch(key, timeout=timeout)
        finally:
            fetched.set()

    # Fresh baseline (just set by fixture): ensure is a no-op.
    up.ensure()
    assert fake_conn.instances == []

    # Make it stale, then ensure triggers one background fetch.
    store.set_baseline(DEFAULT_CHANNEL, store.baseline(), fetched_at=time.time() - 9999)
    up.fetch = tracking_fetch  # type: ignore[method-assign]
    fake_conn.behavior["last"] = (200, json.dumps({"applicationSettings": {"FFlagRefreshed": "True"}}))
    up.ensure()
    assert fetched.wait(3)
    assert store.baseline()["FFlagRefreshed"] == "True"
    assert up.is_fresh(DEFAULT_CHANNEL)

    # refresh_stale only considers stale channels (and needs auto refresh on).
    config.auto_refresh_baseline = True
    store.set_baseline(DEFAULT_CHANNEL, store.baseline(), fetched_at=time.time() - 9999)
    fetched.clear()
    up.refresh_stale()
    assert fetched.wait(3)


def test_refresh_stale_disabled_by_config(config, store, fake_conn, log):
    config.auto_refresh_baseline = False
    store.set_baseline(DEFAULT_CHANNEL, store.baseline(), fetched_at=time.time() - 9999)
    up = make_upstream(config, store, log)
    up.refresh_stale()
    time.sleep(0.05)
    assert fake_conn.instances == []


def test_client_ssl_context_verifies_by_default_and_can_be_relaxed(config):
    ctx = client_ssl_context(config)
    import ssl

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    config.insecure_upstream = True
    ctx = client_ssl_context(config)
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


def test_pinned_https_connection_class_exists():
    assert issubclass(PinnedHTTPSConnection, upstream_mod.http.client.HTTPSConnection)
