from __future__ import annotations

import socket

import pytest

from fluorite.http1 import (
    ConnectionClosed,
    Headers,
    HttpError,
    SocketBuffer,
    body_mode,
    build_response,
    error_response,
    parse_request_head,
    parse_response_head,
    split_authority,
    stream_body,
    wants_close,
)


def test_headers_are_case_insensitive_and_ordered():
    headers = Headers([("Host", "a.example"), ("X-Test", "1")])
    assert headers.get("host") == "a.example"
    assert headers.get("HOST") == "a.example"
    assert headers.get("missing") is None
    headers.add("x-test", "2")
    assert headers.get_all("X-Test") == ["1", "2"]
    headers.set("X-Test", "3")
    assert headers.get_all("x-test") == ["3"]
    headers.remove("host")
    assert not headers.has("Host")
    assert b"X-Test: 3\r\n" in headers.to_bytes()
    copy = headers.copy()
    copy.add("A", "b")
    assert len(headers) == 1


def test_parse_request_head_including_absolute_form():
    raw = (
        b"GET http://example.com:8080/path?q=1 HTTP/1.1\r\n"
        b"Host: example.com:8080\r\n"
        b"X-Folded: one\r\n"
        b" two\r\n"
        b"\r\n"
    )
    req = parse_request_head(raw)
    assert req.method == "GET"
    assert req.version == "HTTP/1.1"
    assert req.path == "/path"
    assert req.query == "q=1"
    assert req.headers.get("host") == "example.com:8080"
    assert req.headers.get("x-folded") == "one two"


def test_parse_request_head_rejects_garbage():
    with pytest.raises(HttpError):
        parse_request_head(b"GET / HTTP/1.1\r\n")
    with pytest.raises(HttpError):
        parse_request_head(b"GARBAGE\r\n\r\n")


def test_parse_response_head():
    resp = parse_response_head(
        b"HTTP/1.1 204 No Content\r\nX-A: 1\r\nContent-Length: 0\r\n\r\n"
    )
    assert resp.version == "HTTP/1.1"
    assert resp.status == 204
    assert resp.reason == "No Content"
    assert resp.headers.get("x-a") == "1"
    with pytest.raises(HttpError):
        parse_response_head(b"HTTP/1.1 nope\r\n\r\n")


def test_body_mode_rules():
    h = Headers()
    assert body_mode(h, is_request=True, method="GET") == ("none", 0)
    assert body_mode(Headers([("Content-Length", "5")]), is_request=True) == ("length", 5)
    assert body_mode(
        Headers([("Transfer-Encoding", "chunked")]), is_request=True
    ) == ("chunked", None)
    # HEAD responses and 1xx/204/304 never carry a body.
    assert body_mode(
        Headers([("Content-Length", "10")]), is_request=False, method="HEAD"
    ) == ("none", 0)
    assert body_mode(
        Headers([("Content-Length", "10")]), is_request=False, status=304
    ) == ("none", 0)
    with pytest.raises(HttpError):
        body_mode(Headers([("Content-Length", "-1")]), is_request=True)
    with pytest.raises(HttpError):
        body_mode(Headers([("Content-Length", "abc")]), is_request=True)


def test_wants_close():
    h = Headers([("Connection", "keep-alive, close")])
    assert wants_close(h, "HTTP/1.1")
    assert wants_close(Headers(), "HTTP/1.0")
    assert not wants_close(Headers([("Connection", "keep-alive")]), "HTTP/1.0")
    assert not wants_close(Headers(), "HTTP/1.1")


def test_split_authority():
    assert split_authority("example.com:8443") == ("example.com", 8443)
    assert split_authority("example.com") == ("example.com", 443)
    assert split_authority("[::1]:9000") == ("::1", 9000)
    assert split_authority("[::1]") == ("::1", 443)
    assert split_authority("example.com:notaport") == ("example.com:notaport", 443)


def _pair():
    return socket.socketpair()


def test_socket_buffer_reads_head_and_bodies():
    a, b = _pair()
    try:
        payload = (
            b"POST /x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nhello\r\n6;ext=1\r\n world\r\n0\r\nX-Trailer: yes\r\n\r\n"
            b"NEXT"
        )
        a.sendall(payload)
        buf = SocketBuffer(b)
        head = buf.read_until(b"\r\n\r\n", limit=4096, timeout=2)
        req = parse_request_head(head)
        mode, length = body_mode(req.headers, is_request=True)
        assert mode == "chunked"
        body = buf.read_body(mode, length, timeout=2)
        assert body.endswith(b"0\r\nX-Trailer: yes\r\n\r\n")
        assert b"hello" in body and b" world" in body
        # Data past the body stays buffered for the next request.
        assert buf.read_exact(4, timeout=2) == b"NEXT"
    finally:
        a.close()
        b.close()


def test_socket_buffer_eof_and_timeout():
    a, b = _pair()
    try:
        a.sendall(b"abc")
        a.close()
        buf = SocketBuffer(b)
        assert buf.read_exact(3, timeout=2) == b"abc"
        with pytest.raises(ConnectionClosed):
            buf.read_exact(1, timeout=2)
    finally:
        b.close()


def test_stream_body_length_and_chunked():
    src, src_peer = _pair()
    dst, dst_peer = _pair()
    try:
        src_peer.sendall(b"abcdefghij")
        buf = SocketBuffer(src)
        sent = stream_body(buf, dst, "length", 10, timeout=2)
        assert sent == 10
        assert dst_peer.recv(10) == b"abcdefghij"

        src_peer.sendall(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n")
        sent = stream_body(SocketBuffer(src), dst, "chunked", None, timeout=2)
        raw = b""
        while len(raw) < sent:
            raw += dst_peer.recv(4096)
        assert raw == b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n"
    finally:
        for s in (src, src_peer, dst, dst_peer):
            s.close()


def test_build_and_error_response():
    raw = build_response(200, "OK", [("Content-Length", "2")], b"hi")
    assert raw == b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"
    raw = error_response(404, "Not Found", "nope")
    assert raw.startswith(b"HTTP/1.1 404 Not Found\r\n")
    assert raw.endswith(b"\r\nnope")
    assert b"Connection: close" in raw
