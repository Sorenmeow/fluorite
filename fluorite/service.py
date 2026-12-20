"""Service orchestration: capture lifecycle, trust, maintenance, doctor."""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path

from . import __version__, trust
from .certs import Authority
from .channels import DEFAULT_CHANNEL
from .config import (
    APP_NAME,
    Config,
    cert_dir,
    data_dir,
    ensure_dirs,
    is_admin,
    log_dir,
)
from .dns import Resolver
from .hosts import HostsError, HostsManager
from .hotkeys import GlobalHotkeys, KeybindStore
from .http1 import SocketBuffer, parse_response_head
from .logbus import LogBus
from .proxy import InterceptProxy, ProxyError
from .roblox import discover
from .store import FlagError, FlagStore
from .upstream import Upstream


class ServiceError(RuntimeError):
    pass


class InstanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._held = False

    @staticmethod
    def _alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            try:
                import ctypes

                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
                if handle:
                    ctypes.windll.kernel32.CloseHandle(handle)
                    return True
                return False
            except Exception:
                return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(str(os.getpid()))
                self._held = True
                return True
            except FileExistsError:
                try:
                    other = int(self.path.read_text(encoding="utf-8").strip() or "0")
                except (OSError, ValueError):
                    other = 0
                if self._alive(other):
                    return False
                try:
                    self.path.unlink()
                except OSError:
                    return False
            except OSError:
                return False
        return False

    def release(self) -> None:
        if not self._held:
            return
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass
        self._held = False


