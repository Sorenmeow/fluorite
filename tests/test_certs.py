from __future__ import annotations

import socket
import ssl
import threading
from datetime import datetime, timezone

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtensionOID, NameOID

from fluorite.certs import CA_COMMON_NAME, Authority, CertificateError


def test_authority_generates_and_persists_ca(tmp_path):
    a = Authority(tmp_path / "ca", None)
    cert = a.ca_cert
    assert cert.subject == cert.issuer
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == CA_COMMON_NAME
    assert cert.not_valid_after_utc > datetime.now(timezone.utc)
    bc = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    assert bc.ca is True
    assert a.ca_cert_path.exists() and a.ca_key_path.exists()
    assert len(a.fingerprint) == 64

    # Reopening the directory reuses the same CA.
    b = Authority(tmp_path / "ca", None)
    assert b.fingerprint == a.fingerprint
    assert b.ca_pem == a.ca_pem


def test_authority_generates_leaf_with_san(tmp_path):
    a = Authority(tmp_path / "ca", None)
    cert_path, key_path = a.leaf_for("clientsettingscdn.roblox.com")
    assert cert_path.exists() and key_path.exists()
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    san = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    assert "clientsettingscdn.roblox.com" in san.get_values_for_type(x509.DNSName)
    assert cert.issuer == a.ca_cert.subject
    # Cached leaf is reused.
    first = cert_path.stat().st_mtime_ns
    again, _ = a.leaf_for("clientsettingscdn.roblox.com")
    assert again == cert_path
    assert again.stat().st_mtime_ns == first
    # Case and trailing dot are normalized.
    assert a.leaf_for("ClientSettingsCDN.Roblox.com.")[0] == cert_path


def test_invalid_hostnames_are_rejected(tmp_path):
    a = Authority(tmp_path / "ca", None)
    for host in ("", "bad host", "evil.com/../x", "x" * 300, "a\nb"):
        with pytest.raises(CertificateError):
            a.leaf_for(host)


def test_is_our_cert(tmp_path, authority):
    assert authority.is_our_cert(authority.ca_pem) is True
    assert authority.is_our_cert("not a cert") is False
    other = Authority(tmp_path / "other", None)
    assert other.is_our_cert(other.ca_pem) is True
    # A leaf issued by our CA is not itself a CA.
    leaf_path, _ = authority.leaf_for("example.com")
    assert authority.is_our_cert(leaf_path.read_text()) is False


def test_server_context_handshake_verifies_and_checks_hostname(tmp_path, authority):
    host = "clientsettingscdn.roblox.com"
    server_ctx = authority.server_context(host)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    srv.settimeout(5)
    accepted = []

    def serve():
        try:
            conn, _ = srv.accept()
            with server_ctx.wrap_socket(conn, server_side=True) as tls:
                accepted.append(tls.version())
                tls.recv(16)
        except Exception:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        ctx = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                assert tls.version() == "TLSv1.3" or tls.version() == "TLSv1.2"
        thread.join(timeout=3)
        assert accepted
    finally:
        srv.close()

    # Wrong hostname must fail verification.
    srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv2.bind(("127.0.0.1", 0))
    srv2.listen(1)
    port2 = srv2.getsockname()[1]
    srv2.settimeout(5)
    errors = []

    def serve2():
        try:
            conn, _ = srv2.accept()
            with server_ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(16)
        except Exception as exc:
            errors.append(exc)

    t2 = threading.Thread(target=serve2, daemon=True)
    t2.start()
    try:
        ctx = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        with pytest.raises(ssl.SSLCertVerificationError):
            with socket.create_connection(("127.0.0.1", port2), timeout=5) as raw:
                ctx.wrap_socket(raw, server_hostname="other.example")
        t2.join(timeout=3)
    finally:
        srv2.close()


def test_alpn_offers_http11(tmp_path, authority):
    # The server context must negotiate http/1.1 when offered.
    host = "alpn.example.com"
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    srv.settimeout(5)
    result = {}

    def serve():
        try:
            conn, _ = srv.accept()
            with authority.server_context(host).wrap_socket(conn, server_side=True) as tls:
                result["alpn"] = tls.selected_alpn_protocol()
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        ctx = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                assert tls.selected_alpn_protocol() == "http/1.1"
        t.join(timeout=3)
        assert result.get("alpn") == "http/1.1"
    finally:
        srv.close()
