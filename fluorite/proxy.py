"""The local TLS relay: SNI-aware interception of Roblox client settings."""

from __future__ import annotations

import os
import select
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .channels import parse_settings_path
from .http1 import (
    ConnectionClosed,
    HttpError,
    SocketBuffer,
    SocketTimeout,
    body_mode,
    build_response,
    error_response,
    parse_request_head,
    parse_response_head,
    split_authority,
    stream_body,
    wants_close,
)
from .upstream import client_ssl_context

MAX_HEAD = 65536
MAX_REQUEST_BODY = 16 * 1024 * 1024
MAX_CONNECTIONS = 256
TUNNEL_IDLE_SECONDS = 120


class ProxyError(RuntimeError):
    pass


@dataclass
class ProxyStats:
    started_at: float = 0.0
    active: int = 0
    connections: int = 0
    intercepted: int = 0
    forwarded: int = 0
    tunneled: int = 0
    errors: int = 0
    tls_failures: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    last_request: str = ""
    last_intercept_at: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def incr(self, field_name: str, amount: int = 1) -> None:
        with self._lock:
            setattr(self, field_name, getattr(self, field_name) + amount)

    def add_traffic(self, in_bytes: int = 0, out_bytes: int = 0) -> None:
        with self._lock:
            self.bytes_in += in_bytes
            self.bytes_out += out_bytes

    def mark_request(self, text: str, intercepted: bool = False) -> None:
        with self._lock:
            self.last_request = text
            if intercepted:
                self.last_intercept_at = time.time()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "started_at": self.started_at,
                "uptime_seconds": round(time.time() - self.started_at, 1)
                if self.started_at
                else 0.0,
                "active": self.active,
                "connections": self.connections,
                "intercepted": self.intercepted,
                "forwarded": self.forwarded,
                "tunneled": self.tunneled,
                "errors": self.errors,
                "tls_failures": self.tls_failures,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "last_request": self.last_request,
                "last_intercept_at": self.last_intercept_at,
            }


# ------------------------------------------------------------------ SNI parsing
def _handshake_bytes(data: bytes) -> bytes | None:
    hs = bytearray()
    pos = 0
    while pos + 5 <= len(data):
        content_type = data[pos]
        if content_type != 0x16:
            break
        rlen = int.from_bytes(data[pos + 3 : pos + 5], "big")
        if pos + 5 + rlen > len(data):
            break
        hs.extend(data[pos + 5 : pos + 5 + rlen])
        pos += 5 + rlen
    if not hs:
        return None
    return bytes(hs)


def parse_client_hello_sni(hs: bytes) -> str | None:
    """Extract the SNI hostname from a ClientHello handshake message."""
    try:
        if len(hs) < 4 + 2 + 32 + 1 or hs[0] != 0x01:
            return None
        hlen = int.from_bytes(hs[1:4], "big")
        end = min(len(hs), 4 + hlen)
        pos = 4 + 2 + 32
        if pos >= end:
            return None
        sid_len = hs[pos]
        pos += 1 + sid_len
        if pos + 2 > end:
            return None
        cs_len = int.from_bytes(hs[pos : pos + 2], "big")
        pos += 2 + cs_len
        if pos + 1 > end:
            return None
        comp_len = hs[pos]
        pos += 1 + comp_len
        if pos + 2 > end:
            return None
        ext_len = int.from_bytes(hs[pos : pos + 2], "big")
        pos += 2
        ext_end = min(end, pos + ext_len)
        while pos + 4 <= ext_end:
            etype = int.from_bytes(hs[pos : pos + 2], "big")
            elen = int.from_bytes(hs[pos + 2 : pos + 4], "big")
            pos += 4
            if etype == 0:
                if pos + 2 > ext_end:
                    return None
                list_len = int.from_bytes(hs[pos : pos + 2], "big")
                p = pos + 2
                list_end = min(ext_end, p + list_len)
                while p + 3 <= list_end:
                    ntype = hs[p]
                    nlen = int.from_bytes(hs[p + 1 : p + 3], "big")
                    p += 3
                    if p + nlen > list_end:
                        return None
                    if ntype == 0:
                        return hs[p : p + nlen].decode("ascii", "ignore").lower().rstrip(".")
                    p += nlen
                return None
            pos += elen
    except Exception:
        return None
    return None


