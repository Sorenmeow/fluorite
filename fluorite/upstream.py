"""Fetching Roblox's live client settings (bypassing the hosts redirect)."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from typing import Any

from .channels import DEFAULT_CHANNEL, upstream_path

MAX_BODY = 64 * 1024 * 1024


def client_ssl_context(config) -> ssl.SSLContext:
    """Verified TLS context for talking to Roblox, or unverified if configured."""
    if getattr(config, "insecure_upstream", False) or not getattr(
        config, "verify_upstream", True
    ):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.set_alpn_protocols(["http/1.1"])
        return ctx
    try:
        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection to a known IP with SNI and certificate checks for a hostname."""

    def __init__(self, host: str, ip: str, port: int = 443, timeout: float = 20,
                 context: ssl.SSLContext | None = None) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pin_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._pin_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise
        if self._tunnel_host:  # pragma: no cover - not used
            self._tunnel()


class UpstreamError(RuntimeError):
    pass


class Upstream:
    def __init__(self, config, resolver, store, log) -> None:
        self.config = config
        self.resolver = resolver
        self.store = store
        self.log = log
        self._lock = threading.Lock()
        self._inflight: set[str] = set()
        self._last_error: dict[str, str] = {}
        self._prime_lock = threading.Lock()

    # ------------------------------------------------------------------ helpers
    @property
    def host(self) -> str:
        return (self.config.intercept_hosts or ["clientsettingscdn.roblox.com"])[0]

    def _context(self) -> ssl.SSLContext:
        return client_ssl_context(self.config)

    def is_fresh(self, key: str) -> bool:
        meta = self.store.baseline_meta(key)
        if not meta.get("loaded"):
            return False
        age = time.time() - float(meta.get("fetched_at") or 0)
        return age < float(self.config.upstream_ttl_seconds)

    def age(self, key: str) -> float | None:
        meta = self.store.baseline_meta(key)
        if not meta.get("loaded"):
            return None
        return max(0.0, time.time() - float(meta.get("fetched_at") or 0))

    # -------------------------------------------------------------------- fetch
    def fetch(self, key: str = DEFAULT_CHANNEL, timeout: float | None = None) -> bool:
        path = upstream_path(key)
        host = self.host
        timeout = float(timeout or self.config.upstream_timeout_seconds)
        errors: list[str] = []
        for attempt in range(2):
            try:
                ip = self.resolver.resolve_one(host, force=attempt > 0)
                conn = PinnedHTTPSConnection(host, ip, 443, timeout, self._context())
                try:
                    conn.request(
                        "GET",
                        path,
                        headers={
                            "Accept": "application/json",
                            "Accept-Encoding": "identity",
                            "Cache-Control": "no-cache",
                            "User-Agent": "Fluorite/1.0",
                        },
                    )
                    response = conn.getresponse()
                    body = response.read(MAX_BODY)
                    status = response.status
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if status != 200:
                    raise UpstreamError(f"HTTP {status} from {host}{path}")
                data = json.loads(body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise UpstreamError("upstream returned a non-object payload")
                settings = data.get("applicationSettings")
                if not isinstance(settings, dict):
                    raise UpstreamError("upstream payload has no applicationSettings")
                self.store.set_baseline(
                    key, settings, source=f"https://{host}{path}", path=path
                )
                with self._lock:
                    self._last_error.pop(key, None)
                if self.log:
                    self.log.info(
                        f"Baseline refreshed: {key} ({len(settings):,} flags)"
                    )
                return True
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
        message = errors[-1] if errors else "unknown error"
        with self._lock:
            self._last_error[key] = message
        if self.log:
            self.log.warn(f"Baseline refresh failed for {key}: {message}")
        return False

    def last_error(self, key: str) -> str:
        with self._lock:
            return self._last_error.get(key, "")

    # -------------------------------------------------------------------- ensure
    def _spawn_fetch(self, key: str, force: bool = False, timeout: float | None = None) -> bool:
        with self._lock:
            if key in self._inflight:
                return False
            self._inflight.add(key)
        def worker() -> None:
            try:
                self.fetch(key, timeout=timeout)
            finally:
                with self._lock:
                    self._inflight.discard(key)
        threading.Thread(target=worker, name=f"fluorite-fetch-{key}", daemon=True).start()
        return True

    def ensure(self, key: str = DEFAULT_CHANNEL) -> None:
        """Make sure a usable baseline exists; refresh in the background if stale."""
        if self.is_fresh(key):
            return
        if not self.store.has_baseline(key):
            # Synchronous first fetch so the very first settings response is complete.
            with self._prime_lock:
                if not self.store.has_baseline(key):
                    self.fetch(key, timeout=min(12.0, float(self.config.upstream_timeout_seconds)))
            return
        self._spawn_fetch(key)

    def refresh_stale(self) -> None:
        if not self.config.auto_refresh_baseline:
            return
        keys = set(self.store.channels())
        for key in keys:
            if not self.is_fresh(key):
                self._spawn_fetch(key)

    def refresh(self, key: str = DEFAULT_CHANNEL) -> bool:
        return self.fetch(key, timeout=float(self.config.upstream_timeout_seconds))

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in self.store.channels():
            meta = self.store.baseline_meta(key)
            meta["age_seconds"] = round(self.age(key) or 0.0, 1)
            meta["fresh"] = self.is_fresh(key)
            meta["last_error"] = self.last_error(key)
            out[key] = meta
        return out
