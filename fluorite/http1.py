"""Minimal, careful HTTP/1.1 parsing and streaming helpers."""

from __future__ import annotations

import socket
from dataclasses import dataclass, field


class HttpError(RuntimeError):
    pass


class ConnectionClosed(HttpError):
    pass


class SocketTimeout(HttpError):
    pass


class Headers:
    """Ordered, case-insensitive header collection."""

    __slots__ = ("_items",)

    def __init__(self, items: list[tuple[str, str]] | None = None) -> None:
        self._items: list[tuple[str, str]] = list(items or [])

    # ------------------------------------------------------------------ access
    def get(self, name: str, default: str | None = None) -> str | None:
        lowered = name.lower()
        for key, value in self._items:
            if key.lower() == lowered:
                return value
        return default

    def get_all(self, name: str) -> list[str]:
        lowered = name.lower()
        return [value for key, value in self._items if key.lower() == lowered]

    def has(self, name: str) -> bool:
        return self.get(name) is not None

    def items(self) -> list[tuple[str, str]]:
        return list(self._items)

    # ------------------------------------------------------------------ mutate
    def set(self, name: str, value: str) -> None:
        lowered = name.lower()
        self._items = [(k, v) for k, v in self._items if k.lower() != lowered]
        self._items.append((name, value))

    def add(self, name: str, value: str) -> None:
        self._items.append((name, value))

    def remove(self, name: str) -> None:
        lowered = name.lower()
        self._items = [(k, v) for k, v in self._items if k.lower() != lowered]

    def copy(self) -> "Headers":
        return Headers(self._items)

    def to_bytes(self) -> bytes:
        return b"".join(
            f"{key}: {value}\r\n".encode("latin-1", "replace")
            for key, value in self._items
        )

    def __iter__(self):
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: Headers
    raw: bytes = b""

    @property
    def path(self) -> str:
        target = self.target
        if target.startswith(("http://", "https://")):
            from urllib.parse import urlsplit

            parts = urlsplit(target)
            return parts.path or "/"
        return target.split("?", 1)[0].split("#", 1)[0] or "/"

    @property
    def query(self) -> str:
        target = self.target
        if "?" not in target:
            return ""
        return target.split("?", 1)[1]


@dataclass
class Response:
    version: str
    status: int
    reason: str
    headers: Headers
    raw: bytes = b""


def _split_head(raw: bytes) -> list[str]:
    text = raw.decode("latin-1", "replace")
    return text.replace("\r\n", "\n").split("\n")


def parse_request_head(raw: bytes) -> Request:
    if b"\r\n\r\n" not in raw:
        raise HttpError("incomplete request head")
    lines = _split_head(raw.split(b"\r\n\r\n", 1)[0])
    if not lines or not lines[0]:
        raise HttpError("empty request line")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        raise HttpError(f"malformed request line: {lines[0]!r}")
    method = parts[0].upper()
    target = parts[1]
    version = parts[2] if len(parts) > 2 else "HTTP/1.0"
    headers = Headers()
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t" and headers._items:  # obsolete line folding
            key, value = headers._items[-1]
            headers._items[-1] = (key, f"{value} {line.strip()}")
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers.add(key.strip(), value.strip())
    return Request(method, target, version, headers, raw)


def parse_response_head(raw: bytes) -> Response:
    if b"\r\n\r\n" not in raw:
        raise HttpError("incomplete response head")
    lines = _split_head(raw.split(b"\r\n\r\n", 1)[0])
    if not lines or not lines[0]:
        raise HttpError("empty status line")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise HttpError(f"malformed status line: {lines[0]!r}")
    version = parts[0]
    status = int(parts[1])
    reason = parts[2] if len(parts) > 2 else ""
    headers = Headers()
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers.add(key.strip(), value.strip())
    return Response(version, status, reason, headers, raw)


def body_mode(
    headers: Headers,
    *,
    is_request: bool,
    status: int | None = None,
    method: str | None = None,
) -> tuple[str, int | None]:
    """Return ("none"|"length"|"chunked", length)."""
    if not is_request:
        if method and method.upper() == "HEAD":
            return "none", 0
        if status is not None and (100 <= status < 200 or status in (204, 304)):
            return "none", 0
    transfer = (headers.get("transfer-encoding") or "").lower()
    if "chunked" in transfer:
        return "chunked", None
    length_header = headers.get("content-length")
    if length_header is not None:
        try:
            length = int(length_header.strip())
        except ValueError as exc:
            raise HttpError(f"invalid Content-Length: {length_header!r}") from exc
        if length < 0:
            raise HttpError("negative Content-Length")
        return "length", length
    return "none", 0


def wants_close(headers: Headers, version: str) -> bool:
    connection = (headers.get("connection") or "").lower()
    if "close" in connection:
        return True
    if version.upper() == "HTTP/1.0" and "keep-alive" not in connection:
        return True
    return False


def split_authority(target: str, default_port: int = 443) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):  # IPv6 literal
        host, _, rest = target[1:].partition("]")
        port = default_port
        if rest.startswith(":"):
            try:
                port = int(rest[1:])
            except ValueError:
                port = default_port
        return host, port
    if ":" in target:
        host, port_text = target.rsplit(":", 1)
        try:
            return host, int(port_text)
        except ValueError:
            return target, default_port
    return target, default_port


