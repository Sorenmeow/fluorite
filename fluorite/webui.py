"""Local web dashboard and JSON API for Fluorite."""

from __future__ import annotations

import json
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .channels import DEFAULT_CHANNEL
from .store import (
    FlagError,
    inspect_import_text,
    parse_import_text,
    parse_layer_text,
)

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY = 2 * 1024 * 1024


class WebUI:
    def __init__(self, service) -> None:
        self.service = service
        self.server: ThreadingHTTPServer | None = None
        self.thread = None
        self.port = 0

    def start(self) -> str:
        service = self.service
        host = service.config.web_host or "127.0.0.1"
        requested = int(service.config.web_port)
        last_error: Exception | None = None
        for port in [requested] + [requested + i for i in range(1, 15)] + [0]:
            try:
                server = _Server((host, port), _Handler)
                self.server = server
                self.port = server.server_address[1]
                break
            except OSError as exc:
                last_error = exc
                continue
        if self.server is None:
            raise RuntimeError(f"could not bind the web dashboard: {last_error}")
        self.server.service = service  # type: ignore[attr-defined]
        self.server.webui = self  # type: ignore[attr-defined]
        self.server.daemon_threads = True
        self.thread = __import__("threading").Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.3},
            name="fluorite-web",
            daemon=True,
        )
        self.thread.start()
        url = f"http://{host}:{self.port}/"
        service.web_url = url
        service.log.info(f"Dashboard: {url}")
        try:
            service.start_hotkeys()
        except Exception as exc:
            service.log.warn(f"Could not start global hotkeys: {exc}")
        return url

    def stop(self) -> None:
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass
            self.server = None


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    service = None
    webui = None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Fluorite"
    sys_version = ""

    # ----------------------------------------------------------------- helpers
    @property
    def service(self):
        return self.server.service  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        # Deliberately quiet: dashboard polling must not flood the relay log.
        pass

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _host_allowed(self) -> bool:
        host_header = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        allowed = {
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            "127.0.0.1",
            "localhost",
        }
        return host_header in allowed

    def _read_json(self) -> dict:
        length_text = self.headers.get("Content-Length")
        if not length_text:
            return {}
        try:
            length = int(length_text)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY:
            raise ValueError("request body is too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("request body must be valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    def _origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        host = self.headers.get("Host") or ""
        return parts.netloc.lower() == host.lower()

    # ------------------------------------------------------------------ static
    def _serve_static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            name = "index.html"
        elif path == "/app.js":
            name = "app.js"
        elif path == "/style.css":
            name = "style.css"
        else:
            self._error(404, "not found")
            return
        file_path = WEB_DIR / name
        try:
            body = file_path.read_bytes()
        except OSError:
            self._error(500, f"missing dashboard asset: {name}")
            return
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript",):
            content_type += "; charset=utf-8"
        self._send(200, body, content_type)

    # ----------------------------------------------------------------- routing
    def do_GET(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._error(403, "invalid Host header")
            return
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/"):
            self._serve_static(parsed.path)
            return
        if self.headers.get("X-Fluorite") != "1":
            self._error(403, "missing X-Fluorite header")
            return
        try:
            self._route_get(parsed.path, parse_qs(parsed.query))
        except (FlagError, ValueError) as exc:
            self._error(400, str(exc))
        except LookupError as exc:
            self._error(404, str(exc))
        except Exception as exc:
            self.service.log.error(f"API GET {parsed.path} failed: {exc}")
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._handle_write("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle_write("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle_write("DELETE")

    def _handle_write(self, method: str) -> None:
        if not self._host_allowed():
            self._error(403, "invalid Host header")
            return
        if self.headers.get("X-Fluorite") != "1":
            self._error(403, "missing X-Fluorite header")
            return
        if not self._origin_ok():
            self._error(403, "cross-origin request blocked")
            return
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/"):
            self._error(404, "not found")
            return
        has_body = bool((self.headers.get("Content-Length") or "").strip()) or bool(
            self.headers.get("Transfer-Encoding")
        )
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type and content_type != "application/json":
            self._error(415, "Content-Type must be application/json")
            return
        if has_body and content_type != "application/json":
            self._error(415, "Content-Type must be application/json")
            return
        try:
            body = self._read_json() if has_body else {}
            self._route_write(method, parsed.path, body)
        except FlagError as exc:
            self._error(400, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))
        except LookupError as exc:
            self._error(404, str(exc))
        except PermissionError as exc:
            self._error(403, str(exc))
        except Exception as exc:
            self.service.log.error(f"API {method} {parsed.path} failed: {exc}")
            message = str(exc) or type(exc).__name__
            self._error(500, message)

    # -------------------------------------------------------------------- GETs
    def _route_get(self, path: str, query: dict[str, list[str]]) -> None:
        service = self.service
        if path == "/api/status":
            self._json(200, service.status())
            return
        if path == "/api/keybinds":
            self._json(200, service.keybinds_payload())
            return
        if path == "/api/logs":
            since = int((query.get("since") or ["0"])[0] or 0)
            entries, cursor = service.log.since(since)
            self._json(200, {"entries": entries, "cursor": cursor})
            return
        if path == "/api/flags":
            key = (query.get("channel") or [DEFAULT_CHANNEL])[0]
            text = (query.get("query") or [""])[0]
            filter_name = (query.get("filter") or ["all"])[0]
            page = int((query.get("page") or ["1"])[0] or 1)
            per_page = int((query.get("per_page") or ["50"])[0] or 50)
            self._json(
                200,
                service.store.list_flags(
                    key=key,
                    query=text,
                    filter_name=filter_name,
                    page=page,
                    per_page=per_page,
                ),
            )
            return
        if path == "/api/fflags":
            key = (query.get("channel") or [DEFAULT_CHANNEL])[0]
            text = (query.get("query") or [""])[0]
            limit = int((query.get("limit") or ["12"])[0] or 12)
            self._json(200, service.store.search_catalog(key=key, query=text, limit=limit))
            return
        match = re.fullmatch(r"/api/flags/([^/]+)", path)
        if match:
            name = unquote(match.group(1))
            key = (query.get("channel") or [DEFAULT_CHANNEL])[0]
            self._json(200, service.store.flag_detail(name, key))
            return
        if path == "/api/layers":
            self._json(200, {"layers": service.store.layers_list()})
            return
        match = re.fullmatch(r"/api/layers/([^/]+)", path)
        if match:
            layer = service.store.get_layer(unquote(match.group(1)))
            if layer is None:
                raise LookupError("layer does not exist")
            self._json(200, layer.summary())
            return
        if path == "/api/export":
            payload = service.store.export_payload()
            body = json.dumps(payload, indent=2).encode("utf-8")
            self._send(
                200,
                body,
                "application/json; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="fluorite-stack.json"'},
            )
            return
        if path == "/api/doctor":
            self._json(200, service.doctor())
            return
        if path == "/api/config":
            self._json(200, service.config.to_dict())
            return
        if path == "/api/channels" and method == "GET":
            channels = {}
            for key in service.store.channels():
                channels[key] = service.store.baseline_meta(key)
            self._json(200, {"channels": channels})
            return
        if path == "/api/events" and method == "GET":
            try:
                cursor = int((query.get("since") or ["0"])[0] or 0)
            except (ValueError, TypeError):
                cursor = 0
            entries, seq = service.events_since(cursor)
            self._json(200, {"events": entries, "cursor": seq})
            return
        self._error(404, "unknown endpoint")

    # ------------------------------------------------------------------ writes
    def _route_write(self, method: str, path: str, body: dict) -> None:
        service = self.service

        if path == "/api/capture/start" and method == "POST":
            mode = body.get("mode")
            if mode is not None and mode not in ("hosts", "proxy"):
                raise ValueError("mode must be 'hosts' or 'proxy'")
            self._json(200, service.start_capture(mode))
            service._emit_event("capture_started", {"mode": mode})
            return
        if path == "/api/capture/stop" and method == "POST":
            self._json(200, service.stop_capture())
            service._emit_event("capture_stopped", {})
            return
        if path == "/api/keybinds" and method == "POST":
            flag = body.get("flag")
            combo = body.get("combo")
            if not isinstance(flag, str) or not flag.strip():
                raise ValueError("'flag' is required")
            if not isinstance(combo, str) or not combo.strip():
                raise ValueError("'combo' is required")
            self._json(200, {"ok": True, **service.set_keybind(flag, combo)})
            return
        match = re.fullmatch(r"/api/keybinds/([^/]+)", path)
        if match and method == "DELETE":
            flag = unquote(match.group(1))
            self._json(200, {"ok": True, **service.remove_keybind(flag)})
            return
        if path == "/api/refresh" and method == "POST":
            key = body.get("channel") or DEFAULT_CHANNEL
            result = service.refresh_baseline(str(key))
            service._emit_event("baseline_refreshed", {"channel": key, "ok": result.get("ok")})
            self._json(200, result)
            return
        if path == "/api/trust" and method == "POST":
            self._json(200, {"results": service.patch_trust()})
            service._emit_event("trust_patched", {})
            return
        if path == "/api/selftest" and method == "POST":
            self._json(200, service.selftest())
            return
        if path == "/api/import" and method == "POST":
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            merge = bool(body.get("merge", True))
            result = service.store.import_payload(data, merge=merge)
            service._emit_event("stack_imported", {
                "imported_pins": result.get("imported_pins", 0),
                "imported_layers": result.get("imported_layers", 0),
                "merge": merge,
            })
            self._json(200, result)
            return
        if path == "/api/import/preview" and method == "POST":
            text = body.get("text")
            if not isinstance(text, str):
                raise ValueError("'text' must be a string")
            self._json(200, inspect_import_text(text))
            return
        if path == "/api/import/paste" and method == "POST":
            text = body.get("text")
            if not isinstance(text, str):
                raise ValueError("'text' must be a string")
            parsed = parse_import_text(text)
            if parsed["kind"] == "stack":
                result = service.store.import_payload(
                    parsed["payload"], merge=not bool(body.get("replace", False))
                )
                self._json(200, {"kind": "stack", **result})
                return
            target = str(body.get("target") or "pins")
            result = service.store.import_flags(
                parsed["flags"],
                target=target,
                layer_name=str(body.get("layer_name") or ""),
                layer_description=str(body.get("layer_description") or ""),
            )
            self._json(200, {"kind": "flags", **result})
            return
        if path == "/api/flags/clear" and method == "POST":
            service.store.clear_pins()
            self._json(200, {"ok": True})
            return
        if path == "/api/logs/clear" and method == "POST":
            service.log.clear()
            self._json(200, {"ok": True})
            return

        # ---- snapshots
        if path == "/api/snapshots" and method == "GET":
            self._json(200, {"snapshots": service.store.snapshot_list()})
            return
        if path == "/api/snapshots" and method == "POST":
            name = str(body.get("name") or "").strip()
            if not name:
                raise ValueError("'name' is required")
            payload = service.store.snapshot_save(name)
            service._emit_event("snapshot_saved", {"name": name})
            self._json(200, {"ok": True, "snapshot": payload})
            return
        match = re.fullmatch(r"/api/snapshots/([^/]+)/load", path)
        if match and method == "POST":
            name = unquote(match.group(1))
            merge = bool(body.get("merge", True))
            result = service.store.snapshot_load(name, merge=merge)
            service._emit_event("snapshot_loaded", {"name": name, "merge": merge})
            self._json(200, {"ok": True, "result": result})
            return
        match = re.fullmatch(r"/api/snapshots/([^/]+)", path)
        if match and method == "DELETE":
            name = unquote(match.group(1))
            ok = service.store.snapshot_delete(name)
            if ok:
                service._emit_event("snapshot_deleted", {"name": name})
            self._json(200, {"ok": ok})
            return

        # ---- flags
        match = re.fullmatch(r"/api/flags/([^/]+)", path)
        if match:
            name = unquote(match.group(1))
            if method == "PUT":
                if "value" not in body:
                    raise ValueError("'value' is required")
                enabled = bool(body.get("enabled", True))
                pin = service.store.set_pin(name, body["value"], enabled)
                service._emit_event("pin_changed", {"name": name, "value": body["value"], "enabled": enabled})
                self._json(200, {"ok": True, "flag": service.store.flag_detail(name)})
                return
            if method == "DELETE":
                service.store.reset_flag(name)
                service._emit_event("pin_removed", {"name": name})
                self._json(200, {"ok": True, "flag": service.store.flag_detail(name)})
                return
            raise LookupError("method not allowed for this endpoint")
        match = re.fullmatch(r"/api/flags/([^/]+)/(toggle|enabled|delete|restore)", path)
        if match and method == "POST":
            name = unquote(match.group(1))
            action = match.group(2)
            if action == "toggle":
                self._json(200, service.toggle_flag(name))
                return
            if action == "enabled":
                service.store.set_pin_enabled(name, bool(body.get("enabled", True)))
                service._emit_event("pin_toggled", {"name": name, "enabled": bool(body.get("enabled", True))})
            elif action == "delete":
                service.store.delete_flag(name)
                service._emit_event("flag_deleted", {"name": name})
            else:
                service.store.restore_flag(name)
                service._emit_event("flag_restored", {"name": name})
            self._json(200, {"ok": True, "flag": service.store.flag_detail(name)})
            return

        # ---- layers
        if path == "/api/layers" and method == "POST":
            name = str(body.get("name") or "")
            text = body.get("text")
            flags = parse_layer_text(text) if isinstance(text, str) else None
            layer = service.store.create_layer(
                name,
                flags=flags,
                description=str(body.get("description") or ""),
                from_pins=bool(body.get("from_pins", False)),
                enabled=bool(body.get("enabled", True)),
            )
            service._emit_event("layer_created", {"id": layer.id, "name": layer.name})
            self._json(200, {"ok": True, "layer": layer.summary()})
            return
        match = re.fullmatch(r"/api/layers/([^/]+)", path)
        if match:
            layer_id = unquote(match.group(1))
            layer = service.store.get_layer(layer_id)
            if layer is None:
                raise LookupError(f"layer {layer_id!r} does not exist")
            if method == "GET":
                self._json(200, layer.summary())
                return
            if method == "PUT":
                text = body.get("text")
                flags = parse_layer_text(text) if isinstance(text, str) else None
                updated = service.store.update_layer(
                    layer_id,
                    name=body.get("name"),
                    description=body.get("description"),
                    flags=flags,
                    enabled=body.get("enabled"),
                )
                service._emit_event("layer_updated", {"id": layer_id, "name": updated.name})
                self._json(200, {"ok": True, "layer": updated.summary()})
                return
            if method == "DELETE":
                service.store.delete_layer(layer_id)
                service._emit_event("layer_deleted", {"id": layer_id})
                self._json(200, {"ok": True})
                return
        match = re.fullmatch(r"/api/layers/([^/]+)/(toggle|move)", path)
        if match and method == "POST":
            layer_id = unquote(match.group(1))
            if match.group(2) == "toggle":
                layer = service.store.toggle_layer(layer_id, body.get("enabled"))
                service._emit_event("layer_toggled", {"id": layer_id, "enabled": layer.enabled})
                self._json(200, {"ok": True, "layer": layer.summary()})
            else:
                layers = service.store.move_layer(layer_id, str(body.get("direction") or ""))
                service._emit_event("layer_moved", {"id": layer_id, "direction": str(body.get("direction") or "")})
                self._json(200, {"ok": True, "layers": layers})
            return

        self._error(404, "unknown endpoint")
