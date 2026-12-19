from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fluorite.channels import DEFAULT_CHANNEL
from fluorite.http1 import (
    SocketBuffer,
    body_mode,
    parse_response_head,
)
from fluorite.proxy import InterceptProxy

from .conftest import FakeUpstream, LocalResolver, free_port

CDN = "clientsettingscdn.roblox.com"
ALT = "clientsettings.roblox.com"


class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence test server
        pass

    def _send_bytes(self, status: int, body: bytes, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):  # noqa: N802
        self._send_bytes(200, b"head-body")

    def do_GET(self):  # noqa: N802
        seen = self.server.seen  # type: ignore[attr-defined]
        seen.append((self.command, self.path, dict(self.headers)))
        if self.path.startswith("/chunked"):
            parts = [b"hello-", b"chunked-", b"world"]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in parts:
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.path.startswith("/hello"):
            self._send_bytes(200, b"hello from origin", {"X-Origin": "yes"})
            return
        if self.path.startswith("/closing"):
            self._send_bytes(200, b"closing", {"Connection": "close"})
            self.close_connection = True
            return
        self._send_bytes(404, b"origin not found")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.seen.append((self.command, self.path, dict(self.headers)))  # type: ignore[attr-defined]
        self._send_bytes(200, b"echo:" + body)