def peek_sni(sock: socket.socket, timeout: float = 10.0) -> str | None:
    """Read the TLS ClientHello without consuming it and return its SNI."""
    deadline = time.monotonic() + timeout

    def peek(count: int) -> bytes:
        while time.monotonic() < deadline:
            try:
                data = sock.recv(count, socket.MSG_PEEK)
            except (socket.timeout, ssl.SSLWantReadError):
                return b""
            except OSError:
                return b""
            if len(data) >= count or not data:
                return data
            time.sleep(0.005)
        try:
            return sock.recv(count, socket.MSG_PEEK)
        except OSError:
            return b""

    first = peek(5)
    if len(first) < 5 or first[0] != 0x16:
        return None
    record_len = int.from_bytes(first[3:5], "big")
    total = 5 + record_len
    if total > 65536:
        return None
    while time.monotonic() < deadline:
        data = peek(total)
        if len(data) < total:
            if not data:
                return None
            time.sleep(0.005)
            continue
        hs = _handshake_bytes(data)
        if not hs:
            return None
        if len(hs) < 4:
            if total >= 131072:
                return None
            total = len(data) + 4096
            continue
        hlen = int.from_bytes(hs[1:4], "big")
        if hlen > 65535:
            return None
        if len(hs) < 4 + hlen:
            if total >= 131072:
                return None
            total = len(data) + 4096
            continue
        return parse_client_hello_sni(hs[: 4 + hlen])
    return None


