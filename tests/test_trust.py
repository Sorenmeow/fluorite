from __future__ import annotations

import re
from pathlib import Path

import pytest
from cryptography import x509

from fluorite import roblox, trust
from fluorite.certs import Authority
from fluorite.trust import (
    BEGIN,
    END,
    PEM_RE,
    bundle_has_current,
    patch_all,
    patch_bundle,
    unpatch_all,
    unpatch_bundle,
)


def _cert_blocks(text: str) -> list[str]:
    return PEM_RE.findall(text)


def test_patch_and_unpatch_bundle_roundtrip(tmp_path, roblox_dir, authority):
    _, cacert = roblox_dir
    original = cacert.read_text(encoding="utf-8")
    assert len(_cert_blocks(original)) == 2
    assert BEGIN not in original

    assert patch_bundle(cacert, authority) is True
    text = cacert.read_text(encoding="utf-8")
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    assert authority.ca_pem.strip() in text
    blocks = _cert_blocks(text)
    assert len(blocks) == 3
    assert any(authority.is_our_cert(b) for b in blocks)
    assert bundle_has_current(cacert, authority) is True
    # The original certificates were kept in order.
    assert blocks[:2] == _cert_blocks(original)

    # Idempotent second patch.
    assert patch_bundle(cacert, authority) is False
    assert cacert.read_text(encoding="utf-8") == text

    # Unpatch removes our block and restores the original bundle exactly.
    assert unpatch_bundle(cacert, authority) is True
    assert cacert.read_text(encoding="utf-8") == original
    assert bundle_has_current(cacert, authority) is False
    assert unpatch_bundle(cacert, authority) is False


def test_patching_replaces_cert_from_rotated_ca(tmp_path, roblox_dir, authority):
    _, cacert = roblox_dir
    original = cacert.read_text(encoding="utf-8")
    other = Authority(tmp_path / "other-ca", None)
    assert other.fingerprint != authority.fingerprint

    patch_bundle(cacert, authority)
    text = cacert.read_text(encoding="utf-8")
    assert bundle_has_current(cacert, authority)
    assert not bundle_has_current(cacert, other)

    # Patch with the new authority: old Fluorite cert and block are replaced.
    assert patch_bundle(cacert, other) is True
    text = cacert.read_text(encoding="utf-8")
    assert text.count(BEGIN) == 1
    blocks = _cert_blocks(text)
    assert len(blocks) == 3
    ours = [b for b in blocks if authority.is_our_cert(b) or other.is_our_cert(b)]
    assert len(ours) == 1 and other.is_our_cert(ours[0])
    assert bundle_has_current(cacert, other) is True
    assert bundle_has_current(cacert, authority) is False

    # Removing with either authority cleans up the Fluorite block.
    assert unpatch_bundle(cacert, authority) is True
    assert cacert.read_text(encoding="utf-8") == original


def test_patch_handles_crlf_and_preserves_comments(tmp_path, authority):
    path = tmp_path / "cacert.pem"
    original = (
        "# original comment line\r\n"
        "-----BEGIN CERTIFICATE-----\r\n"
        "ZmFrZQ==\r\n"
        "-----END CERTIFICATE-----\r\n"
        "# trailing comment\r\n"
    )
    path.write_text(original, encoding="utf-8", newline="")
    assert patch_bundle(path, authority) is True
    text = path.read_text(encoding="utf-8")
    assert "\r" not in text
    assert "# original comment line" in text and "# trailing comment" in text
    assert authority.ca_pem.strip() in text
    # Backup keeps the original bytes.
    backup = path.with_suffix(path.suffix + ".fluorite.bak")
    assert backup.exists() and backup.read_bytes() == original.encode("utf-8")
    # Unpatch keeps comments and the non-Fluorite block.
    assert unpatch_bundle(path, authority) is True
    text = path.read_text(encoding="utf-8")
    assert "# original comment line" in text and "# trailing comment" in text
    assert "ZmFrZQ==" in text
    assert authority.ca_pem.strip() not in text


def test_patch_missing_file_is_safe(tmp_path, authority):
    missing = tmp_path / "nope.pem"
    assert patch_bundle(missing, authority) is False
    assert unpatch_bundle(missing, authority) is False
    assert bundle_has_current(missing, authority) is False


def test_discover_and_patch_all_with_two_bundles(tmp_path, monkeypatch, authority):
    versions = tmp_path / "Versions"
    for name in ("version-aaa", "version-bbb"):
        ssl_dir = versions / name / "ssl"
        ssl_dir.mkdir(parents=True)
        (ssl_dir / "cacert.pem").write_text("existing\n", encoding="utf-8")
    # A directory without a bundle is ignored, as is a stray file.
    (versions / "not-a-version").mkdir()
    (versions / "stray.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("FLUORITE_ROBLOX_DIR", str(versions))

    found = roblox.discover()
    bundle_paths = {b.cacert for b in found.bundles}
    assert bundle_paths == {
        versions / "version-aaa" / "ssl" / "cacert.pem",
        versions / "version-bbb" / "ssl" / "cacert.pem",
    }
    assert all(b.source == "Custom" for b in found.bundles)

    results = patch_all(authority, None)
    assert len(results) == 2
    assert all(r["ok"] and r["changed"] for r in results)
    again = patch_all(authority, None)
    assert all(r["ok"] and not r["changed"] for r in again)

    assert unpatch_all(authority, None) == 2
    assert unpatch_all(authority, None) == 0
    for path in bundle_paths:
        assert "existing" in path.read_text(encoding="utf-8")
        assert BEGIN not in path.read_text(encoding="utf-8")


def test_patch_all_reports_failure_without_raising(tmp_path, monkeypatch, authority):
    versions = tmp_path / "Versions"
    ssl_dir = versions / "version-bad" / "ssl"
    ssl_dir.mkdir(parents=True)
    cacert = ssl_dir / "cacert.pem"
    cacert.write_text("original\n", encoding="utf-8")
    monkeypatch.setenv("FLUORITE_ROBLOX_DIR", str(versions))

    def boom(path, auth):
        raise PermissionError("denied")

    monkeypatch.setattr(trust, "patch_bundle", boom)
    results = patch_all(authority, None)
    assert len(results) == 1
    assert results[0]["ok"] is False
    assert "permission denied" in results[0]["error"]
    # bundle still reports not patched
    assert bundle_has_current(cacert, authority) is False
