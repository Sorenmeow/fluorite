"""Command line interface for Fluorite."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from . import __version__
from .channels import DEFAULT_CHANNEL
from .config import APP_NAME, Config, data_dir, is_admin
from .logbus import LogBus
from .service import FluoriteService, ServiceError
from .store import (
    FlagError,
    FlagStore,
    format_layer_text,
    parse_layer_text,
)


# ------------------------------------------------------------------ output aids
def _color_enabled() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    if not _color_enabled():
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _ok(text: str) -> str:
    return _c(text, "32")


def _bad(text: str) -> str:
    return _c(text, "31")


def _dim(text: str) -> str:
    return _c(text, "90")


def _bold(text: str) -> str:
    return _c(text, "1")


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print(_dim("(nothing)"))
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    fmt = "  ".join("{:<%d}" % w for w in widths)
    print(_bold(fmt.format(*headers)))
    for row in rows:
        print(fmt.format(*[str(c) for c in row]))


def _die(message: str, code: int = 1) -> int:
    print(_bad("error: ") + message, file=sys.stderr)
    return code


# -------------------------------------------------------------------- API bridge
def _dashboard_api(config: Config, method: str, path: str, body: dict | None = None,
                   timeout: float = 30.0) -> tuple[int, dict] | None:
    """Call a running dashboard. Returns None when no dashboard answers."""
    base = int(config.web_port)
    for port in [base] + [base + i for i in range(1, 15)] + [0]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        headers = {"X-Fluorite": "1", "Accept": "application/json"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode("utf-8")
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        except (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError):
            conn.close()
            continue
        finally:
            try:
                conn.close()
            except Exception:
                pass
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {"error": raw.decode("utf-8", "replace")[:200]}
        return response.status, data
    return None


def _local_store(config: Config, log=None) -> FlagStore:
    return FlagStore(data_dir(), config, log)


def _resolve_layer(layers: list[dict], ref: str) -> dict:
    if not layers:
        raise FlagError("there are no layers")
    exact = [l for l in layers if l["id"] == ref]
    if exact:
        return exact[0]
    by_name = [l for l in layers if str(l.get("name", "")).lower() == ref.lower()]
    if len(by_name) == 1:
        return by_name[0]
    by_prefix = [l for l in layers if l["id"].startswith(ref)]
    if len(by_prefix) == 1:
        return by_prefix[0]
    if len(by_name) > 1:
        raise FlagError(f"several layers are named {ref!r}; use an id")
    raise FlagError(f"no layer matches {ref!r}")


# ------------------------------------------------------------------------ run
def _add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", choices=["hosts", "proxy"], help="capture mode (default: hosts)")
    parser.add_argument("--listen-port", type=int, help="port for hosts mode (default 443)")
    parser.add_argument("--proxy-port", type=int, help="port for explicit proxy mode (default 8899)")
    parser.add_argument("--web-port", type=int, help="dashboard port (default 8787)")
    parser.add_argument("--no-web", action="store_true", help="do not start the dashboard")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument("--no-start", action="store_true", help="do not start capture automatically")
    parser.add_argument("--no-elevate", action="store_true", help="do not ask for elevation on Windows")
    parser.add_argument("--no-ipv6", action="store_true", help="do not listen on / redirect ::1")


def _is_windows_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_elevated_windows() -> bool:
    try:
        import ctypes

        if getattr(sys, "frozen", False):
            target = sys.executable
            params = subprocess.list2cmdline(sys.argv[1:])
        else:
            target = sys.executable
            params = subprocess.list2cmdline([sys.argv[0], *sys.argv[1:]])
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", target, params, None, 1)
        return int(result) > 32
    except Exception:
        return False


def _open_browser(url: str) -> None:
    try:
        if os.name == "nt":
            os.startfile(url)  # type: ignore[attr-defined]
            return
        sudo_user = os.environ.get("SUDO_USER") if hasattr(os, "geteuid") and os.geteuid() == 0 else None
        if sudo_user:
            subprocess.Popen(
                ["sudo", "-u", sudo_user, "xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        webbrowser.open(url)
    except Exception:
        pass


def cmd_run(args: argparse.Namespace, *, open_browser: bool) -> int:
    config = Config.load()
    if args.mode:
        config.mode = args.mode
    if args.listen_port:
        config.listen_port = args.listen_port
    if args.proxy_port:
        config.proxy_port = args.proxy_port
    if args.web_port:
        config.web_port = args.web_port
    if args.no_ipv6:
        config.listen_ipv6 = False
    config.sanitize()
    config.save()

    if (
        config.mode == "hosts"
        and os.name == "nt"
        and not _is_windows_admin()
        and not args.no_elevate
    ):
        if _relaunch_elevated_windows():
            print("Requesting administrator privileges in a new window…")
            return 0
        print(_dim("Could not elevate automatically; continuing without admin rights."), file=sys.stderr)

    try:
        service = FluoriteService(config)
    except ServiceError as exc:
        return _die(str(exc))

    web = None
    url = ""
    if not args.no_web:
        from .webui import WebUI

        web = WebUI(service)
        try:
            url = web.start()
        except Exception as exc:
            service.close()
            return _die(f"could not start the dashboard: {exc}")

    try:
        service.start_hotkeys()
    except Exception as exc:
        service.log.warn(f"Could not start global hotkeys: {exc}")

    if config.mode == "hosts" and not service.status()["admin"]:
        service.log.warn(
            "Not running elevated: hosts mode needs admin/root. "
            "Re-run elevated, or use --mode proxy for a no-privilege explicit proxy."
        )

    if not args.no_start:
        try:
            service.start_capture()
        except ServiceError as exc:
            service.log.error(str(exc))
        except Exception as exc:
            service.log.error(f"could not start capture: {exc}")

    print()
    print(f"  {_bold('fluorite')} {__version__}")
    if url:
        print(f"  dashboard  {_c(url, '36')}")
        print(f"  api        {_dim('add header X-Fluorite: 1')}")
    if service.active:
        port = service.proxy.info()["port"]
        print(f"  capture    {_ok('running')} ({config.mode} mode, port {port})")
    else:
        print(f"  capture    {_dim('stopped')}")
    print(f"  state      {_dim(str(data_dir()))}")
    print(f"  stop       Ctrl+C")
    print(flush=True)

    if url and open_browser and not args.no_browser:
        _open_browser(url)

    exit_code = 0
    try:
        while True:
            time.sleep(0.4)
    except KeyboardInterrupt:
        print()
        print("shutting down…")
    finally:
        try:
            service.close()
        except Exception:
            pass
        if web is not None:
            web.stop()
    return exit_code


# ---------------------------------------------------------------------- status
def cmd_status(_args: argparse.Namespace) -> int:
    config = Config.load()
    result = _dashboard_api(config, "GET", "/api/status", timeout=5)
    if result is not None and result[0] == 200:
        status = result[1]
        source = "dashboard"
    else:
        os.environ["FLUORITE_QUIET"] = "1"
        service = FluoriteService(config, take_lock=False)
        status = service.status()
        source = "local"
    print(f"{APP_NAME} {status.get('version', __version__)}")
    capture = status.get("capture", {})
    if status.get("active"):
        print(f"capture    {_ok('running')} ({capture.get('mode')} mode, port {capture.get('port')})")
    else:
        print(f"capture    {_dim('stopped')}")
    hosts = status.get("hosts", {})
    if status.get("mode") == "hosts":
        state = _ok("active") if hosts.get("active") else _dim("inactive")
        print(f"hosts      {state} — {hosts.get('path', '')}")
    else:
        print("hosts      n/a (proxy mode)")
    upstream = status.get("upstream", {})
    for key, meta in upstream.items():
        if meta.get("loaded"):
            age = int(meta.get("age_seconds", 0))
            print(f"baseline   {key}: {meta.get('count', 0):,} flags, {age}s old" + ("" if meta.get("fresh") else " (stale)"))
        else:
            print(f"baseline   {key}: {_dim('not loaded')}")
    store = status.get("store", {})
    print(
        f"stack      {store.get('pins', 0)} pins, {store.get('layers', 0)} layers "
        f"({store.get('layers_enabled', 0)} enabled), {store.get('deleted', 0)} removed"
    )
    roblox = status.get("roblox", {})
    bundles = roblox.get("bundles", [])
    patched = sum(1 for b in bundles if b.get("patched"))
    print(f"roblox     {roblox.get('count', 0)} install(s), {patched} patched")
    if status.get("web_url"):
        print(f"dashboard  {status.get('web_url')}")
    if source == "local":
        print(_dim("(no running dashboard found)"))
    return 0


# ----------------------------------------------------------------------- flags
def cmd_flags(args: argparse.Namespace) -> int:
    config = Config.load()
    store = _local_store(config)
    result = store.list_flags(
        key=args.channel,
        query=args.query,
        filter_name=args.filter,
        page=1,
        per_page=max(1, min(500, args.limit)),
    )
    rows = []
    for item in result["items"]:
        value = "—" if item["deleted"] else (item["value"] if item["value"] != "" else "(empty)")
        if len(value) > 60:
            value = value[:59] + "…"
        if item["deleted"]:
            source = "removed"
        elif item["source"] == "pin":
            source = "pin"
        elif item["source"] == "layer":
            source = "layer:" + str(item["layer"])
        elif item["source"] == "pin-disabled":
            source = "pin(off)"
        elif item["source"] == "new":
            source = "custom"
        else:
            source = ""
        rows.append([item["name"], value, source])
    print_table(["FLAG", "VALUE", "SOURCE"], rows)
    if result["total"] > len(rows):
        print(_dim(f"… {result['total']:,} total; raise --limit or narrow with --query"))
    return 0


def _store_write(config: Config, api_method: str, api_path: str, body: dict | None,
                 local_fn) -> int:
    response = _dashboard_api(config, api_method, api_path, body)
    if response is not None:
        status_code, data = response
        if status_code != 200:
            return _die(str(data.get("error") or f"HTTP {status_code}"))
        return 0
    try:
        local_fn(_local_store(config))
        return 0
    except FlagError as exc:
        return _die(str(exc))


def cmd_pin(args: argparse.Namespace) -> int:
    config = Config.load()
    body = {"value": args.value, "enabled": not args.off}
    code = _store_write(
        config,
        "PUT",
        f"/api/flags/{args.name}",
        body,
        lambda store: store.set_pin(args.name, args.value, enabled=not args.off),
    )
    if code == 0:
        print(f"pinned {args.name} = {args.value}" + (" (disabled)" if args.off else ""))
    return code


def cmd_unpin(args: argparse.Namespace) -> int:
    config = Config.load()
    code = _store_write(
        config,
        "DELETE",
        f"/api/flags/{args.name}",
        None,
        lambda store: store.reset_flag(args.name),
    )
    if code == 0:
        print(f"unpinned {args.name}")
    return code


def cmd_remove(args: argparse.Namespace) -> int:
    config = Config.load()
    code = _store_write(
        config,
        "POST",
        f"/api/flags/{args.name}/delete",
        {},
        lambda store: store.delete_flag(args.name),
    )
    if code == 0:
        print(f"removed {args.name} from the payload")
    return code


def cmd_restore(args: argparse.Namespace) -> int:
    config = Config.load()
    code = _store_write(
        config,
        "POST",
        f"/api/flags/{args.name}/restore",
        {},
        lambda store: store.restore_flag(args.name),
    )
    if code == 0:
        print(f"restored {args.name}")
    return code


# ---------------------------------------------------------------------- layers
def _layer_rows(layers: list[dict]) -> list[list[str]]:
    return [
        [l["id"], "yes" if l["enabled"] else "no", str(l.get("count", len(l.get("flags", {})))), l["name"], l.get("description", "")]
        for l in layers
    ]


def _print_layers(layers: list[dict]) -> None:
    print_table(["ID", "ON", "FLAGS", "NAME", "DESCRIPTION"], _layer_rows(layers))


def cmd_layer(args: argparse.Namespace) -> int:
    config = Config.load()
    action = args.layer_cmd
    response = _dashboard_api(config, "GET", "/api/layers")
    if response is not None and response[0] == 200:
        layers = response[1].get("layers", [])
    else:
        layers = _local_store(config).layers_list()

    if action in (None, "list"):
        _print_layers(layers)
        return 0

    if action == "new":
        body: dict = {
            "name": args.name,
            "description": args.desc or "",
            "from_pins": bool(args.from_pins),
        }
        if args.text:
            body["text"] = args.text.replace("\\n", "\n")
        result = _dashboard_api(config, "POST", "/api/layers", body)
        if result is not None:
            status_code, data = result
            if status_code != 200:
                return _die(str(data.get("error") or f"HTTP {status_code}"))
            layer = data["layer"]
        else:
            try:
                layer = _local_store(config).create_layer(
                    args.name,
                    flags=parse_layer_text(body.get("text", "")) if body.get("text") else None,
                    description=body.get("description", ""),
                    from_pins=body["from_pins"],
                ).summary()
            except FlagError as exc:
                return _die(str(exc))
        print(f"created layer {layer['name']} ({layer['id']}) with {layer['count']} flag(s)")
        return 0

    try:
        layer = _resolve_layer(layers, args.ref)
    except FlagError as exc:
        return _die(str(exc))

    if action == "on" or action == "off":
        enabled = action == "on"
        result = _dashboard_api(config, "POST", f"/api/layers/{layer['id']}/toggle", {"enabled": enabled})
        if result is not None:
            if result[0] != 200:
                return _die(str(result[1].get("error") or f"HTTP {result[0]}"))
        else:
            try:
                _local_store(config).toggle_layer(layer["id"], enabled)
            except FlagError as exc:
                return _die(str(exc))
        print(f"layer {layer['name']} is now {'on' if enabled else 'off'}")
        return 0
    if action == "rm":
        result = _dashboard_api(config, "DELETE", f"/api/layers/{layer['id']}")
        if result is not None:
            if result[0] != 200:
                return _die(str(result[1].get("error") or f"HTTP {result[0]}"))
        else:
            _local_store(config).delete_layer(layer["id"])
        print(f"deleted layer {layer['name']}")
        return 0
    if action == "move":
        result = _dashboard_api(config, "POST", f"/api/layers/{layer['id']}/move", {"direction": args.direction})
        if result is not None:
            if result[0] != 200:
                return _die(str(result[1].get("error") or f"HTTP {result[0]}"))
            new_layers = result[1].get("layers", [])
        else:
            try:
                new_layers = _local_store(config).move_layer(layer["id"], args.direction)
            except FlagError as exc:
                return _die(str(exc))
        _print_layers(new_layers)
        return 0
    if action == "set":
        pairs = list(args.pairs or [])
        if args.file:
            try:
                text = Path(args.file).expanduser().read_text(encoding="utf-8")
            except OSError as exc:
                return _die(f"cannot read {args.file}: {exc}")
        else:
            text = "\n".join(p.replace("\\n", "\n") for p in pairs)
        try:
            flags = parse_layer_text(text)
        except FlagError as exc:
            return _die(str(exc))
        if args.add:
            existing = dict(layer.get("flags", {}))
            existing.update(flags)
            flags = existing
        result = _dashboard_api(
            config, "PUT", f"/api/layers/{layer['id']}", {"text": format_layer_text(flags)}
        )
        if result is not None:
            if result[0] != 200:
                return _die(str(result[1].get("error") or f"HTTP {result[0]}"))
            count = result[1]["layer"]["count"]
        else:
            try:
                count = len(_local_store(config).update_layer(layer["id"], flags=flags).flags)
            except FlagError as exc:
                return _die(str(exc))
        print(f"layer {layer['name']} now has {count} flag(s)")
        return 0
    return _die(f"unknown layer action: {action}")


# ---------------------------------------------------------------- maintenance
def cmd_refresh(args: argparse.Namespace) -> int:
    config = Config.load()
    key = args.channel or DEFAULT_CHANNEL
    result = _dashboard_api(config, "POST", "/api/refresh", {"channel": key}, timeout=45)
    if result is not None:
        code, data = result
        if code != 200:
            return _die(str(data.get("error") or f"HTTP {code}"))
        if data.get("ok"):
            meta = data.get("meta", {})
            print(_ok("refreshed ") + f"{key}: {meta.get('count', 0):,} flags")
            return 0
        return _die("refresh failed — see the traffic log or run 'fluorite doctor'")
    from .dns import Resolver
    from .upstream import Upstream

    os.environ["FLUORITE_QUIET"] = "1"
    store = _local_store(config)
    resolver = Resolver(config.fallback_dns, log=None)
    upstream = Upstream(config, resolver, store, log=None)
    if upstream.fetch(key):
        meta = store.baseline_meta(key)
        print(_ok("refreshed ") + f"{key}: {meta.get('count', 0):,} flags")
        return 0
    return _die("refresh failed — check your internet connection")


def cmd_doctor(_args: argparse.Namespace) -> int:
    config = Config.load()
    result = _dashboard_api(config, "GET", "/api/doctor", timeout=60)
    if result is not None and result[0] == 200:
        data = result[1]
    else:
        os.environ["FLUORITE_QUIET"] = "1"
        service = FluoriteService(config, take_lock=False)
        data = service.doctor()
    for check in data.get("checks", []):
        if check.get("skip"):
            badge = _dim("[SKIP]")
        elif check.get("ok"):
            badge = _ok("[PASS]")
        else:
            badge = _bad("[FAIL]")
        print(f"{badge} {check['name']}: {check.get('detail', '')}")
        if not check.get("ok") and check.get("hint"):
            print(_dim(f"       {check['hint']}"))
    print()
    print(_ok("all checks passed") if data.get("ok") else _bad("some checks failed"))
    return 0 if data.get("ok") else 1


def cmd_selftest(_args: argparse.Namespace) -> int:
    config = Config.load()
    result = _dashboard_api(config, "POST", "/api/selftest", {}, timeout=60)
    if result is not None and result[0] == 200:
        data = result[1]
    else:
        os.environ["FLUORITE_QUIET"] = "1"
        service = FluoriteService(config, take_lock=False)
        data = service.selftest()
    for check in data.get("checks", []):
        badge = _ok("[PASS]") if check.get("ok") else _bad("[FAIL]")
        print(f"{badge} {check['name']}" + (f": {check['detail']}" if check.get("detail") else ""))
    print()
    print(_ok("self-test passed") if data.get("ok") else _bad("self-test failed"))
    return 0 if data.get("ok") else 1


def cmd_trust(_args: argparse.Namespace) -> int:
    config = Config.load()
    result = _dashboard_api(config, "POST", "/api/trust", {})
    if result is not None and result[0] == 200:
        results = result[1].get("results", [])
    else:
        os.environ["FLUORITE_QUIET"] = "1"
        service = FluoriteService(config, take_lock=False)
        results = service.patch_trust()
    if not results:
        print(_dim("No Roblox installations found (looked for ssl/cacert.pem)."))
        print(_dim("Set FLUORITE_ROBLOX_DIR to a Versions folder if yours is in a custom location."))
        return 1
    failed = 0
    for entry in results:
        if entry.get("ok"):
            print(f"{_ok('ok')}    {entry['label']}")
        else:
            failed += 1
            print(f"{_bad('fail')}  {entry['label']}: {entry.get('error') or 'unknown error'}")
    return 0 if failed == 0 else 1


def cmd_untrust(_args: argparse.Namespace) -> int:
    from . import trust as trust_mod
    from .hosts import HostsManager

    config = Config.load()
    os.environ["FLUORITE_QUIET"] = "1"
    service = FluoriteService(config, take_lock=False)
    removed = trust_mod.unpatch_all(service.authority, None)
    if os.name == "nt":
        trust_mod.uninstall_os_store(service.authority, None)
    elif hasattr(os, "geteuid") and os.geteuid() == 0:
        trust_mod.uninstall_system_store(service.authority, None)
    json_path = data_dir() / "state.json"
    stack_removed = False
    if json_path.exists():
        try:
            answer = input("Also delete your pins and layers? [y/N] ").strip().lower()
        except EOFError:
            answer = "n"
        if answer == "y":
            json_path.unlink()
            stack_removed = True
    hosts = HostsManager(config.intercept_hosts)
    hosts_removed = hosts.remove()
    print(f"removed CA from {removed} Roblox bundle(s)")
    if hosts_removed:
        print("removed the hosts redirect")
    if stack_removed:
        print("deleted state.json")
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """One-shot setup: trust, start capture, open the dashboard."""
    config = Config.load()
    config.mode = args.mode
    config.web_port = args.web_port
    config.proxy_port = args.proxy_port
    config.listen_port = args.listen_port
    config.sanitize()
    config.save()

    print(f"Config saved: mode={config.mode}, web port={config.web_port}")

    os.environ["FLUORITE_QUIET"] = "1"
    service = FluoriteService(config, take_lock=False)

    print("Patching Roblox CA bundles…")
    results = service.patch_trust()
    failed = 0
    for entry in results:
        if entry.get("ok"):
            print(f"  {_ok('ok')}    {entry['label']}")
        else:
            failed += 1
            print(f"  {_bad('fail')}  {entry['label']}: {entry.get('error') or 'unknown error'}")
    if results and failed == 0:
        print(f"Patched {len(results)} bundle(s)")
    elif not results:
        print(_dim("No Roblox installations found — you can still use proxy mode."))

    if config.mode == "hosts" and not is_admin():
        print(_bad("hosts mode needs administrator/root privileges; re-run elevated"))
        return 1

    from .webui import WebUI

    web = WebUI(service)
    try:
        url = web.start()
    except Exception as exc:
        service.close()
        return _die(f"could not start the dashboard: {exc}")

    print("Starting capture…")
    try:
        service.start_capture()
    except ServiceError as exc:
        service.log.error(str(exc))
    except Exception as exc:
        service.log.error(f"could not start capture: {exc}")

    print()
    print(f"  {_bold('fluorite')} {__version__}")
    print(f"  dashboard  {_c(url, '36')}")
    if service.active:
        port = service.proxy.info()["port"]
        print(f"  capture    {_ok('running')} ({config.mode} mode, port {port})")
    else:
        print(f"  capture    {_dim('stopped')}")
    print(f"  state      {_dim(str(data_dir()))}")
    print(f"  stop       Ctrl+C")
    print(flush=True)

    if not args.no_browser:
        _open_browser(url)

    try:
        while True:
            time.sleep(0.4)
    except KeyboardInterrupt:
        print()
    finally:
        service.close()
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    config = Config.load()
    payload = _local_store(config).export_payload()
    text = json.dumps(payload, indent=2)
    if args.file == "-":
        print(text)
        return 0
    target = Path(args.file).expanduser()
    try:
        target.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        return _die(f"cannot write {target}: {exc}")
    print(f"exported {len(payload.get('pins', {}))} pins and {len(payload.get('layers', []))} layer(s) to {target}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    config = Config.load()
    source = sys.stdin.read() if args.file == "-" else None
    if source is None:
        try:
            source = Path(args.file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            return _die(f"cannot read {args.file}: {exc}")
    try:
        data = json.loads(source)
    except Exception as exc:
        return _die(f"invalid JSON: {exc}")
    merge = not args.replace
    result = _dashboard_api(config, "POST", "/api/import", {"data": data, "merge": merge})
    if result is not None:
        code, payload = result
        if code != 200:
            return _die(str(payload.get("error") or f"HTTP {code}"))
        summary = payload
    else:
        try:
            summary = _local_store(config).import_payload(data, merge=merge)
        except FlagError as exc:
            return _die(str(exc))
    print(
        f"imported {summary.get('imported_pins', 0)} pins, "
        f"{summary.get('imported_layers', 0)} layers, "
        f"{summary.get('imported_deleted', 0)} removals"
        + (f" ({summary.get('skipped', 0)} skipped)" if summary.get("skipped") else "")
    )
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    config = Config.load()
    sub = args.snapshot_cmd
    if sub == "list":
        result = _dashboard_api(config, "GET", "/api/snapshots")
        if result is not None and result[0] == 200:
            snaps = result[1].get("snapshots", [])
        else:
            snaps = _local_store(config).snapshot_list()
        if not snaps:
            print(_dim("No snapshots saved."))
            return 0
        for s in snaps:
            print(
                f"  {s['name']}  "
                f"{s.get('pins', 0)} pins, {s.get('layers', 0)} layers, "
                f"{s.get('deleted', 0)} removed"
            )
        return 0

    if sub == "save":
        result = _dashboard_api(config, "POST", "/api/snapshots", {"name": args.name})
        if result is not None and result[0] == 200:
            print(f"saved snapshot {args.name}")
            return 0
        try:
            _local_store(config).snapshot_save(args.name)
            print(f"saved snapshot {args.name}")
            return 0
        except FlagError as exc:
            return _die(str(exc))

    if sub == "load":
        merge = not args.replace
        result = _dashboard_api(
            config, "POST", f"/api/snapshots/{args.name}/load", {"merge": merge}
        )
        if result is not None and result[0] == 200:
            summary = result[1].get("result", {})
            print(
                f"loaded snapshot {args.name}: "
                f"{summary.get('imported_pins', 0)} pins, "
                f"{summary.get('imported_layers', 0)} layers"
            )
            return 0
        try:
            summary = _local_store(config).snapshot_load(args.name, merge=merge)
            print(
                f"loaded snapshot {args.name}: "
                f"{summary.get('imported_pins', 0)} pins, "
                f"{summary.get('imported_layers', 0)} layers"
            )
            return 0
        except FlagError as exc:
            return _die(str(exc))

    if sub == "rm":
        result = _dashboard_api(config, "DELETE", f"/api/snapshots/{args.name}")
        if result is not None and result[0] == 200:
            if result[1].get("ok"):
                print(f"deleted snapshot {args.name}")
                return 0
            return _die(f"snapshot {args.name} not found")
        try:
            ok = _local_store(config).snapshot_delete(args.name)
            if ok:
                print(f"deleted snapshot {args.name}")
                return 0
            return _die(f"snapshot {args.name} not found")
        except FlagError as exc:
            return _die(str(exc))

    return 0


def cmd_channels(args: argparse.Namespace) -> int:
    config = Config.load()
    if args.channel:
        result = _dashboard_api(config, "POST", "/api/refresh", {"channel": args.channel}, timeout=45)
        if result is not None and result[0] == 200:
            meta = result[1].get("meta", {})
            count = meta.get("count", 0)
            age = int(meta.get("age_seconds", 0))
            print(f"refreshed {args.channel}: {count:,} flags, {age}s old")
            return 0
        try:
            service = FluoriteService(config, take_lock=False)
            ok = service.refresh_baseline(args.channel)
            meta = service.upstream.status().get(args.channel, {})
            count = meta.get("count", 0)
            age = int(meta.get("age_seconds", 0))
            print(f"refreshed {args.channel}: {count:,} flags, {age}s old" if ok else f"refresh failed for {args.channel}")
            return 0
        except Exception as exc:
            return _die(str(exc))

    result = _dashboard_api(config, "GET", "/api/channels")
    if result is not None and result[0] == 200:
        channels = result[1].get("channels", [])
    else:
        try:
            service = FluoriteService(config, take_lock=False)
            channel_names = service.store.channels()
            channels = []
            for name in channel_names:
                meta = service.store.baseline_meta(name)
                channels.append({
                    "name": name,
                    "loaded": meta.get("loaded", False),
                    "count": meta.get("count", 0),
                    "age_seconds": int(meta.get("age_seconds", 0)),
                    "fresh": meta.get("fresh", False),
                })
        except Exception as exc:
            return _die(str(exc))

    if not channels:
        print(_dim("No cached channels."))
        return 0

    print(f"{'channel':<30} {'loaded':<8} {'flags':<10} {'age':<8} status")
    for c in channels:
        name = c.get("name", "?")
        loaded = _ok("yes") if c.get("loaded") else _dim("no")
        count = f"{c.get('count', 0):,}"
        age = f"{c.get('age_seconds', 0)}s"
        status = "fresh" if c.get("fresh") else "stale"
        print(f"{name:<30} {loaded:<8} {count:<10} {age:<8} {status}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    config = Config.load()
    if args.key is None:
        data = config.to_dict()
        for k in sorted(data):
            print(f"  {k} = {data[k]}")
        return 0
    key = args.key
    if not hasattr(config, key):
        return _die(f"unknown config key: {key}")
    current = getattr(config, key)
    if args.value is None:
        print(f"{key} = {current}")
        return 0
    # Try to coerce the value to match the current type.
    new_value: Any = args.value
    if isinstance(current, bool):
        new_value = args.value.lower() in ("1", "true", "yes", "on")
    elif isinstance(current, int):
        try:
            new_value = int(args.value)
        except ValueError:
            return _die(f"{key} expects an integer, got {args.value!r}")
    elif isinstance(current, float):
        try:
            new_value = float(args.value)
        except ValueError:
            return _die(f"{key} expects a number, got {args.value!r}")
    setattr(config, key, new_value)
    config.save()
    print(f"set {key} = {new_value} (was {current})")
    print(_dim("Restart Fluorite for changes to take effect."))
    return 0


# ----------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fluorite",
        description="Deliver Roblox FastFlags over a local TLS relay. No memory injection.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="start the relay and the dashboard")
    _add_run_args(run)
    serve = sub.add_parser("serve", help="same as run, but never opens a browser")
    _add_run_args(serve)

    sub.add_parser("status", help="show capture and stack status")

    flags = sub.add_parser("flags", help="list flags from the current stack")
    flags.add_argument("--query", "-q", default="")
    flags.add_argument("--filter", "-f", default="modified",
                       choices=["all", "modified", "pinned", "layered", "disabled", "deleted"])
    flags.add_argument("--channel", default=DEFAULT_CHANNEL)
    flags.add_argument("--limit", "-n", type=int, default=60)

    pin = sub.add_parser("pin", help="pin a flag to a value")
    pin.add_argument("name")
    pin.add_argument("value")
    pin.add_argument("--off", action="store_true", help="store the pin disabled")

    unpin = sub.add_parser("unpin", help="remove a flag's pin (and un-remove it)")
    unpin.add_argument("name")
    remove = sub.add_parser("remove", help="remove a flag from the settings payload")
    remove.add_argument("name")
    restore = sub.add_parser("restore", help="undo 'remove'")
    restore.add_argument("name")

    layer = sub.add_parser("layer", help="manage layers (stacked flag bundles)")
    layer_sub = layer.add_subparsers(dest="layer_cmd")
    layer_sub.add_parser("list", help="list layers in application order")
    layer_new = layer_sub.add_parser("new", help="create a layer")
    layer_new.add_argument("name")
    layer_new.add_argument("--desc", default="")
    layer_new.add_argument("--from-pins", action="store_true", help="seed with current enabled pins")
    layer_new.add_argument("--text", default="", help="flags as 'NAME=VALUE' separated by \\n")
    for name, help_text in (("on", "enable a layer"), ("off", "disable a layer"), ("rm", "delete a layer")):
        p = layer_sub.add_parser(name, help=help_text)
        p.add_argument("ref", help="layer id, id prefix or name")
    move = layer_sub.add_parser("move", help="reorder a layer")
    move.add_argument("ref")
    move.add_argument("direction", choices=["up", "down", "top", "bottom"])
    layer_set = layer_sub.add_parser("set", help="replace a layer's flags")
    layer_set.add_argument("ref")
    layer_set.add_argument("pairs", nargs="*", metavar="NAME=VALUE")
    layer_set.add_argument("--file", help="read NAME=VALUE lines from a file")
    layer_set.add_argument("--add", action="store_true", help="merge with existing flags instead of replacing")

    refresh = sub.add_parser("refresh", help="re-fetch the live settings baseline")
    refresh.add_argument("channel", nargs="?", default=DEFAULT_CHANNEL)

    sub.add_parser("doctor", help="check every requirement and report what is wrong")
    sub.add_parser("selftest", help="run an offline end-to-end test of the relay")
    sub.add_parser("trust", help="install the Fluorite CA into Roblox installs / OS store")
    sub.add_parser("untrust", help="remove the Fluorite CA, hosts entry and optionally the stack")

    setup = sub.add_parser("setup", help="one-shot setup: trust, start capture, open dashboard")
    setup.add_argument("--mode", choices=["hosts", "proxy"], default="proxy",
                       help="capture mode (default: proxy, no elevation needed)")
    setup.add_argument("--web-port", type=int, default=8787, help="dashboard port")
    setup.add_argument("--proxy-port", type=int, default=8899, help="proxy port (proxy mode)")
    setup.add_argument("--listen-port", type=int, default=443, help="listen port (hosts mode)")
    setup.add_argument("--no-browser", action="store_true", help="don't open a browser")

    export = sub.add_parser("export", help="export pins and layers to JSON ('-' for stdout)")
    export.add_argument("file")
    imp = sub.add_parser("import", help="import pins and layers from JSON ('-' for stdin)")
    imp.add_argument("file")
    imp.add_argument("--replace", action="store_true", help="replace the stack instead of merging")

    snap = sub.add_parser("snapshot", help="save/load/list named stack snapshots")
    snap_sub = snap.add_subparsers(dest="snapshot_cmd")
    snap_list = snap_sub.add_parser("list", help="list saved snapshots")
    snap_save = snap_sub.add_parser("save", help="save current stack as a snapshot")
    snap_save.add_argument("name", help="snapshot name")
    snap_load = snap_sub.add_parser("load", help="load a snapshot into the current stack")
    snap_load.add_argument("name", help="snapshot name")
    snap_load.add_argument("--replace", action="store_true", help="replace the stack instead of merging")
    snap_rm = snap_sub.add_parser("rm", help="delete a snapshot")
    snap_rm.add_argument("name", help="snapshot name")

    channels = sub.add_parser("channels", help="list cached settings channels")
    channels.add_argument("channel", nargs="?", help="refresh a specific channel")

    config = sub.add_parser("config", help="show or edit the Fluorite config")
    config.add_argument("key", nargs="?", help="config key to show")
    config.add_argument("value", nargs="?", help="new value for the key")

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["run"]
    elif argv[0].startswith("-") and argv[0] not in ("-h", "--help", "-V", "--version"):
        argv = ["run", *argv]

    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.cmd or "run"

    if command == "run":
        return cmd_run(args, open_browser=True)
    if command == "serve":
        return cmd_run(args, open_browser=False)
    if command == "status":
        return cmd_status(args)
    if command == "flags":
        return cmd_flags(args)
    if command == "pin":
        return cmd_pin(args)
    if command == "unpin":
        return cmd_unpin(args)
    if command == "remove":
        return cmd_remove(args)
    if command == "restore":
        return cmd_restore(args)
    if command == "layer":
        return cmd_layer(args)
    if command == "refresh":
        return cmd_refresh(args)
    if command == "doctor":
        return cmd_doctor(args)
    if command == "selftest":
        return cmd_selftest(args)
    if command == "trust":
        return cmd_trust(args)
    if command == "untrust":
        return cmd_untrust(args)
    if command == "setup":
        return cmd_setup(args)
    if command == "export":
        return cmd_export(args)
    if command == "import":
        return cmd_import(args)
    if command == "snapshot":
        return cmd_snapshot(args)
    if command == "channels":
        return cmd_channels(args)
    if command == "config":
        return cmd_config(args)
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
