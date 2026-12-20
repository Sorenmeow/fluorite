from __future__ import annotations

import http.client
import json
import socket
from urllib.parse import urlsplit

import pytest

from fluorite import trust
from fluorite.service import FluoriteService
from fluorite.webui import WebUI


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FLUORITE_QUIET", "1")
    # API tests must never grab real desktop shortcuts.
    monkeypatch.setenv("FLUORITE_NO_HOTKEYS", "1")
    monkeypatch.setattr(trust, "install_os_store", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(trust, "install_system_store", lambda *a, **k: (False, "test"))
    return tmp_path


@pytest.fixture()
def web(env, config):
    service = FluoriteService(config, take_lock=False)
    service.store.set_baseline(
        "PCDesktopClient",
        {"FFlagExample": "True", "FIntExample": "42", "FStringExample": "hello"},
        source="test",
    )
    service.store.set_pin("FFlagPinned", "False")
    ui = WebUI(service)
    url = ui.start()
    port = urlsplit(url).port
    try:
        yield ui, service, port
    finally:
        service.stop_capture()
        ui.stop()
        service.close()


def call(port: int, method: str, path: str, body=None, *, headers: dict | None = None,
         api: bool = True, raw_body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    send_headers = dict(headers or {})
    if api:
        send_headers.setdefault("X-Fluorite", "1")
    payload = raw_body
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        send_headers.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=payload, headers=send_headers)
        response = conn.getresponse()
        raw = response.read()
        content_type = response.getheader("Content-Type") or ""
        if "json" in content_type and raw:
            data = json.loads(raw)
        else:
            data = raw
        return response.status, data, dict(response.getheaders())
    finally:
        conn.close()


def test_static_assets_and_security_headers(web):
    _, _, port = web
    status, body, headers = call(port, "GET", "/", api=False)
    assert status == 200
    html = body.decode("utf-8")
    assert "fluorite" in html.lower()
    assert "/app.js" in html and "/style.css" in html
    assert 'id="theme-select"' in html and 'id="tab-keybinds"' in html
    assert 'id="keybind-global"' in html
    assert "Content-Security-Policy" not in headers  # not required, still check basics
    assert headers.get("Cache-Control") == "no-store"
    assert headers.get("X-Content-Type-Options") == "nosniff"

    status, js, headers = call(port, "GET", "/app.js", api=False)
    assert status == 200 and b"X-Fluorite" in js
    assert b"/api/keybinds" in js
    assert b"fluorite.keybinds.v1" not in js
    assert "javascript" in headers.get("Content-Type", "")
    status, css, _ = call(port, "GET", "/style.css", api=False)
    assert status == 200 and b"--paper" in css
    status, missing, _ = call(port, "GET", "/nothing-here", api=False)
    assert status == 404


def test_api_requires_fluorite_header(web):
    _, _, port = web
    status, data, _ = call(port, "GET", "/api/status", api=False)
    assert status == 403 and "X-Fluorite" in data["error"]
    status, data, _ = call(port, "POST", "/api/capture/stop", {}, api=False)
    assert status == 403
    status, data, _ = call(port, "GET", "/api/status", headers={"X-Fluorite": "0"})
    assert status == 403


def test_bad_host_header_is_rejected(web):
    _, _, port = web
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /api/status HTTP/1.1\r\nHost: evil.example\r\nX-Fluorite: 1\r\nConnection: close\r\n\r\n")
        raw = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
    assert raw.startswith(b"HTTP/1.1 403")
    assert b"invalid Host" in raw


def test_status_and_logs_endpoints(web):
    _, service, port = web
    status, data, _ = call(port, "GET", "/api/status")
    assert status == 200
    assert data["app"] == "Fluorite"
    assert data["active"] is False
    assert data["mode"] == "proxy"
    assert data["store"]["pins"] == 1
    assert "PCDesktopClient" in data["upstream"]
    assert data["upstream"]["PCDesktopClient"]["loaded"] is True
    assert data["config"]["auto_dynamic_reload"] is True
    assert isinstance(data["roblox"]["bundles"], list)

    status, logs, _ = call(port, "GET", "/api/logs?since=0")
    assert status == 200
    assert isinstance(logs["entries"], list) and logs["cursor"] >= 0
    status, logs2, _ = call(port, "GET", f"/api/logs?since={logs['cursor']}")
    assert status == 200 and logs2["entries"] == []
    status, _, _ = call(port, "GET", "/api/logs?since=notanumber")
    assert status == 400


def test_config_endpoint(web):
    _, _, port = web
    status, data, _ = call(port, "GET", "/api/config")
    assert status == 200
    assert data["mode"] == "proxy"
    # the test fixture overrides these to 0
    assert data["web_port"] == 0
    assert data["proxy_port"] == 0
    assert data["listen_port"] == 443
    assert data["auto_dynamic_reload"] is True
    assert isinstance(data["intercept_hosts"], list)
    assert "effective_port" not in data  # config.to_dict() does not include computed properties


def test_logs_clear_endpoint(web):
    _, service, port = web
    service.log.info("a log entry to clear")
    status, data, _ = call(port, "GET", "/api/logs?since=0")
    assert status == 200 and len(data["entries"]) >= 1
    cursor = data["cursor"]

    status, data, _ = call(port, "POST", "/api/logs/clear", {})
    assert status == 200 and data["ok"] is True

    status, data, _ = call(port, "GET", f"/api/logs?since={cursor}")
    assert status == 200 and data["entries"] == []


def test_flags_api_crud_and_pins(web):
    _, service, port = web
    status, data, _ = call(port, "GET", "/api/flags?query=example&per_page=10")
    assert status == 200
    assert data["total"] == 3
    names = {i["name"] for i in data["items"]}
    assert names == {"FFlagExample", "FIntExample", "FStringExample"}
    assert data["channel"] == "PCDesktopClient"
    assert "PCDesktopClient" in data["channels"]

    # Pin a flag via PUT.
    status, data, _ = call(
        port, "PUT", "/api/flags/FFlagExample", {"value": "False", "enabled": True}
    )
    assert status == 200 and data["ok"] is True
    flag = data["flag"]
    assert flag["value"] == "False" and flag["pin"] is True and flag["source"] == "pin"

    # Detail and effective payload reflect it.
    status, detail, _ = call(port, "GET", "/api/flags/FFlagExample")
    assert status == 200 and detail["value"] == "False"
    assert service.store.effective()["FFlagExample"] == "False"

    # Invalid values are rejected with 400 and a readable message.
    status, err, _ = call(port, "PUT", "/api/flags/FIntExample", {"value": "abc"})
    assert status == 400 and "expects an integer" in err["error"]
    status, err, _ = call(port, "PUT", "/api/flags/FFlagExample", {})
    assert status == 400 and "value" in err["error"]
    status, err, _ = call(port, "GET", "/api/flags/bad-name")
    assert status == 400

    # Toggle enabled off and on.
    status, data, _ = call(port, "POST", "/api/flags/FFlagExample/enabled", {"enabled": False})
    assert status == 200 and data["flag"]["pin_enabled"] is False
    status, data, _ = call(port, "POST", "/api/flags/FFlagExample/enabled", {"enabled": True})
    assert status == 200 and data["flag"]["pin_enabled"] is True

    # Keybind toggle endpoint switches pins and removed baseline flags.
    status, data, _ = call(port, "POST", "/api/flags/FFlagExample/toggle", {})
    assert status == 200 and data["action"] == "pin_disabled"
    assert data["flag"]["pin_enabled"] is False
    status, data, _ = call(port, "POST", "/api/flags/FFlagExample/toggle", {})
    assert status == 200 and data["action"] == "pin_enabled" and data["flag"]["pin_enabled"] is True
    status, data, _ = call(port, "POST", "/api/flags/FIntExample/toggle", {})
    assert status == 200 and data["action"] == "removed" and data["flag"]["deleted"] is True
    status, data, _ = call(port, "POST", "/api/flags/FIntExample/toggle", {})
    assert status == 200 and data["action"] == "restored" and data["flag"]["deleted"] is False

    # Filter for pinned flags.
    status, data, _ = call(port, "GET", "/api/flags?filter=pinned")
    assert {i["name"] for i in data["items"]} == {"FFlagExample", "FFlagPinned"}

    # Delete then restore.
    status, data, _ = call(port, "POST", "/api/flags/FIntExample/delete", {})
    assert status == 200 and data["flag"]["deleted"] is True
    assert "FIntExample" not in service.store.effective()
    status, data, _ = call(port, "POST", "/api/flags/FIntExample/restore", {})
    assert status == 200 and data["flag"]["deleted"] is False
    assert service.store.effective()["FIntExample"] == "42"

    # Unpin with a bodyless DELETE (as the dashboard does).
    status, data, _ = call(port, "DELETE", "/api/flags/FFlagExample")
    assert status == 200 and data["flag"]["pin"] is False

    # Clear pins.
    status, data, _ = call(port, "POST", "/api/flags/clear", {})
    assert status == 200 and service.store.stats()["pins"] == 0

    # Invalid filter/query types don't crash the server.
    status, data, _ = call(port, "GET", "/api/flags?page=2&per_page=2")
    assert status == 200 and data["page"] == 2 and len(data["items"]) == 1


def test_layers_api(web):
    _, service, port = web
    status, data, _ = call(
        port,
        "POST",
        "/api/layers",
        {"name": "fps", "text": "# tune\nFIntExample = 240\nFFlagExtra = True", "description": "high fps"},
    )
    assert status == 200 and data["ok"] is True
    layer = data["layer"]
    assert layer["name"] == "fps" and layer["count"] == 2
    assert layer["flags"] == {"FIntExample": "240", "FFlagExtra": "True"}
    layer_id = layer["id"]

    assert service.store.effective()["FIntExample"] == "240"

    # Duplicate name → 400.
    status, err, _ = call(port, "POST", "/api/layers", {"name": "FPS"})
    assert status == 400
    # Malformed text → 400.
    status, err, _ = call(port, "POST", "/api/layers", {"name": "bad", "text": "garbage"})
    assert status == 400

    # Second layer and ordering.
    status, second, _ = call(port, "POST", "/api/layers", {"name": "second", "text": "FIntExample = 30"})
    assert status == 200
    second_id = second["layer"]["id"]
    status, data, _ = call(port, "GET", "/api/layers")
    assert [l["name"] for l in data["layers"]] == ["fps", "second"]
    assert service.store.effective()["FIntExample"] == "30"

    # Move first layer above second.
    status, data, _ = call(port, "POST", f"/api/layers/{layer_id}/move", {"direction": "top"})
    assert status == 200
    assert [l["name"] for l in data["layers"]] == ["second", "fps"]
    assert service.store.effective()["FIntExample"] == "240"
    status, _, _ = call(port, "POST", f"/api/layers/{layer_id}/move", {"direction": "jump"})
    assert status == 400

    # Toggle off.
    status, data, _ = call(port, "POST", f"/api/layers/{layer_id}/toggle", {"enabled": False})
    assert status == 200 and data["layer"]["enabled"] is False
    assert service.store.effective()["FIntExample"] == "30"
    status, data, _ = call(port, "POST", f"/api/layers/{layer_id}/toggle", {})
    assert status == 200 and data["layer"]["enabled"] is True

    # Edit flags via PUT with text.
    status, data, _ = call(port, "PUT", f"/api/layers/{layer_id}", {"text": "FIntExample = 144"})
    assert status == 200 and data["layer"]["flags"] == {"FIntExample": "144"}

    # Get one, delete with bodyless DELETE, delete missing → 404.
    status, data, _ = call(port, "GET", f"/api/layers/{second_id}")
    assert status == 200 and data["name"] == "second"
    status, data, _ = call(port, "DELETE", f"/api/layers/{second_id}")
    assert status == 200 and [l["name"] for l in service.store.layers_list()] == ["fps"]
    status, data, _ = call(port, "DELETE", f"/api/layers/{second_id}")
    assert status == 404
    status, data, _ = call(port, "GET", "/api/layers/missing")
    assert status == 404


def test_import_export_and_trust_endpoints(web, monkeypatch):
    _, service, port = web
    monkeypatch.setattr(service.upstream, "refresh", lambda key="PCDesktopClient": False)
    status, data, _ = call(port, "POST", "/api/layers", {"name": "exp", "text": "FIntExample = 5"})
    assert status == 200
    status, exported, _ = call(port, "GET", "/api/export")
    assert status == 200 and exported["format"] == "fluorite"
    assert exported["pins"]["FFlagPinned"]["value"] == "False"
    assert exported["layers"][0]["name"] == "exp"

    status, data, _ = call(port, "POST", "/api/flags/clear", {})
    status, data, _ = call(port, "DELETE", f"/api/layers/{exported['layers'][0]['id']}")
    status, data, _ = call(port, "POST", "/api/import", {"data": exported, "merge": False})
    assert status == 200 and data["imported_pins"] == 1 and data["imported_layers"] == 1
    assert service.store.flag_detail("FFlagPinned")["pin"] is True

    status, data, _ = call(port, "POST", "/api/selftest", {})
    assert status == 200 and data["ok"] is True, data
    status, data, _ = call(port, "POST", "/api/trust", {})
    assert status == 200 and isinstance(data["results"], list)
    status, data, _ = call(port, "POST", "/api/refresh", {})
    # Refresh without internet access must fail cleanly, not crash the dashboard.
    assert status == 200 and data["ok"] in (True, False)


def test_catalog_search_and_paste_import_endpoints(web):
    _, service, port = web
    status, data, _ = call(port, "GET", "/api/fflags?query=example&limit=2")
    assert status == 200
    assert data["catalog"] == 3 and data["total"] == 3
    assert {i["name"] for i in data["items"]} == {"FFlagExample", "FIntExample"}

    status, preview, _ = call(
        port, "POST", "/api/import/preview", {"text": "FFlagPasted = True\nFIntPasted 12"}
    )
    assert status == 200 and preview["kind"] == "flags" and preview["count"] == 2
    status, result, _ = call(
        port,
        "POST",
        "/api/import/paste",
        {"text": "FFlagPasted = True\nFIntPasted 12", "target": "pins"},
    )
    assert status == 200 and result["kind"] == "flags" and result["imported"] == 2
    assert service.store.effective()["FFlagPasted"] == "True"
    assert service.store.effective()["FIntPasted"] == "12"

    text = '{"applicationSettings": {"FFlagJsonPasted": false, "FIntJsonPasted": 9}}'
    status, preview, _ = call(port, "POST", "/api/import/preview", {"text": text})
    assert status == 200 and preview["format"] == "json" and preview["count"] == 2
    status, result, _ = call(
        port,
        "POST",
        "/api/import/paste",
        {"text": text, "target": "layer", "layer_name": "pasted", "layer_description": "json"},
    )
    assert status == 200 and result["target"] == "layer"
    assert result["layer"]["name"] == "pasted" and result["layer"]["count"] == 2
    assert service.store.effective()["FFlagJsonPasted"] == "False"

    stack = {
        "format": "fluorite",
        "pins": {"FFlagStackPinned": {"value": "False", "enabled": True}},
        "layers": [{"name": "stacklayer", "flags": {"FIntStack": "5"}}],
        "deleted": ["FStringExample"],
    }
    status, preview, _ = call(port, "POST", "/api/import/preview", {"text": json.dumps(stack)})
    assert status == 200 and preview["kind"] == "stack" and preview["layers"] == 1
    status, result, _ = call(
        port, "POST", "/api/import/paste", {"text": json.dumps(stack), "replace": True}
    )
    assert status == 200 and result["kind"] == "stack" and result["imported_layers"] == 1
    assert service.store.flag_detail("FFlagStackPinned")["value"] == "False"
    assert service.store.flag_detail("FStringExample")["deleted"] is True

    status, err, _ = call(port, "POST", "/api/import/paste", {"text": "{bad json"})
    assert status == 400 and "invalid JSON" in err["error"]
    status, err, _ = call(port, "POST", "/api/import/preview", {"text": 5})
    assert status == 400


def test_origin_and_content_type_guards(web):
    _, service, port = web
    # Wrong content type.
    status, data, _ = call(
        port,
        "POST",
        "/api/capture/stop",
        raw_body=b"{}",
        headers={"Content-Type": "text/plain"},
    )
    assert status == 415
    # Cross-origin request.
    status, data, _ = call(
        port,
        "POST",
        "/api/capture/stop",
        {},
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403 and "cross-origin" in data["error"]
    # Same-origin request is fine.
    status, data, _ = call(
        port,
        "POST",
        "/api/capture/stop",
        {},
        headers={"Origin": f"http://127.0.0.1:{port}"},
    )
    assert status == 200
    # Malformed JSON.
    status, data, _ = call(
        port,
        "POST",
        "/api/capture/stop",
        raw_body=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert status == 400
    # Unknown endpoint and wrong method.
    status, _, _ = call(port, "GET", "/api/nope")
    assert status == 404
    status, _, _ = call(port, "POST", "/api/nope", {})
    assert status == 404
    status, _, _ = call(port, "PUT", "/api/capture/stop", {})
    assert status == 404


def test_capture_start_stop_via_api(web, roblox_dir):
    ui, service, port = web
    status, data, _ = call(port, "POST", "/api/capture/start", {"mode": "proxy"})
    assert status == 200, data
    assert data["active"] is True
    assert data["proxy"]["port"] > 0
    status, data, _ = call(port, "GET", "/api/status")
    assert data["active"] is True and data["mode"] == "proxy"
    status, data, _ = call(port, "POST", "/api/capture/start", {"mode": "bogus"})
    assert status == 400
    status, data, _ = call(port, "POST", "/api/capture/stop", {})
    assert status == 200 and data["active"] is False


def test_doctor_endpoint(web):
    _, service, port = web
    status, data, _ = call(port, "GET", "/api/doctor")
    assert status == 200
    assert "checks" in data and isinstance(data["checks"], list)
    names = [c["name"] for c in data["checks"]]
    assert "Root CA" in names and "Live settings response" in names


def test_keybind_api_persists_and_reports_global_state(web):
    _, service, port = web

    status, data, _ = call(port, "GET", "/api/keybinds")
    assert status == 200
    assert data["keybinds"] == []
    assert data["global"]["enabled"] is False
    assert data["global"]["active"] is False
    assert data["global"]["backend"] == "disabled"
    assert "FLUORITE_NO_HOTKEYS" in data["global"]["detail"]

    # Invalid flag names and shortcuts are rejected with a 400.
    status, err, _ = call(port, "POST", "/api/keybinds", {"flag": "bad-name", "combo": "Ctrl+Shift+KeyE"})
    assert status == 400
    status, err, _ = call(port, "POST", "/api/keybinds", {"flag": "FFlagExample", "combo": "KeyE"})
    assert status == 400
    status, err, _ = call(port, "POST", "/api/keybinds", {"flag": "", "combo": "Ctrl+Shift+KeyE"})
    assert status == 400
    status, err, _ = call(port, "POST", "/api/keybinds", {"flag": "FFlagExample", "combo": ""})
    assert status == 400

    status, data, _ = call(
        port, "POST", "/api/keybinds", {"flag": "FFlagExample", "combo": "ctrl+shift+keye"}
    )
    assert status == 200 and data["ok"] is True
    assert len(data["keybinds"]) == 1
    item = data["keybinds"][0]
    assert item["flag"] == "FFlagExample"
    assert item["combo"] == "Ctrl+Shift+KeyE"
    assert item["label"] == "Ctrl+Shift+E"
    assert item["registered"] is False
    assert "FLUORITE_NO_HOTKEYS" in item["error"]

    # Persisted to disk in the data directory and returned by GET.
    raw = json.loads(service.keybind_store.path.read_text(encoding="utf-8"))
    assert raw["keybinds"][0]["flag"] == "FFlagExample"
    status, data, _ = call(port, "GET", "/api/keybinds")
    assert [kb["flag"] for kb in data["keybinds"]] == ["FFlagExample"]

    # Adding another shortcut for the same flag replaces the old one.
    status, data, _ = call(
        port, "POST", "/api/keybinds", {"flag": "FFlagExample", "combo": "Alt+KeyB"}
    )
    assert status == 200 and len(data["keybinds"]) == 1
    assert data["keybinds"][0]["combo"] == "Alt+KeyB"

    # Bindings survive a fresh store load (service restart).
    from fluorite.hotkeys import KeybindStore

    assert [kb.flag for kb in KeybindStore(service.keybind_store.path.parent).list()] == [
        "FFlagExample"
    ]

    status, data, _ = call(port, "DELETE", "/api/keybinds/FFlagExample")
    assert status == 200 and data["removed"] is True and data["keybinds"] == []
    status, data, _ = call(port, "DELETE", "/api/keybinds/FFlagExample")
    assert status == 200 and data["removed"] is False
    status, err, _ = call(port, "DELETE", "/api/keybinds/bad-name")
    assert status == 400