class SocketBuffer:
    """Buffered reader for a blocking socket."""

    def __init__(self, sock: socket.socket, chunk_size: int = 65536) -> None:
        self.sock = sock
        self.chunk_size = chunk_size
        self._buf = bytearray()

    # ------------------------------------------------------------------ basics
    @property
    def pending(self) -> bytes:
        return bytes(self._buf)

    def _recv(self, timeout: float | None) -> bytes:
        old_timeout = self.sock.gettimeout()
        try:
            if timeout is not None:
                self.sock.settimeout(timeout)
            try:
                data = self.sock.recv(self.chunk_size)
            except socket.timeout as exc:
                raise SocketTimeout("socket read timed out") from exc
            except (ConnectionResetError, BrokenPipeError, OSError) as exc:
                raise ConnectionClosed(str(exc)) from exc
        finally:
            try:
                self.sock.settimeout(old_timeout)
            except OSError:
                pass
        if not data:
            raise ConnectionClosed("peer closed the connection")
        return data

    def read_until(
        self, marker: bytes, limit: int = 65536, timeout: float | None = 30
    ) -> bytes:
        while True:
            index = self._buf.find(marker)
            if index != -1:
                end = index + len(marker)
                result = bytes(self._buf[:end])
                del self._buf[:end]
                return result
            if len(self._buf) > limit:
                raise HttpError(f"header exceeds {limit} bytes")
            self._buf.extend(self._recv(timeout))

    def read_exact(self, count: int, timeout: float | None = 30) -> bytes:
        while len(self._buf) < count:
            self._buf.extend(self._recv(timeout))
        result = bytes(self._buf[:count])
        del self._buf[:count]
        return result

    def read_line(self, limit: int = 8192, timeout: float | None = 30) -> bytes:
        return self.read_until(b"\r\n", limit=limit, timeout=timeout)

    # ------------------------------------------------------------------- bodies
    def read_chunked_raw(self, limit: int = 16 * 1024 * 1024, timeout: float | None = 30) -> bytes:
        output = bytearray()
        while True:
            line = self.read_line(timeout=timeout)
            output.extend(line)
            size_text = line.split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError as exc:
                raise HttpError(f"bad chunk size: {size_text!r}") from exc
            if size == 0:
                while True:
                    trailer = self.read_line(timeout=timeout)
                    output.extend(trailer)
                    if trailer in (b"\r\n", b"\n"):
                        return bytes(output)
            output.extend(self.read_exact(size, timeout=timeout))
            output.extend(self.read_exact(2, timeout=timeout))
            if len(output) > limit:
                raise HttpError(f"chunked body exceeds {limit} bytes")

    def read_body(
        self,
        mode: str,
        length: int | None,
        limit: int = 16 * 1024 * 1024,
        timeout: float | None = 30,
    ) -> bytes:
        if mode == "none":
            return b""
        if mode == "length":
            assert length is not None
            if length > limit:
                raise HttpError(f"body exceeds {limit} bytes")
            return self.read_exact(length, timeout=timeout)
        return self.read_chunked_raw(limit=limit, timeout=timeout)


def stream_chunked(
    source: SocketBuffer,
    destination: socket.socket,
    limit: int = 64 * 1024 * 1024,
    timeout: float | None = 30,
) -> int:
    sent = 0
    while True:
        line = source.read_line(timeout=timeout)
        destination.sendall(line)
        sent += len(line)
        size_text = line.split(b";", 1)[0].strip()
        try:
            size = int(size_text, 16)
        except ValueError as exc:
            raise HttpError(f"bad chunk size: {size_text!r}") from exc
        if size == 0:
            while True:
                trailer = source.read_line(timeout=timeout)
                destination.sendall(trailer)
                sent += len(trailer)
                if trailer in (b"\r\n", b"\n"):
                    return sent
        payload = source.read_exact(size, timeout=timeout)
        destination.sendall(payload)
        sent += len(payload)
        crlf = source.read_exact(2, timeout=timeout)
        destination.sendall(crlf)
        sent += len(crlf)
        if sent > limit:
            raise HttpError(f"streamed body exceeds {limit} bytes")


def stream_body(
    source: SocketBuffer,
    destination: socket.socket,
    mode: str,
    length: int | None,
    timeout: float | None = 30,
) -> int:
    if mode == "none":
        return 0
    if mode == "chunked":
        return stream_chunked(source, destination, timeout=timeout)
    assert length is not None
    remaining = length
    sent = 0
    while remaining > 0:
        chunk = source.read_exact(min(65536, remaining), timeout=timeout)
        destination.sendall(chunk)
        sent += len(chunk)
        remaining -= len(chunk)
    return sent


def build_response(
    status: int,
    reason: str,
    headers: list[tuple[str, str]],
    body: bytes,
    *,
    include_body: bool = True,
) -> bytes:
    head = f"HTTP/1.1 {status} {reason}\r\n".encode("latin-1")
    for key, value in headers:
        head += f"{key}: {value}\r\n".encode("latin-1", "replace")
    head += b"\r\n"
    return head + (body if include_body else b"")


def error_response(status: int, reason: str, message: str) -> bytes:
    body = message.encode("utf-8", "replace")
    return build_response(
        status,
        reason,
        [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Connection", "close"),
        ],
        body,
    )