# ------------------------------------------------------------------ upstream TCP
class _Upstream:
    def __init__(self, host: str, port: int, tls: bool, sock: socket.socket) -> None:
        self.host = host
        self.port = port
        self.tls = tls
        self.sock = sock
        self.buf = SocketBuffer(sock)

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read_head(self):
        raw = self.buf.read_until(b"\r\n\r\n", limit=MAX_HEAD, timeout=30)
        return parse_response_head(raw)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class InterceptProxy:
    def __init__(self, config, store, authority, resolver, upstream, log) -> None:
        self.config = config
        self.store = store
        self.authority = authority
        self.resolver = resolver
        self.upstream = upstream
        self.log = log
        self.stats = ProxyStats()
        self._intercept_hosts = {h.lower() for h in config.intercept_hosts}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._listeners: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._conns: set[socket.socket] = set()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._running = False
        self._port = 0
        self._ipv6 = False
        self._log_last: dict[str, float] = {}
        self._tls_log_last = 0.0

    # ----------------------------------------------------------------- lifecycle
    def start(self) -> dict:
        if self._running:
            return self.info()
        port = int(self.config.listen_port if self.config.mode == "hosts" else self.config.proxy_port)
        host = self.config.listen_host or "127.0.0.1"
        v4 = self._bind(socket.AF_INET, host, port, socket.AF_INET)
        actual_port = v4.getsockname()[1]
        listeners = [v4]
        ipv6 = False
        if self.config.listen_ipv6:
            try:
                v6 = self._bind(socket.AF_INET6, "::1", actual_port, socket.AF_INET6)
                listeners.append(v6)
                ipv6 = True
            except OSError:
                ipv6 = False
        self._listeners = listeners
        self._port = actual_port
        self._ipv6 = ipv6
        self._stop.clear()
        self._running = True
        self.stats = ProxyStats(started_at=time.time())
        self._threads = []
        for listener in listeners:
            thread = threading.Thread(
                target=self._accept_loop,
                args=(listener,),
                name="fluorite-accept",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        self.log.info(
            f"Proxy listening on {host}:{actual_port}"
            + (" (and [::1])" if ipv6 else "")
        )
        return self.info()

    def _bind(self, family: int, host: str, port: int, _family_const: int) -> socket.socket:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            else:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except (AttributeError, OSError):
                    pass
            if family == socket.AF_INET6:
                try:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                except (AttributeError, OSError):
                    pass
            sock.bind((host, port))
            sock.listen(128)
            sock.settimeout(0.5)
            return sock
        except OSError as exc:
            sock.close()
            raise ProxyError(
                f"cannot listen on {host}:{port} — {exc}"
                + (
                    " (run as administrator/root, or use --mode proxy)"
                    if port < 1024
                    else ""
                )
            ) from exc

    def stop(self) -> None:
        if not self._running:
            return
        self._stop.set()
        for listener in self._listeners:
            try:
                listener.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=1.5)
        self._listeners.clear()
        self._threads.clear()
        with self._lock:
            self._conns.clear()
            self.stats.active = 0
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    @property
    def ipv6_active(self) -> bool:
        return self._ipv6

    def info(self) -> dict:
        return {
            "running": self._running,
            "host": self.config.listen_host,
            "port": self._port,
            "ipv6": self._ipv6,
            "mode": self.config.mode,
            "stats": self.stats.snapshot(),
        }

    # ------------------------------------------------------------------- accept
    def _accept_loop(self, listener: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._stop.is_set():
                try:
                    conn.close()
                except OSError:
                    pass
                break
            thread = threading.Thread(
                target=self._handle_conn, args=(conn, addr), name="fluorite-conn", daemon=True
            )
            thread.start()

    def _handle_conn(self, conn: socket.socket, addr) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                conn.close()
            except OSError:
                pass
            return
        with self._lock:
            self._conns.add(conn)
            self.stats.active += 1
            self.stats.connections += 1
        try:
            conn.settimeout(15)
            try:
                first = conn.recv(1, socket.MSG_PEEK)
            except (socket.timeout, ssl.SSLError):
                return
            except OSError:
                return
            if not first:
                return
            if first == b"\x16":
                self._handle_tls(conn)
            else:
                self._handle_plain(conn)
        except ssl.SSLError as exc:
            self.stats.incr("tls_failures")
            self._log_tls_failure(exc)
        except (ConnectionClosed, SocketTimeout, ConnectionResetError, BrokenPipeError,
                ConnectionAbortedError, TimeoutError):
            pass
        except OSError:
            pass
        except Exception as exc:  # never let a connection kill the thread silently
            self.stats.incr("errors")
            self.log.debug(f"connection error from {addr}: {exc}")
        finally:
            with self._lock:
                self._conns.discard(conn)
                self.stats.active = max(0, self.stats.active - 1)
            try:
                conn.close()
            except OSError:
                pass
            self._slots.release()

    def _log_tls_failure(self, exc: Exception) -> None:
        now = time.time()
        if now - self._tls_log_last < 10:
            return
        self._tls_log_last = now
        self.log.warn(
            f"TLS handshake failed ({exc}). If Roblox is the client, its CA bundle "
            "may not include the Fluorite CA yet — run 'fluorite doctor'."
        )

    # --------------------------------------------------------------------- TLS
    def _wrap_tls(self, conn: socket.socket, host: str) -> ssl.SSLSocket:
        ctx = self.authority.server_context(host)
        conn.settimeout(15)
        return ctx.wrap_socket(conn, server_side=True)

    def _handle_tls(self, conn: socket.socket) -> None:
        sni = peek_sni(conn, timeout=10.0)
        if not sni:
            return
        if not self._is_intercepted_host(sni):
            self._tunnel(conn, sni, 443)
            return
        tls = self._wrap_tls(conn, sni)
        try:
            self._serve_http(tls, sni, tls_mode=True, default_port=443)
        finally:
            try:
                tls.close()
            except OSError:
                pass

    # ------------------------------------------------------------------- plain
    def _handle_plain(self, conn: socket.socket) -> None:
        buf = SocketBuffer(conn)
        raw = buf.read_until(b"\r\n\r\n", limit=MAX_HEAD, timeout=15)
        try:
            req = parse_request_head(raw)
        except HttpError:
            try:
                conn.sendall(error_response(400, "Bad Request", "malformed request"))
            except OSError:
                pass
            return
        if req.method == "CONNECT":
            host, port = split_authority(req.target, 443)
            host = host.lower().rstrip(".")
            conn.sendall(
                b"HTTP/1.1 200 Connection Established\r\nProxy-Agent: Fluorite\r\n\r\n"
            )
            if self._is_intercepted_host(host):
                tls = self._wrap_tls(conn, host)
                try:
                    self._serve_http(tls, host, tls_mode=True, default_port=443)
                finally:
                    try:
                        tls.close()
                    except OSError:
                        pass
            else:
                self._tunnel(conn, host, port)
            return
        host = self._request_host(req, "")
        if not host:
            conn.sendall(error_response(400, "Bad Request", "missing Host header"))
            return
        self._serve_http(
            conn, host, tls_mode=False, default_port=80, first_raw=raw, client_buf=buf
        )

    # ------------------------------------------------------------------- relay
    def _tunnel(self, client: socket.socket, host: str, port: int) -> None:
        try:
            ip = self.resolver.resolve_one(host)
            remote = socket.create_connection((ip, int(port)), timeout=10)
        except Exception as exc:
            self.stats.incr("errors")
            self.log.warn(f"Tunnel to {host}:{port} failed: {exc}")
            try:
                client.sendall(error_response(502, "Bad Gateway", "upstream connect failed"))
            except OSError:
                pass
            return
        self.stats.incr("tunneled")
        self.stats.mark_request(f"TUNNEL {host}:{port}")
        try:
            self._relay(client, remote)
        finally:
            try:
                remote.close()
            except OSError:
                pass

    def _relay(self, a: socket.socket, b: socket.socket) -> None:
        for sock in (a, b):
            try:
                sock.settimeout(30)
            except OSError:
                pass
        sockets = [a, b]
        last_activity = time.monotonic()
        while not self._stop.is_set():
            try:
                readable, _, _ = select.select(sockets, [], [], 1.0)
            except (OSError, ValueError):
                return
            if not readable:
                if time.monotonic() - last_activity > TUNNEL_IDLE_SECONDS:
                    return
                continue
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except (socket.timeout, OSError):
                    return
                if not data:
                    return
                other = b if sock is a else a
                try:
                    other.sendall(data)
                except OSError:
                    return
                last_activity = time.monotonic()
                self.stats.add_traffic(len(data), len(data))

    # --------------------------------------------------------------------- HTTP
    def _is_intercepted_host(self, host: str) -> bool:
        return (host or "").lower().rstrip(".") in self._intercept_hosts

    @staticmethod
    def _host_only(value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        if value.startswith("["):
            return value[1:].split("]", 1)[0].lower().rstrip(".")
        return value.split(":", 1)[0].lower().rstrip(".")

    def _request_host(self, req, default_host: str | None) -> str:
        if req.target.startswith(("http://", "https://")):
            try:
                host = urlsplit(req.target).hostname or ""
                if host:
                    return host.lower().rstrip(".")
            except ValueError:
                pass
        header = req.headers.get("host")
        if header:
            return self._host_only(header)
        return (default_host or "").lower().rstrip(".")

    def _is_settings_request(self, req, host: str) -> bool:
        if req.method not in ("GET", "HEAD", "OPTIONS", "POST"):
            return False
        if not self._is_intercepted_host(host):
            return False
        return parse_settings_path(req.path) is not None

    def _serve_http(
        self,
        sock: socket.socket,
        sni: str,
        *,
        tls_mode: bool,
        default_port: int,
        first_raw: bytes | None = None,
        client_buf: SocketBuffer | None = None,
    ) -> None:
        buf = client_buf or SocketBuffer(sock)
        upstream: _Upstream | None = None
        try:
            while not self._stop.is_set():
                if first_raw is not None:
                    raw = first_raw
                    first_raw = None
                else:
                    try:
                        raw = buf.read_until(
                            b"\r\n\r\n",
                            limit=MAX_HEAD,
                            timeout=float(self.config.keep_alive_timeout),
                        )
                    except (ConnectionClosed, SocketTimeout):
                        break
                    except HttpError:
                        break
                try:
                    req = parse_request_head(raw)
                except HttpError:
                    try:
                        sock.sendall(error_response(400, "Bad Request", "malformed request"))
                    except OSError:
                        pass
                    break
                self.stats.add_traffic(in_bytes=len(raw))
                host = self._request_host(req, sni)
                close_client = wants_close(req.headers, req.version)

                if self._is_settings_request(req, host):
                    parsed = parse_settings_path(req.path)
                    assert parsed is not None
                    _channel, key = parsed
                    self.upstream.ensure(key)
                    body = self.store.payload(key)
                    keep = not close_client
                    headers = [
                        ("Content-Type", "application/json; charset=utf-8"),
                        ("Content-Length", str(len(body))),
                        ("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0"),
                        ("Pragma", "no-cache"),
                        ("X-Fluorite", "1"),
                        ("Server", "Fluorite"),
                        (
                            "Connection",
                            "keep-alive" if keep else "close",
                        ),
                    ]
                    response = build_response(
                        200,
                        "OK",
                        headers,
                        body,
                        include_body=req.method != "HEAD",
                    )
                    try:
                        sock.sendall(response)
                    except OSError:
                        break
                    self.stats.incr("intercepted")
                    self.stats.add_traffic(out_bytes=len(response))
                    self.stats.mark_request(
                        f"{req.method} {host}{req.path}", intercepted=True
                    )
                    self._log_settings(req, host, len(body))
                    if close_client:
                        break
                    continue

                tls_upstream = tls_mode or req.target.lower().startswith("https://")
                if tls_upstream:
                    port = int(getattr(self.config, "upstream_https_port", 443))
                else:
                    port = int(getattr(self.config, "upstream_http_port", 80))
                try:
                    upstream, close_client = self._forward(
                        sock,
                        buf,
                        req,
                        raw,
                        host,
                        port,
                        tls_upstream,
                        upstream,
                    )
                except Exception as exc:
                    upstream, close_client = self._fail(sock, upstream, host, exc)
                if close_client:
                    break
        finally:
            if upstream is not None:
                upstream.close()

    def _log_settings(self, req, host: str, size: int) -> None:
        now = time.time()
        last = self._log_last.get(req.path, 0.0)
        if now - last < 2.0:
            return
        self._log_last[req.path] = now
        self.log.net(f"SETTINGS {req.method} {host}{req.path} -> {size:,} bytes")

    def _open_upstream(self, host: str, port: int, use_tls: bool) -> _Upstream:
        ip = self.resolver.resolve_one(host)
        raw = socket.create_connection((ip, int(port)), timeout=10)
        try:
            raw.settimeout(30)
            if use_tls:
                ctx = client_ssl_context(self.config)
                sock: socket.socket = ctx.wrap_socket(raw, server_hostname=host)
                sock.settimeout(30)
            else:
                sock = raw
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            raise
        return _Upstream(host, int(port), use_tls, sock)

    def _forward(
        self,
        client: socket.socket,
        client_buf: SocketBuffer,
        req,
        raw: bytes,
        host: str,
        port: int,
        use_tls: bool,
        upstream: _Upstream | None,
    ) -> tuple[_Upstream | None, bool]:
        if req.target.startswith(("http://", "https://")):
            # RFC 7230: an origin server expects origin-form, not absolute-form.
            target = req.path + (f"?{req.query}" if req.query else "")
            first_end = raw.find(b"\r\n")
            if first_end > 0:
                raw = (
                    f"{req.method} {target} {req.version}".encode("latin-1")
                    + raw[first_end:]
                )
        method = req.method
        close_client = wants_close(req.headers, req.version)
        try:
            mode, length = body_mode(req.headers, is_request=True, method=method)
        except HttpError as exc:
            try:
                client.sendall(error_response(400, "Bad Request", str(exc)))
            except OSError:
                pass
            return upstream, True
        if mode == "length" and (length or 0) > MAX_REQUEST_BODY:
            try:
                client.sendall(error_response(413, "Payload Too Large", "request body too large"))
            except OSError:
                pass
            return upstream, True

        if upstream is not None and (upstream.host != host or upstream.tls != use_tls or upstream.port != port):
            upstream.close()
            upstream = None

        expect_continue = (req.headers.get("expect") or "").lower().startswith("100-continue")

        # Buffer the request body up front so a dead keep-alive connection can be retried.
        body = b""
        if not expect_continue:
            try:
                body = client_buf.read_body(mode, length, limit=MAX_REQUEST_BODY)
            except (SocketTimeout, ConnectionClosed, HttpError) as exc:
                self.stats.incr("errors")
                self.log.debug(f"could not read request body from client: {exc}")
                return upstream, True

        response_head = None
        for attempt in (0, 1):
            try:
                if upstream is None:
                    upstream = self._open_upstream(host, port, use_tls)
                if expect_continue and mode != "none":
                    upstream.send(raw)
                    response_head = upstream.read_head()
                    if response_head.status == 100 and attempt == 0:
                        try:
                            client.sendall(response_head.raw)
                        except OSError:
                            return upstream, True
                        body = client_buf.read_body(mode, length, limit=MAX_REQUEST_BODY)
                        upstream.send(body)
                        response_head = upstream.read_head()
                        close_client = True
                    elif response_head.status == 100:
                        client.sendall(response_head.raw)
                        upstream.send(body)
                        response_head = upstream.read_head()
                    else:
                        # Upstream answered before reading the body; the unread
                        # body would desync keep-alive, so close this connection.
                        close_client = True
                else:
                    upstream.send(raw + body)
                    response_head = upstream.read_head()
                break
            except (ConnectionClosed, SocketTimeout, ConnectionResetError, BrokenPipeError,
                    ssl.SSLError, OSError) as exc:
                if upstream is not None:
                    upstream.close()
                upstream = None
                if attempt == 0 and not expect_continue:
                    self.log.debug(f"upstream {host} dropped, retrying once: {exc}")
                    continue
                raise
        assert response_head is not None

        try:
            client.sendall(response_head.raw)
        except OSError:
            if upstream:
                upstream.close()
            return None, True
        self.stats.add_traffic(out_bytes=len(response_head.raw))

        rmode, rlength = body_mode(
            response_head.headers,
            is_request=False,
            status=response_head.status,
            method=method,
        )
        try:
            sent = stream_body(
                upstream.buf, client, rmode, rlength, timeout=30
            )
            self.stats.add_traffic(out_bytes=sent)
        except (ConnectionClosed, SocketTimeout, HttpError, OSError) as exc:
            self.stats.incr("errors")
            self.log.debug(f"response stream from {host} ended early: {exc}")
            if upstream is not None:
                upstream.close()
            return None, True

        if wants_close(response_head.headers, response_head.version):
            upstream.close()
            upstream = None

        self.stats.incr("forwarded")
        self.stats.mark_request(f"{method} {host}{req.path}")
        self.log.debug(f"FORWARD {method} {host}{req.path} -> {response_head.status}")
        return upstream, close_client

    # Called on error paths so _forward can signal a hard failure.
    def _fail(self, client: socket.socket, upstream: _Upstream | None, host: str, exc: Exception):
        self.stats.incr("errors")
        self.log.warn(f"forward to {host} failed: {exc}")
        if upstream is not None:
            upstream.close()
        try:
            client.sendall(error_response(502, "Bad Gateway", "upstream request failed"))
        except OSError:
            pass
        return None, True
