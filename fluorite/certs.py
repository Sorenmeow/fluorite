"""Local certificate authority and on-demand leaf certificates."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_COMMON_NAME = "Fluorite Local CA"
CA_ORGANIZATION = "Fluorite"
CA_VALID_DAYS = 3650
LEAF_VALID_DAYS = 397
LEAF_REFRESH_DAYS = 30

_HOST_RE = re.compile(r"^[a-z0-9*][a-z0-9.\-*_]*$", re.IGNORECASE)


class CertificateError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_name(host: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9._-]+", "_", host.strip().lower())
    return name[:120] or "host"


class Authority:
    """Owns the root CA and mints cached leaf certificates per hostname."""

    def __init__(self, directory: Path, log=None) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.dir, 0o700)
            except OSError:
                pass
        self.ca_cert_path = self.dir / "ca.pem"
        self.ca_key_path = self.dir / "ca-key.pem"
        self.leaf_key_path = self.dir / "leaf-key.pem"
        self.leaf_dir = self.dir / "leaves"
        self.leaf_dir.mkdir(parents=True, exist_ok=True)
        self._log = log
        self._lock = threading.RLock()
        self._ctx: dict[str, ssl.SSLContext] = {}
        self._ca_cert: x509.Certificate | None = None
        self._ca_key = None
        self._leaf_key = None
        self.ensure()

    # ------------------------------------------------------------------ setup
    def ensure(self) -> None:
        with self._lock:
            if self._load_existing():
                return
            self._generate()

    def _load_existing(self) -> bool:
        if not (self.ca_cert_path.exists() and self.ca_key_path.exists()):
            return False
        try:
            ca_cert = x509.load_pem_x509_certificate(self.ca_cert_path.read_bytes())
            ca_key = serialization.load_pem_private_key(
                self.ca_key_path.read_bytes(), password=None
            )
            if ca_cert.not_valid_after_utc - _now() < timedelta(days=30):
                return False
            if not self._key_matches(ca_cert, ca_key):
                return False
            cn = ca_cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if not cn or cn[0].value != CA_COMMON_NAME:
                return False
            self._ca_cert = ca_cert
            self._ca_key = ca_key
            self._load_leaf_key()
            return True
        except Exception:
            return False

    @staticmethod
    def _key_matches(cert: x509.Certificate, key) -> bool:
        try:
            pub = key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            cert_pub = cert.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            return pub == cert_pub
        except Exception:
            return False

    def _load_leaf_key(self) -> None:
        if self.leaf_key_path.exists():
            try:
                self._leaf_key = serialization.load_pem_private_key(
                    self.leaf_key_path.read_bytes(), password=None
                )
                return
            except Exception:
                pass
        self._leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.leaf_key_path.write_bytes(
            self._leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        if os.name != "nt":
            try:
                os.chmod(self.leaf_key_path, 0o600)
            except OSError:
                pass

    def _generate(self) -> None:
        if self._log:
            self._log.info("Generating a new Fluorite root certificate (10 years)")
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, CA_ORGANIZATION),
                x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME),
            ]
        )
        now = _now()
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=CA_VALID_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=False,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        self.ca_cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.ca_key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        if os.name != "nt":
            for path in (self.ca_key_path,):
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
        self._ca_cert = cert
        self._ca_key = key
        self._load_leaf_key()

    # ------------------------------------------------------------- properties
    @property
    def ca_cert(self) -> x509.Certificate:
        assert self._ca_cert is not None
        return self._ca_cert

    @property
    def ca_pem(self) -> str:
        return self.ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(
            self.ca_cert.public_bytes(serialization.Encoding.DER)
        ).hexdigest()

    @property
    def fingerprint_short(self) -> str:
        return self.fingerprint[:16]

    # ------------------------------------------------------------------ leaves
    def leaf_for(self, host: str) -> tuple[Path, Path]:
        host = host.strip().lower().rstrip(".")
        if not host or not _HOST_RE.match(host) or len(host) > 253:
            raise CertificateError(f"Invalid hostname for a certificate: {host!r}")
        with self._lock:
            base = f"{_safe_name(host)}-{self.fingerprint_short}"
            cert_path = self.leaf_dir / f"{base}.pem"
            if self._leaf_is_valid(cert_path, host):
                return cert_path, self.leaf_key_path
            cert = self._mint_leaf(host)
            cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            try:
                os.chmod(cert_path, 0o600)
            except OSError:
                pass
            return cert_path, self.leaf_key_path

    def _leaf_is_valid(self, path: Path, host: str) -> bool:
        if not path.exists() or not self.leaf_key_path.exists():
            return False
        try:
            cert = x509.load_pem_x509_certificate(path.read_bytes())
            if cert.not_valid_after_utc - _now() < timedelta(days=LEAF_REFRESH_DAYS):
                return False
            if cert.issuer != self.ca_cert.subject:
                return False
            try:
                san = cert.extensions.get_extension_for_class(
                    x509.SubjectAlternativeName
                ).value
                names = {str(n).lower() for n in san.get_values_for_type(x509.DNSName)}
            except x509.ExtensionNotFound:
                names = set()
            return host in names
        except Exception:
            return False

    def _mint_leaf(self, host: str) -> x509.Certificate:
        assert self._ca_key is not None and self._leaf_key is not None
        san_values: list[x509.GeneralName] = []
        try:
            san_values.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            san_values.append(x509.DNSName(host))
        now = _now()
        return (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host[:64])])
            )
            .issuer_name(self.ca_cert.subject)
            .public_key(self._leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=LEAF_VALID_DAYS))
            .add_extension(x509.SubjectAlternativeName(san_values), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=True,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._ca_key.public_key()
                ),
                critical=False,
            )
            .sign(self._ca_key, hashes.SHA256())
        )

    # ---------------------------------------------------------------- contexts
    def server_context(self, host: str) -> ssl.SSLContext:
        with self._lock:
            cached = self._ctx.get(host)
            if cached is not None:
                return cached
            cert_path, key_path = self.leaf_for(host)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.set_alpn_protocols(["http/1.1"])
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            self._ctx[host] = ctx
            return ctx

    def reset_contexts(self) -> None:
        with self._lock:
            self._ctx.clear()

    # ------------------------------------------------------------------- trust
    def is_our_cert(self, pem_block: str) -> bool:
        try:
            cert = x509.load_pem_x509_certificate(pem_block.encode("utf-8"))
        except Exception:
            return False
        if cert.subject != cert.issuer:
            return False
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        org = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        return bool(
            (cn and cn[0].value == CA_COMMON_NAME)
            or (org and org[0].value == CA_ORGANIZATION and cn and "Fluorite" in cn[0].value)
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Authority dir={self.dir} fp={self.fingerprint_short}>"
