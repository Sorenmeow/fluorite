"""In-memory log ring buffer with optional file mirroring."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

LEVELS = ("debug", "info", "net", "warn", "error")
_COLORS = {
    "debug": "\x1b[90m",
    "info": "\x1b[36m",
    "net": "\x1b[35m",
    "warn": "\x1b[33m",
    "error": "\x1b[31m",
}
_RESET = "\x1b[0m"


class LogBus:
    def __init__(
        self,
        capacity: int = 2000,
        file_path: Path | None = None,
        echo: bool = True,
    ) -> None:
        self.capacity = max(100, int(capacity))
        self._entries: list[dict[str, Any]] = []
        self._seq = 0
        self._lock = threading.Lock()
        self._file_path = file_path
        self._echo = echo and not os.environ.get("FLUORITE_QUIET")
        self._color = echo and sys.stderr.isatty() and not os.environ.get("NO_COLOR")

    # ------------------------------------------------------------------ write
    def log(self, level: str, message: str) -> None:
        level = level if level in LEVELS else "info"
        now = time.time()
        with self._lock:
            self._seq += 1
            entry = {
                "i": self._seq,
                "t": now,
                "level": level,
                "msg": str(message),
            }
            self._entries.append(entry)
            if len(self._entries) > self.capacity:
                del self._entries[: len(self._entries) - self.capacity]
        if self._echo:
            stamp = time.strftime("%H:%M:%S", time.localtime(now))
            if self._color:
                print(
                    f"{_COLORS[level]}{stamp} {level.upper():5s}{_RESET} {message}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(f"{stamp} {level.upper():5s} {message}", file=sys.stderr, flush=True)
        self._write_file(entry)

    def debug(self, message: str) -> None:
        self.log("debug", message)

    def info(self, message: str) -> None:
        self.log("info", message)

    def net(self, message: str) -> None:
        self.log("net", message)

    def warn(self, message: str) -> None:
        self.log("warn", message)

    def error(self, message: str) -> None:
        self.log("error", message)

    # ------------------------------------------------------------------- read
    def since(self, index: int) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            entries = [e for e in self._entries if e["i"] > int(index)]
            cursor = self._seq
        return entries, cursor

    def clear(self) -> None:
        with self._lock:
            self._entries = []
            self._seq = 0

    def tail(self, count: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries[-max(1, count) :])

    # ------------------------------------------------------------------- file
    def _write_file(self, entry: dict[str, Any]) -> None:
        if not self._file_path:
            return
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            if self._file_path.exists() and self._file_path.stat().st_size > 2_000_000:
                backup = self._file_path.with_suffix(".log.1")
                try:
                    if backup.exists():
                        backup.unlink()
                    os.replace(self._file_path, backup)
                except OSError:
                    pass
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["t"]))
            with open(self._file_path, "a", encoding="utf-8") as fh:
                fh.write(f"{stamp} {entry['level'].upper():5s} {entry['msg']}\n")
        except OSError:
            pass