def _make_http_server(ssl_context: ssl.SSLContext | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    server.daemon_threads = True
    server.seen = []  # type: ignore[attr-defined]
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class Origins:
    def __init__(self, authority):
        self.http = _make_http_server()
        self.https = _make_http_server(authority.server_context(CDN))
        self.http_port = self.http.server_address[1]
        self.https_port = self.https.server_address[1]

    def close(self):
        for server in (self.http, self.https):
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass


@pytest.fixture()
def origins(authority):
    o = Origins(authority)
    try:
        yield o
    finally:
        o.close()


def _start_proxy(config, store, authority, log, origins, resolver=None, upstream=None):
    config.upstream_http_port = origins.http_port
    config.upstream_https_port = origins.https_port
    config.insecure_upstream = True  # test origin cert is ours; verification is covered elsewhere
    resolver = resolver or LocalResolver("127.0.0.1")
    upstream = upstream or FakeUpstream()
    proxy = InterceptProxy(config, store, authority, resolver, upstream, log)
    info = proxy.start()
    return proxy, int(info["port"]), resolver, upstream



def _wait_stat(proxy, key: str, expected: int, timeout: float = 3.0) -> None:
    """Wait briefly: the proxy updates its counters after the client got the bytes."""
    deadline = time.time() + timeout
    snapshot = proxy.stats.snapshot()
    while snapshot.get(key) != expected and time.time() < deadline:
        time.sleep(0.01)
        snapshot = proxy.stats.snapshot()
    assert snapshot.get(key) == expected, snapshot


def _tls_to_proxy(port: int, host: str, authority, timeout: float = 5.0) -> ssl.SSLSocket:
    ctx = ssl.create_default_context(cafile=str(authority.ca_cert_path))
    raw = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        tls = ctx.wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    tls.settimeout(timeout)
    return tls


def _read_response(sock, buf: SocketBuffer, method: str = "GET"):
    head_raw = buf.read_until(b"\r\n\r\n", limit=65536, timeout=5)
    head = parse_response_head(head_raw)
    mode, length = body_mode(
        head.headers, is_request=False, status=head.status, method=method
    )
    if mode == "none":
        return head, b""
    return head, buf.read_body(mode, length, limit=2 * 1024 * 1024, timeout=5)


def test_settings_intercept_tls_keepalive_head_and_headers(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    store.set_pin("FFlagPinned", "True")
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        buf = SocketBuffer(tls)
        tls.sendall(
            f"GET /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
            f"Host: {CDN}\r\nConnection: keep-alive\r\nAccept: application/json\r\n\r\n".encode()
        )
        head, body = _read_response(tls, buf)
        assert head.status == 200
        assert head.headers.get("content-type") == "application/json; charset=utf-8"
        assert int(head.headers.get("content-length")) == len(body)
        assert "no-store" in head.headers.get("cache-control")
        assert head.headers.get("x-signature-ed25519") is None
        assert head.headers.get("x-fluorite") == "1"
        assert head.headers.get("connection") == "keep-alive"
        data = json.loads(body)
        settings = data["applicationSettings"]
        assert settings["FFlagExample"] == "True"
        assert settings["FIntExample"] == "42"
        assert settings["FFlagPinned"] == "True"
        assert settings["DFIntSecondsBetweenDynamicVariableReloading"] == "1"
        assert head.headers.get("x-origin") is None
        assert upstream.ensured == [DEFAULT_CHANNEL]
        assert origins.https.seen == []  # never forwarded to the real origin

        # Second request on the same TLS connection (keep-alive).
        tls.sendall(
            f"HEAD /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
            f"Host: {ALT}\r\nConnection: close\r\n\r\n".encode()
        )
        head2 = parse_response_head(buf.read_until(b"\r\n\r\n", limit=65536, timeout=5))
        assert head2.status == 200
        assert int(head2.headers.get("content-length")) > 100
        assert head2.headers.get("connection") == "close"
        tls.settimeout(3)
        try:
            trailing = tls.recv(16)
        except (ssl.SSLError, OSError):
            trailing = b""
        assert trailing == b""  # HEAD has no body and connection closes
        assert upstream.ensured == [DEFAULT_CHANNEL, DEFAULT_CHANNEL]
        _wait_stat(proxy, "intercepted", 2)
        stats = proxy.stats.snapshot()
        assert stats["errors"] == 0
        tls.close()
    finally:
        proxy.stop()
    assert proxy.info()["running"] is False


def test_settings_path_variants_and_channels(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    store.set_baseline(
        "PCDesktopClient/bucket/zflag", {"FFlagZFlag": "True"}, source="test"
    )
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        buf = SocketBuffer(tls)
        cases = [
            ("/settings/application/PCDesktopClient", "FFlagExample"),
            ("/v2/settings/application/PCDesktopClient?foo=bar", "FFlagExample"),
            ("/v2/settings/application/PCDesktopClient/bucket/zflag", "FFlagZFlag"),
            ("/v2/settings-compressed/application/PCDesktopClient", "FFlagExample"),
            ("/settings-compressed/application/PCDesktopClient/", "FFlagExample"),
        ]
        for index, (path, expected_flag) in enumerate(cases):
            conn_header = "close" if index == len(cases) - 1 else "keep-alive"
            tls.sendall(
                f"GET {path} HTTP/1.1\r\nHost: {CDN}\r\nConnection: {conn_header}\r\n\r\n".encode()
            )
            head, body = _read_response(tls, buf)
            assert head.status == 200, path
            settings = json.loads(body)["applicationSettings"]
            assert settings[expected_flag] == "True", path
            assert settings["DFIntSecondsBetweenDynamicVariableReloading"] == "1"

        assert "PCDesktopClient/bucket/zflag" in upstream.ensured
        assert upstream.ensured.count(DEFAULT_CHANNEL) >= 3
        tls.close()
    finally:
        proxy.stop()


def test_plaintext_absolute_form_forwarded_to_http_origin(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                b"GET http://other.example/hello?x=1 HTTP/1.1\r\n"
                b"Host: other.example\r\n"
                b"Connection: close\r\n\r\n"
            )
            buf = SocketBuffer(sock)
            head, body = _read_response(sock, buf)
        assert head.status == 200
        assert body == b"hello from origin"
        assert head.headers.get("x-origin") == "yes"
        method, path, headers = origins.http.seen[-1]
        assert method == "GET" and path == "/hello?x=1"
        assert headers.get("Host") == "other.example"
        _wait_stat(proxy, "forwarded", 1)
    finally:
        proxy.stop()


def test_tls_forwarding_chunked_and_post_body(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        buf = SocketBuffer(tls)

        tls.sendall(
            f"GET /chunked HTTP/1.1\r\nHost: {CDN}\r\nConnection: keep-alive\r\n\r\n".encode()
        )
        head, raw_body = _read_response(tls, buf)
        assert head.status == 200
        assert (head.headers.get("transfer-encoding") or "").lower() == "chunked"
        assert raw_body.endswith(b"0\r\n\r\n")
        for piece in (b"hello-", b"chunked-", b"world"):
            assert piece in raw_body
        assert head.headers.get("x-fluorite") is None

        body = b"payload-123"
        tls.sendall(
            f"POST /echo HTTP/1.1\r\nHost: {CDN}\r\nConnection: close\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        head2, body2 = _read_response(tls, buf)
        assert head2.status == 200
        assert body2 == b"echo:payload-123"
        tls.close()

        methods = [(m, p) for m, p, _ in origins.https.seen]
        assert methods == [("GET", "/chunked"), ("POST", "/echo")]
        _wait_stat(proxy, "forwarded", 2)
        stats = proxy.stats.snapshot()
        assert stats["intercepted"] == 0
    finally:
        proxy.stop()


def test_expect_100_continue_is_relayed(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        buf = SocketBuffer(tls)
        payload = b"continued-body"
        tls.sendall(
            f"POST /echo HTTP/1.1\r\nHost: {CDN}\r\nConnection: keep-alive\r\n"
            f"Expect: 100-continue\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
        )
        intermediate = parse_response_head(
            buf.read_until(b"\r\n\r\n", limit=65536, timeout=5)
        )
        assert intermediate.status == 100
        tls.sendall(payload)
        final, body = _read_response(tls, buf)
        assert final.status == 200
        assert body == b"echo:continued-body"
        tls.close()
        _wait_stat(proxy, "forwarded", 1)
    finally:
        proxy.stop()


def test_connect_tunnel_for_non_intercepted_host(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    echo = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo.bind(("127.0.0.1", 0))
    echo.listen(1)
    echo.settimeout(5)
    echo_port = echo.getsockname()[1]

    def echo_server():
        try:
            conn, _ = echo.accept()
            with conn:
                conn.settimeout(5)
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    conn.sendall(data)
        except Exception:
            pass

    thread = threading.Thread(target=echo_server, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(
                f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode()
            )
            response = sock.recv(4096)
            assert response.startswith(b"HTTP/1.1 200 Connection Established")
            assert response.endswith(b"\r\n\r\n")
            sock.sendall(b"ping-through-tunnel")
            assert sock.recv(4096) == b"ping-through-tunnel"
        thread.join(timeout=2)
        _wait_stat(proxy, "tunneled", 1)
    finally:
        echo.close()
        proxy.stop()


def test_connect_intercepted_host_gets_mitm_and_forwards(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        raw = socket.create_connection(("127.0.0.1", port), timeout=5)
        raw.sendall(
            f"CONNECT {CDN}:443 HTTP/1.1\r\nHost: {CDN}:443\r\n\r\n".encode()
        )
        assert raw.recv(4096).startswith(b"HTTP/1.1 200 Connection Established")

        ctx = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        tls = ctx.wrap_socket(raw, server_hostname=CDN)
        tls.settimeout(5)
        buf = SocketBuffer(tls)
        tls.sendall(
            f"GET /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
            f"Host: {CDN}\r\nConnection: keep-alive\r\n\r\n".encode()
        )
        head, body = _read_response(tls, buf)
        assert head.status == 200
        assert json.loads(body)["applicationSettings"]["FFlagExample"] == "True"

        # The same MITM connection still forwards non-settings traffic.
        tls.sendall(
            f"GET /hello HTTP/1.1\r\nHost: {CDN}\r\nConnection: close\r\n\r\n".encode()
        )
        head2, body2 = _read_response(tls, buf)
        assert head2.status == 200 and body2 == b"hello from origin"
        tls.close()
        _wait_stat(proxy, "intercepted", 1)
        _wait_stat(proxy, "forwarded", 1)
    finally:
        proxy.stop()


def test_unreachable_upstream_returns_502(config, store, authority, log, origins):
    config.upstream_http_port = free_port()  # nothing listens here
    config.insecure_upstream = True
    proxy = InterceptProxy(
        config, store, authority, LocalResolver("127.0.0.1"), FakeUpstream(), log
    )
    port = int(proxy.start()["port"])
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(
                b"GET http://down.example/hello HTTP/1.1\r\n"
                b"Host: down.example\r\nConnection: close\r\n\r\n"
            )
            buf = SocketBuffer(sock)
            head, body = _read_response(sock, buf)
        assert head.status == 502
        assert b"upstream request failed" in body
        _wait_stat(proxy, "errors", 1)
        assert proxy.stats.snapshot()["forwarded"] == 0
    finally:
        proxy.stop()


def test_upstream_close_does_not_break_next_client_request(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        buf = SocketBuffer(tls)
        tls.sendall(
            f"GET /closing HTTP/1.1\r\nHost: {CDN}\r\nConnection: keep-alive\r\n\r\n".encode()
        )
        head, body = _read_response(tls, buf)
        assert head.status == 200 and body == b"closing"
        assert (head.headers.get("connection") or "").lower() == "close"
        # Even though upstream closed, the client connection can make a new request.
        tls.sendall(
            f"GET /hello HTTP/1.1\r\nHost: {CDN}\r\nConnection: close\r\n\r\n".encode()
        )
        head2, body2 = _read_response(tls, buf)
        assert head2.status == 200 and body2 == b"hello from origin"
        tls.close()
        _wait_stat(proxy, "forwarded", 2)
    finally:
        proxy.stop()


def test_malformed_request_gets_400(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(b"BOGUS\r\n\r\n")
            data = sock.recv(4096)
        assert data.startswith(b"HTTP/1.1 400 Bad Request")
    finally:
        proxy.stop()


def test_settings_post_is_answered_without_forwarding(config, store, authority, log, origins):
    proxy, port, resolver, upstream = _start_proxy(config, store, authority, log, origins)
    try:
        tls = _tls_to_proxy(port, CDN, authority)
        # A POST with a body to a settings path must not desync the connection:
        # the proxy answers directly and leaves the body unread, so it closes.
        tls.sendall(
            f"POST /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
            f"Host: {CDN}\r\nConnection: keep-alive\r\nContent-Length: 3\r\n\r\nabc".encode()
        )
        buf = SocketBuffer(tls)
        head, body = _read_response(tls, buf, method="POST")
        assert head.status == 200
        assert json.loads(body)["applicationSettings"]["FFlagExample"] == "True"
        tls.close()
        _wait_stat(proxy, "intercepted", 1)
        assert origins.https.seen == []
    finally:
        proxy.stop()
