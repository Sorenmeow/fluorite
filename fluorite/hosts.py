"""Crash-safe management of the system hosts file."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

BEGIN = "# >>> Fluorite (managed) >>>"
END = "# <<< Fluorite (managed) <<<"
COMMENT = "# Fluorite routes Roblox client-settings traffic through the local relay."


class HostsError(RuntimeError):
    pass


def hosts_path() -> Path:
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return Path(root) / "System32" / "drivers" / "etc" / "hosts"
    return Path("/etc/hosts")


def _flush_dns() -> None:
    if os.name == "nt":
        flags = 0
        try:
            flags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        except AttributeError:
            pass
        for args in (
            ["ipconfig", "/flushdns"],
            ["netsh", "interface", "ip", "delete", "dnscache"],
        ):
            try:
                subprocess.run(args, capture_output=True, timeout=10, creationflags=flags)
            except Exception:
                pass
        return
    if sys.platform == "darwin":
        for args in (
            ["dscacheutil", "-flushcache"],
            ["killall", "-HUP", "mDNSResponder"],
        ):
            try:
                subprocess.run(args, capture_output=True, timeout=10)
            except Exception:
                pass
        return
    for args in (
        ["resolvectl", "flush-caches"],
        ["systemd-resolve", "--flush-caches"],
        ["nscd", "-i", "hosts"],
    ):
        try:
            result = subprocess.run(args, capture_output=True, timeout=10)
            if result.returncode == 0:
                return
        except Exception:
            continue


class HostsManager:
    def __init__(self, domains: list[str], log=None, ipv6: bool = True) -> None:
        self.domains = [d.strip().lower() for d in domains if d.strip()]
        self.log = log
        self.ipv6 = ipv6
        self.path = hosts_path()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------- state
    def _read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8-sig", errors="replace")
        except FileNotFoundError:
            return ""

    def is_active(self) -> bool:
        try:
            text = self._read()
        except OSError:
            return False
        return BEGIN in text and any(d in text for d in self.domains)

    def check(self) -> tuple[bool, str]:
        if not self.path.exists():
            return False, f"hosts file not found at {self.path}"
        try:
            text = self._read()
        except OSError as exc:
            return False, f"cannot read hosts file: {exc}"
        if BEGIN not in text:
            return False, "Fluorite block is not present"
        missing = [d for d in self.domains if d not in text]
        if missing:
            return False, "missing entries: " + ", ".join(missing)
        return True, "hosts redirect is active"

    # ------------------------------------------------------------------- apply
    def _block(self) -> str:
        lines = [BEGIN, COMMENT]
        for domain in self.domains:
            lines.append(f"127.0.0.1 {domain}")
        if self.ipv6:
            for domain in self.domains:
                lines.append(f"::1 {domain}")
        lines.append(END)
        return "\n".join(lines)

    def _strip(self, text: str) -> str:
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        output: list[str] = []
        skipping = False
        for line in lines:
            stripped = line.strip()
            if stripped == BEGIN:
                skipping = True
                # Drop the single blank separator line that apply() writes.
                if output and output[-1] == "":
                    output.pop()
                continue
            if stripped == END:
                skipping = False
                continue
            if skipping:
                continue
            output.append(line)
        while output and output[-1] == "":
            output.pop()
        return "\n".join(output) + "\n" if output else ""

    def apply(self, ipv6: bool | None = None) -> None:
        if ipv6 is not None:
            self.ipv6 = ipv6
        with self._lock:
            try:
                text = self._read()
            except OSError as exc:
                raise HostsError(f"cannot read {self.path}: {exc}") from exc
            base = self._strip(text).rstrip("\n")
            new_text = (base + "\n\n" if base else "") + self._block() + "\n"
            newline = "\r\n" if os.name == "nt" else "\n"
            payload = new_text.replace("\n", newline)
            self._write(payload)
            _flush_dns()
        if self.log:
            self.log.info(f"Hosts redirect active for {len(self.domains)} domain(s)")

    def remove(self) -> bool:
        with self._lock:
            try:
                text = self._read()
            except OSError:
                return False
            if BEGIN not in text:
                return False
            self._write(self._strip(text))
            _flush_dns()
        if self.log:
            self.log.info("Hosts redirect removed")
        return True

    def _write(self, text: str) -> None:
        tmp = self.path.with_name(self.path.name + ".fluorite.tmp")
        try:
            tmp.write_text(text, encoding="utf-8", newline="")
            try:
                shutil.copymode(self.path, tmp)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except PermissionError as exc:
            self._safe_unlink(tmp)
            raise HostsError(
                "permission denied writing the hosts file — run Fluorite as administrator/root"
            ) from exc
        except OSError as exc:
            self._safe_unlink(tmp)
            raise HostsError(f"failed to write the hosts file: {exc}") from exc

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def recover(self) -> bool:
        """Remove a leftover block from a previous crash."""
        try:
            if not self.is_active():
                return False
        except OSError:
            return False
        try:
            self.remove()
            if self.log:
                self.log.warn("Recovered a leftover hosts redirect from a previous run")
            return True
        except HostsError:
            return False
