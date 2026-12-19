"""Trust installation: patch Roblox CA bundles and the OS store."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .certs import Authority
from .roblox import Bundle, discover

PEM_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)
BEGIN = "# Fluorite Local CA (managed) BEGIN"
END = "# Fluorite Local CA (managed) END"


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _pem_block(ca_pem: str) -> str:
    return f"{BEGIN}\n{ca_pem.strip()}\n{END}\n"


def _cert_fingerprint(pem_block: str) -> str | None:
    try:
        cert = x509.load_pem_x509_certificate(pem_block.encode("utf-8"))
        return hashlib.sha256(
            cert.public_bytes(serialization.Encoding.DER)
        ).hexdigest()
    except Exception:
        return None


def bundle_has_current(path: Path, authority: Authority) -> bool:
    try:
        text = _normalize(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False
    if BEGIN not in text:
        return False
    for block in PEM_RE.findall(text):
        if _cert_fingerprint(block) == authority.fingerprint:
            return True
    return False


def patch_bundle(path: Path, authority: Authority) -> bool:
    """Insert/replace the Fluorite CA in a PEM bundle. Returns True if changed."""
    try:
        original = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    text = _normalize(original)

    # Drop our markers and any stale Fluorite certs.
    text = re.sub(
        rf"{re.escape(BEGIN)}.*?{re.escape(END)}\n?",
        "",
        text,
        flags=re.DOTALL,
    )
    kept = [b for b in PEM_RE.findall(text) if not authority.is_our_cert(b)]

    # Rebuild: preserve non-certificate content (comments) where practical.
    remainder = PEM_RE.sub("", text)
    remainder = re.sub(r"\n{3,}", "\n\n", remainder).strip()
    parts: list[str] = []
    if remainder:
        parts.append(remainder)
    parts.extend(kept)
    parts.append(_pem_block(authority.ca_pem))
    new_text = "\n\n".join(p for p in parts if p.strip()) + "\n"

    if new_text == _normalize(original):
        return False

    # Atomic write, keeping a one-time backup for safety.
    backup = path.with_suffix(path.suffix + ".fluorite.bak")
    if not backup.exists():
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
    tmp = path.with_suffix(path.suffix + ".fluorite.tmp")
    try:
        tmp.write_text(new_text, encoding="utf-8", newline="")
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def unpatch_bundle(path: Path, authority: Authority) -> bool:
    try:
        original = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    text = _normalize(original)
    if BEGIN not in text and not any(
        authority.is_our_cert(b) for b in PEM_RE.findall(text)
    ):
        return False

    # If we made a backup when patching, restoring it gives back the exact
    # original bytes (line endings and certificate formatting included).
    backup = path.with_suffix(path.suffix + ".fluorite.bak")
    if backup.exists():
        try:
            data = backup.read_bytes()
            tmp = path.with_suffix(path.suffix + ".fluorite.tmp")
            try:
                tmp.write_bytes(data)
                try:
                    shutil.copymode(path, tmp)
                except OSError:
                    pass
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            try:
                backup.unlink()
            except OSError:
                pass
            return True
        except OSError:
            pass

    text = re.sub(
        rf"{re.escape(BEGIN)}.*?{re.escape(END)}\n?",
        "",
        text,
        flags=re.DOTALL,
    )
    blocks = [b for b in PEM_RE.findall(text) if not authority.is_our_cert(b)]
    remainder = re.sub(r"\n{3,}", "\n\n", PEM_RE.sub("", text)).strip()
    parts = ([remainder] if remainder else []) + blocks
    new_text = "\n\n".join(p for p in parts if p.strip()) + "\n"
    tmp = path.with_suffix(path.suffix + ".fluorite.tmp")
    try:
        tmp.write_text(new_text, encoding="utf-8", newline="")
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def patch_all(authority: Authority, log=None) -> list[dict]:
    results: list[dict] = []
    discovery = discover()
    for bundle in discovery.bundles:
        ok = False
        changed = False
        error = ""
        try:
            changed = patch_bundle(bundle.cacert, authority)
            ok = bundle_has_current(bundle.cacert, authority)
        except PermissionError:
            error = "permission denied (run as administrator/root)"
        except OSError as exc:
            error = str(exc)
        results.append(
            {
                "label": bundle.label,
                "path": str(bundle.cacert),
                "ok": ok,
                "changed": changed,
                "error": error,
            }
        )
        if log:
            if ok:
                log.info(
                    f"Trusted CA in {bundle.label}" + (" (updated)" if changed else "")
                )
            else:
                log.warn(f"Could not patch {bundle.label}: {error or 'unknown error'}")
    return results


def unpatch_all(authority: Authority, log=None) -> int:
    count = 0
    for bundle in discover().bundles:
        try:
            if unpatch_bundle(bundle.cacert, authority):
                count += 1
                if log:
                    log.info(f"Removed Fluorite CA from {bundle.label}")
        except OSError as exc:
            if log:
                log.warn(f"Could not clean {bundle.label}: {exc}")
    return count


# --------------------------------------------------------------------- Windows
def _creation_flags() -> int:
    try:
        return subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    except AttributeError:
        return 0


def _certutil(args: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["certutil", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=_creation_flags(),
    )


def install_os_store(authority: Authority, log=None) -> tuple[bool, str]:
    if os.name != "nt":
        return False, "OS trust store installation is Windows-only"
    path = authority.ca_cert_path
    attempts = [
        ["-addstore", "-f", "Root", str(path)],
        ["-addstore", "-f", "-user", "Root", str(path)],
    ]
    last = ""
    for args in attempts:
        try:
            result = _certutil(args)
        except Exception as exc:
            last = str(exc)
            continue
        if result.returncode == 0:
            if log:
                log.info("Root CA installed in the Windows certificate store")
            return True, "installed"
        last = (result.stderr or result.stdout or "").strip()
    if log:
        log.warn(f"Windows root store install failed: {last[:300]}")
    return False, last[:300] or "certutil failed"


def uninstall_os_store(authority: Authority, log=None) -> bool:
    if os.name != "nt":
        return False
    der = authority.ca_cert.public_bytes(serialization.Encoding.DER)
    thumb = hashlib.sha1(der).hexdigest()
    removed = False
    for args in (
        ["-delstore", "Root", thumb],
        ["-delstore", "-user", "Root", thumb],
    ):
        try:
            result = _certutil(args)
            if result.returncode == 0:
                removed = True
        except Exception:
            continue
    if removed and log:
        log.info("Removed the Fluorite root CA from the Windows certificate store")
    return removed


# ----------------------------------------------------------------------- Linux
def install_system_store(authority: Authority, log=None) -> tuple[bool, str]:
    if os.name == "nt":
        return False, "not applicable"
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return False, "requires root"
    target = Path("/usr/local/share/ca-certificates/fluorite.crt")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(authority.ca_pem, encoding="utf-8")
        result = subprocess.run(
            ["update-ca-certificates"], capture_output=True, text=True, timeout=60
        )
        if result.returncode == 0:
            if log:
                log.info("Installed the Fluorite CA in the system trust store")
            return True, "installed"
        return False, (result.stderr or result.stdout).strip()[:300]
    except Exception as exc:
        return False, str(exc)


def uninstall_system_store(authority: Authority, log=None) -> bool:
    if os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return False
    target = Path("/usr/local/share/ca-certificates/fluorite.crt")
    if not target.exists():
        return False
    try:
        target.unlink()
        subprocess.run(["update-ca-certificates", "--fresh"], capture_output=True, timeout=60)
        if log:
            log.info("Removed the Fluorite CA from the system trust store")
        return True
    except Exception:
        return False


def verify_bundle(path: Path, authority: Authority, host: str, port: int) -> tuple[bool, str]:
    """Verify that the proxy's leaf chain validates against a patched bundle."""
    import socket
    import ssl

    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=str(path))
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert()
                return True, f"verified {cert.get('subject', host)}"
    except Exception as exc:
        return False, str(exc)