class FluoriteService:
    def __init__(self, config: Config | None = None, take_lock: bool = True) -> None:
        ensure_dirs()
        self.config = config or Config.load()
        self.config.sanitize()
        self.log = LogBus(
            capacity=self.config.max_log_entries,
            file_path=log_dir() / "fluorite.log",
        )
        self.log.info(f"{APP_NAME} {__version__}")
        self.authority = Authority(cert_dir(), self.log)
        self.store = FlagStore(data_dir(), self.config, self.log)
        self.keybind_store = KeybindStore(data_dir(), self.log)
        self.hotkeys = GlobalHotkeys(
            self.keybind_store, self._toggle_from_hotkey, log=self.log
        )
        self.resolver = Resolver(
            self.config.fallback_dns, ttl=120, log=self.log
        )
        self.upstream = Upstream(self.config, self.resolver, self.store, self.log)
        self.hosts = HostsManager(self.config.intercept_hosts, self.log)
        self.proxy = InterceptProxy(
            self.config, self.store, self.authority, self.resolver, self.upstream, self.log
        )
        self._lock = threading.RLock()
        self._active = False
        self._maintenance_stop = threading.Event()
        self._maintenance_thread: threading.Thread | None = None
        self.trust_results: list[dict] = []
        self.web_url = ""
        self._roblox_cache: tuple[float, object] | None = None
        self._events: list[dict] = []
        self._event_seq = 0
        self._max_events = 500
        self._instance_lock = InstanceLock(data_dir() / "fluorite.lock")
        self._lock_taken = False
        if take_lock:
            if not self._instance_lock.acquire():
                raise ServiceError(
                    "Another Fluorite instance is already running "
                    f"(lock file: {self._instance_lock.path})"
                )
            self._lock_taken = True
            if self.hosts.recover():
                self.log.warn("Hosts redirect was left behind by a previous run; cleaned up")

    def _emit_event(self, event_type: str, data: dict | None = None) -> None:
        with self._lock:
            self._event_seq += 1
            entry = {
                "i": self._event_seq,
                "t": time.time(),
                "type": event_type,
                "data": data or {},
            }
            self._events.append(entry)
            if len(self._events) > self._max_events:
                self._events = self._events[-self._max_events:]

    def events_since(self, cursor: int) -> tuple[list[dict], int]:
        with self._lock:
            entries = [e for e in self._events if e["i"] > int(cursor)]
            return entries, self._event_seq

    def close(self) -> None:
        try:
            self.hotkeys.stop()
            self.stop_capture()
        finally:
            if self._lock_taken:
                self._instance_lock.release()
                self._lock_taken = False

    # -------------------------------------------------------------- keybinds
    def start_hotkeys(self) -> dict:
        return self.hotkeys.start()

    def _toggle_from_hotkey(self, name: str) -> None:
        result = self.toggle_flag(name, source="keybind")
        self.log.info(
            f"Keybind toggled {name} ({result['action']})"
        )

    def toggle_flag(self, name: str, source: str = "api") -> dict:
        action = self.store.toggle_flag(name)
        self._emit_event(
            "flag_toggled", {"name": name, "action": action, "source": source}
        )
        return {"ok": True, "action": action, "flag": self.store.flag_detail(name)}

    def keybinds_payload(self) -> dict:
        return self.hotkeys.bindings_payload(self.keybind_store.list())

    def set_keybind(self, flag: str, combo: str) -> dict:
        keybind = self.keybind_store.add(flag, combo)
        self.hotkeys.refresh()
        self._emit_event(
            "keybind_set", {"flag": keybind.flag, "combo": keybind.combo}
        )
        return self.keybinds_payload()

    def remove_keybind(self, flag: str) -> dict:
        removed = self.keybind_store.remove(flag)
        if removed:
            self.hotkeys.refresh()
            self._emit_event("keybind_removed", {"flag": flag})
        return {**self.keybinds_payload(), "removed": removed}

    # ---------------------------------------------------------------- capture
    @property
    def active(self) -> bool:
        return self._active

    def start_capture(self, mode: str | None = None) -> dict:
        with self._lock:
            if self._active:
                return self.status()
            if mode in ("hosts", "proxy"):
                self.config.mode = mode
            if self.config.mode == "hosts" and not is_admin():
                raise ServiceError(
                    "hosts mode needs administrator/root privileges to edit the hosts "
                    "file and bind port 443. Re-run elevated, or use '--mode proxy'."
                )
            self.authority.ensure()
            self.trust_results = trust.patch_all(self.authority, self.log)
            if os.name == "nt":
                trust.install_os_store(self.authority, self.log)
            elif is_admin():
                trust.install_system_store(self.authority, self.log)

            try:
                self.proxy.start()
            except ProxyError:
                raise
            if self.config.mode == "hosts":
                try:
                    self.hosts.apply(ipv6=self.proxy.ipv6_active)
                except HostsError as exc:
                    self.proxy.stop()
                    raise ServiceError(str(exc)) from exc
            self.config.save()
            self._active = True
            self._maintenance_stop.clear()
            self._maintenance_thread = threading.Thread(
                target=self._maintenance_loop,
                name="fluorite-maintenance",
                daemon=True,
            )
            self._maintenance_thread.start()
            threading.Thread(
                target=self._warm_baseline, name="fluorite-warm", daemon=True
            ).start()
            self.log.info(
                "Capture started (mode=%s, port=%s)" % (self.config.mode, self.proxy.info()["port"])
            )
            return self.status()

    def _warm_baseline(self) -> None:
        try:
            self.upstream.ensure(DEFAULT_CHANNEL)
        except Exception as exc:
            self.log.debug(f"baseline warmup failed: {exc}")

    def stop_capture(self) -> dict:
        with self._lock:
            if not self._active:
                return self.status()
            self._maintenance_stop.set()
            thread = self._maintenance_thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=2)
            self._maintenance_thread = None
            try:
                self.hosts.remove()
            except Exception as exc:
                self.log.warn(f"Could not remove hosts block: {exc}")
            self.proxy.stop()
            self._active = False
            self.log.info("Capture stopped")
            return self.status()

    def _maintenance_loop(self) -> None:
        last_repatch = time.time()
        last_refresh = 0.0
        while not self._maintenance_stop.wait(5.0):
            try:
                now = time.time()
                if now - last_repatch >= self.config.repatch_interval_seconds:
                    last_repatch = now
                    self.trust_results = trust.patch_all(self.authority, self.log)
                if self.config.auto_refresh_baseline and now - last_refresh >= 30:
                    last_refresh = now
                    self.upstream.refresh_stale()
                if self.config.mode == "hosts" and not self.hosts.is_active():
                    self.log.warn("Hosts redirect disappeared; re-applying")
                    self.hosts.apply(ipv6=self.proxy.ipv6_active)
            except Exception as exc:
                self.log.error(f"maintenance error: {exc}")

    def __enter__(self) -> "FluoriteService":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------ status
    def _roblox_info(self) -> dict:
        now = time.time()
        if self._roblox_cache and now - self._roblox_cache[0] < 10:
            return self._roblox_cache[1]  # type: ignore[return-value]
        discovery = discover()
        info = {
            "count": len(discovery.bundles),
            "bundles": [
                {
                    "label": b.label,
                    "path": str(b.cacert),
                    "patched": trust.bundle_has_current(b.cacert, self.authority),
                }
                for b in discovery.bundles
            ],
            "scanned_roots": [str(p) for p in discovery.roots],
        }
        self._roblox_cache = (now, info)
        return info

    def _trust_summary(self) -> dict:
        return {
            "patched": sum(1 for r in self.trust_results if r.get("ok")),
            "total": len(self.trust_results),
            "results": self.trust_results,
        }

    def status(self) -> dict:
        proxy_info = self.proxy.info()
        hosts_ok, hosts_detail = (False, "hosts mode not active")
        if self.config.mode == "hosts":
            try:
                hosts_ok, hosts_detail = self.hosts.check()
            except Exception as exc:
                hosts_detail = str(exc)
        return {
            "app": APP_NAME,
            "version": __version__,
            "active": self._active,
            "mode": self.config.mode,
            "web_url": self.web_url,
            "admin": is_admin(),
            "proxy": proxy_info,
            "capture": {
                "active": self._active,
                "mode": self.config.mode,
                "port": proxy_info["port"],
                "listen_host": proxy_info["host"],
            },
            "hosts": {
                "active": hosts_ok,
                "detail": hosts_detail,
                "path": str(self.hosts.path),
                "domains": list(self.config.intercept_hosts),
            },
            "trust": self._trust_summary(),
            "store": self.store.stats(),
            "upstream": self.upstream.status(),
            "roblox": self._roblox_info(),
            "config": {
                "listen_port": self.config.listen_port,
                "proxy_port": self.config.proxy_port,
                "web_port": self.config.web_port,
                "auto_dynamic_reload": self.config.auto_dynamic_reload,
                "dynamic_reload_flag": self.config.dynamic_reload_flag,
                "upstream_ttl_seconds": self.config.upstream_ttl_seconds,
                "intercept_hosts": list(self.config.intercept_hosts),
            },
        }

    # ---------------------------------------------------------------- actions
    def refresh_baseline(self, key: str = DEFAULT_CHANNEL) -> dict:
        ok = self.upstream.refresh(key)
        return {"ok": ok, "key": key, "meta": self.upstream.status().get(key, {})}

    def patch_trust(self) -> list[dict]:
        self.authority.ensure()
        self.trust_results = trust.patch_all(self.authority, self.log)
        if os.name == "nt":
            trust.install_os_store(self.authority, self.log)
        elif is_admin():
            trust.install_system_store(self.authority, self.log)
        self._roblox_cache = None
        return self.trust_results

    # ------------------------------------------------------------------ doctor
    def doctor(self) -> dict:
        checks: list[dict] = []

        def add(name: str, ok: bool, detail: str, hint: str = "", skip: bool = False):
            checks.append({"name": name, "ok": bool(ok), "detail": detail, "hint": hint, "skip": skip})

        # 1. state directory
        try:
            probe = data_dir() / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            add("Data directory", True, f"{data_dir()} is writable")
        except OSError as exc:
            add("Data directory", False, f"{data_dir()} is not writable: {exc}",
                "Check folder permissions or your disk.")

        # 2. CA
        try:
            now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
            remaining = (self.authority.ca_cert.not_valid_after_utc - now).days
            add(
                "Root CA",
                remaining > 30,
                f"Fingerprint {self.authority.fingerprint[:16]}…, valid for {remaining} days",
                "Delete the certs folder and restart to generate a fresh CA.",
            )
        except Exception as exc:
            add("Root CA", False, f"CA problem: {exc}", "Delete the certs folder and restart.")

        # 3. privileges
        admin = is_admin()
        if self.config.mode == "hosts":
            add(
                "Privileges",
                admin,
                "Running elevated" if admin else "Not elevated",
                "Run Fluorite as administrator/root, or use --mode proxy.",
            )
        else:
            add("Privileges", True, "Not required in proxy mode")

        # 4. listen port
        if self._active:
            add("Listen port", True, f"Proxy listening on {self.proxy.info()['host']}:{self.proxy.info()['port']}")
        else:
            port = self.config.effective_port
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((self.config.listen_host, port))
                add("Listen port", True, f"{self.config.listen_host}:{port} is available")
            except OSError as exc:
                add("Listen port", False, f"{self.config.listen_host}:{port} unavailable: {exc}",
                    "Close the program using that port or change the configured port.")
            finally:
                sock.close()

        # 5. hosts
        if self.config.mode == "proxy":
            add("Traffic redirect", True, "Explicit proxy mode — point Roblox/apps at the proxy port")
        else:
            if self._active:
                ok, detail = self.hosts.check()
                add("Hosts redirect", ok, detail,
                    "Start capture again; the hosts block is added automatically.")
            else:
                add("Hosts redirect", True, "Capture is stopped", skip=True)

        # 6. Roblox bundles
        roblox = self._roblox_info()
        if not roblox["bundles"]:
            add(
                "Roblox installs",
                False,
                "No Roblox ssl/cacert.pem found",
                "Install Roblox, or set FLUORITE_ROBLOX_DIR to a Versions folder.",
            )
        else:
            unpatched = [b["label"] for b in roblox["bundles"] if not b["patched"]]
            if unpatched:
                add(
                    "Roblox installs",
                    False,
                    f"{len(roblox['bundles'])} found, not patched: {', '.join(unpatched[:4])}",
                    "Run 'fluorite trust' (elevated) to patch the bundles.",
                )
            else:
                add("Roblox installs", True, f"{len(roblox['bundles'])} bundle(s) patched with the Fluorite CA")

        # 7. baseline
        for key, meta in self.upstream.status().items():
            if meta.get("loaded"):
                age = int(meta.get("age_seconds", 0))
                fresh = meta.get("fresh")
                add(
                    f"Baseline {key}",
                    True,
                    f"{meta.get('count', 0):,} flags, {age}s old" + ("" if fresh else " (stale)"),
                    "" if fresh else "Click Refresh, or check your internet connection.",
                )
                if meta.get("last_error"):
                    add(f"Last refresh error ({key})", False, meta["last_error"],
                        "Usually transient; try Refresh.")
            else:
                add(f"Baseline {key}", False, "No settings cached yet",
                    "Click Refresh or start capture with internet access.")

        # 8. TLS chain through the running proxy
        if self._active:
            proxy_info = self.proxy.info()
            port = proxy_info["port"]
            host = self.config.intercept_hosts[0]
            cafile = None
            for bundle in roblox["bundles"]:
                if bundle["patched"]:
                    cafile = bundle["path"]
                    break
            if cafile is None:
                cafile = str(self.authority.ca_cert_path)
            ok, detail = trust.verify_bundle(Path(cafile), self.authority, host, port)
            add(
                "TLS interception",
                ok,
                detail,
                "Check the certificate chain or that the proxy is reachable on its port.",
            )
            # 9. live request test
            live_ok, live_detail = self._live_check(host, port)
            add("Live settings response", live_ok, live_detail,
                "Check logs; the proxy may be serving an empty payload.")
        else:
            add("TLS interception", True, "Capture is stopped", skip=True)
            add("Live settings response", True, "Capture is stopped", skip=True)

        hard_failures = [c for c in checks if not c["ok"] and not c["skip"]]
        return {"ok": not hard_failures, "checks": checks, "timestamp": time.time()}

    def _live_check(self, host: str, port: int) -> tuple[bool, str]:
        try:
            ctx = ssl.create_default_context(cafile=str(self.authority.ca_cert_path))
            raw = socket.create_connection(("127.0.0.1", port), timeout=5)
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                tls.settimeout(10)
                request = (
                    f"GET /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
                    f"Host: {host}\r\nConnection: close\r\nAccept: application/json\r\n\r\n"
                )
                tls.sendall(request.encode("ascii"))
                buf = SocketBuffer(tls)
                head_raw = buf.read_until(b"\r\n\r\n", limit=65536, timeout=10)
                head = parse_response_head(head_raw)
                if head.status != 200:
                    return False, f"settings endpoint returned HTTP {head.status}"
                length = int(head.headers.get("content-length") or 0)
                body = buf.read_exact(length, timeout=10) if length else b""
                data = json.loads(body.decode("utf-8"))
                settings = data.get("applicationSettings")
                if not isinstance(settings, dict):
                    return False, "response has no applicationSettings object"
                return True, f"HTTP 200, {len(settings):,} flags served"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    # ---------------------------------------------------------------- selftest
    def selftest(self) -> dict:
        checks: list[dict] = []

        def add(name: str, ok: bool, detail: str = ""):
            checks.append({"name": name, "ok": bool(ok), "detail": detail})

        tmp_dir = Path(tempfile.mkdtemp(prefix="fluorite-selftest-"))
        test_config = copy.copy(self.config)
        test_config.mode = "proxy"
        test_config.proxy_port = 0
        test_config.listen_ipv6 = False
        test_config.listen_port = 0
        quiet_log = LogBus(capacity=200, echo=False)
        store = FlagStore(tmp_dir, test_config, quiet_log)
        store.set_baseline(
            DEFAULT_CHANNEL,
            {"FFlagTestBaseline": "True", "DFIntTestBaseline": "7", "FStringTestBaseline": "hello"},
            source="selftest",
        )
        store.set_pin("FFlagFluoriteSelfTest", "True")
        store.set_pin("FIntFluoriteSelfTest", "123")
        upstream = Upstream(test_config, self.resolver, store, quiet_log)

        class _OfflineResolver:
            def resolve(self, host, force=False):
                raise OSError("offline self-test")

            def resolve_one(self, host, force=False):
                raise OSError("offline self-test")

        proxy = InterceptProxy(
            test_config, store, self.authority, _OfflineResolver(), upstream, quiet_log
        )
        host = test_config.intercept_hosts[0]
        port = 0
        try:
            info = proxy.start()
            port = int(info["port"])
            add("Proxy binds an ephemeral port", port > 0, f"127.0.0.1:{port}")

            # TLS with verification against the Fluorite CA.
            try:
                ctx = ssl.create_default_context(cafile=str(self.authority.ca_cert_path))
                raw = socket.create_connection(("127.0.0.1", port), timeout=5)
                tls = ctx.wrap_socket(raw, server_hostname=host)
                add("TLS certificate verifies against the Fluorite CA", True, f"SNI {host}")
            except Exception as exc:
                add("TLS certificate verifies against the Fluorite CA", False, str(exc))
                raise RuntimeError("tls setup failed")

            try:
                # Request 1 + 2 on the same keep-alive connection.
                def request(method: str, path: str, keep_alive: bool) -> tuple[int, dict, bytes]:
                    conn = b"keep-alive" if keep_alive else b"close"
                    tls.sendall(
                        method.encode() + b" " + path.encode() + b" HTTP/1.1\r\n"
                        b"Host: " + host.encode() + b"\r\nAccept: application/json\r\n"
                        b"Connection: " + conn + b"\r\n\r\n"
                    )
                    buf = SocketBuffer(tls)
                    head_raw = buf.read_until(b"\r\n\r\n", limit=65536, timeout=10)
                    head = parse_response_head(head_raw)
                    length = int(head.headers.get("content-length") or 0)
                    body = b""
                    if method != "HEAD" and length:
                        # read_exact may leave buffered bytes for the next head; keep the buffer.
                        body = buf.read_exact(length, timeout=10)
                    return head.status, head, body, buf

                status, head, body, _ = request(
                    "GET", f"/v2/settings/application/{DEFAULT_CHANNEL}", True
                )
                data = json.loads(body.decode("utf-8"))
                settings = data.get("applicationSettings", {})
                add("Settings request returns HTTP 200", status == 200, f"status {status}")
                add(
                    "Override is injected",
                    settings.get("FFlagFluoriteSelfTest") == "True"
                    and settings.get("FIntFluoriteSelfTest") == "123",
                    f"{len(settings)} flags",
                )
                add(
                    "Baseline flags are preserved",
                    settings.get("FFlagTestBaseline") == "True"
                    and settings.get("DFIntTestBaseline") == "7",
                    "",
                )
                add(
                    "No upstream signature header is forwarded",
                    head.headers.get("x-signature-ed25519") is None,
                    "",
                )
            except Exception as exc:
                add("Settings request returns HTTP 200", False, f"{type(exc).__name__}: {exc}")
                raise RuntimeError("request failed")

            # Keep-alive: second request on the same TLS socket needs its own buffer,
            # so use a fresh helper that carries buffered bytes.
            try:
                raw2 = socket.create_connection(("127.0.0.1", port), timeout=5)
                ctx2 = ssl.create_default_context(cafile=str(self.authority.ca_cert_path))
                tls2 = ctx2.wrap_socket(raw2, server_hostname=host)
                buf = SocketBuffer(tls2)
                ok_keepalive = True
                for index in range(2):
                    tls2.sendall(
                        f"GET /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
                        f"Host: {host}\r\nConnection: keep-alive\r\n\r\n".encode()
                    )
                    head_raw = buf.read_until(b"\r\n\r\n", limit=65536, timeout=10)
                    head = parse_response_head(head_raw)
                    length = int(head.headers.get("content-length") or 0)
                    buf.read_exact(length, timeout=10)
                    ok_keepalive = ok_keepalive and head.status == 200
                add("Keep-alive serves multiple requests", ok_keepalive, "2 requests on one connection")
                tls2.close()
            except Exception as exc:
                add("Keep-alive serves multiple requests", False, str(exc))

            # HEAD
            try:
                raw3 = socket.create_connection(("127.0.0.1", port), timeout=5)
                ctx3 = ssl.create_default_context(cafile=str(self.authority.ca_cert_path))
                tls3 = ctx3.wrap_socket(raw3, server_hostname=host)
                tls3.sendall(
                    f"HEAD /v2/settings/application/{DEFAULT_CHANNEL} HTTP/1.1\r\n"
                    f"Host: {host}\r\nConnection: close\r\n\r\n".encode()
                )
                buf3 = SocketBuffer(tls3)
                head_raw = buf3.read_until(b"\r\n\r\n", limit=65536, timeout=10)
                head = parse_response_head(head_raw)
                try:
                    trailing = tls3.recv(16)
                except OSError:
                    trailing = b""
                add(
                    "HEAD returns headers without a body",
                    head.status == 200 and trailing == b"",
                    f"status {head.status}",
                )
                tls3.close()
            except Exception as exc:
                add("HEAD returns headers without a body", False, str(exc))

            add(
                "Stats recorded the interception",
                proxy.stats.snapshot()["intercepted"] >= 3,
                f"{proxy.stats.snapshot()['intercepted']} intercepted",
            )

            # 502 path: a non-intercepted host that cannot be resolved must not crash.
            try:
                raw4 = socket.create_connection(("127.0.0.1", port), timeout=5)
                raw4.sendall(
                    b"CONNECT nonexistent.invalid:443 HTTP/1.1\r\n"
                    b"Host: nonexistent.invalid:443\r\n\r\n"
                )
                data4 = raw4.recv(1024)
                # The CONNECT is answered 200, then the tunnel fails and closes.
                add("CONNECT proxying responds", data4.startswith(b"HTTP/1.1 200"), "tunnel setup")
                raw4.close()
            except Exception as exc:
                add("CONNECT proxying responds", False, str(exc))
        except RuntimeError:
            pass
        except Exception as exc:
            add("Self-test crashed", False, f"{type(exc).__name__}: {exc}")
        finally:
            try:
                proxy.stop()
            except Exception:
                pass
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return {"ok": bool(checks) and all(c["ok"] for c in checks), "checks": checks}
