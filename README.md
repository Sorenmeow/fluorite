# Fluorite

Fluorite is a local TLS relay that hands Roblox your FastFlag edits over the
same `clientsettings` endpoints the client already uses. Nothing is written
into the Roblox process: no DLL, no memory offsets, no debugger, no injected
code. The client asks for its settings, Fluorite answers with the live upstream
payload plus the changes you defined.

It works on Windows (hosts-file redirect, the main target) and on Linux using
an explicit proxy (handy for Wine, Vinegar or Sober).

## How it works

1. Roblox resolves `clientsettingscdn.roblox.com` and
   `clientsettings.roblox.com` to `127.0.0.1` (hosts mode), or sends them
   through the local proxy port (proxy mode).
2. Fluorite terminates TLS for those two names with a local CA and a
   short-lived leaf certificate per hostname.
3. Only `*/settings/application/*` (and the legacy/compressed and bucket
   variants) is answered locally. Every other request on the same connection
   is forwarded to the real site untouched.
4. The answer is built from a baseline fetched live from Roblox through a
   pinned-IP HTTPS request (so the hosts entry does not recurse), cached on
   disk, refreshed in the background, and merged with your stack.
5. Roblox's `ssl/cacert.pem` bundles are patched to trust the Fluorite CA. On
   Windows the CA is also added to the current user's Root store with
   `certutil`.

The dynamic-reload flag `DFIntSimTimestepMultiplierDebounceCount` is forced
to `1` while `auto_dynamic_reload` is enabled (default), so the client picks up
changes quickly. A pin on that exact flag is rejected while auto reload is on.

## The flag stack

Instead of a flat override table, changes are a layered stack evaluated in
this order, later stages winning:

```
live baseline
  -> enabled layers, in list order (bottom to top)
  -> enabled pins (single-flag edits)
  -> deletions (flags removed from the payload)
```

- **Pins** are one-flag edits. They always beat layers. A pin can be stored
  disabled (kept around, not applied) so it falls through to whatever the
  layers or baseline say.
- **Layers** are named, reorderable bundles of flags. Move a layer up/down or
  toggle it to compare setups quickly, for example `base`, `fps`, `lighting`.
- **Removed** flags are left out of the JSON entirely.
- Layers can be filled in the dashboard as `NAME = VALUE` lines. Prefixes
  decide the value type: `FFlag`/`DFFlag` (bool), `FInt`/`DFInt` (int),
  `FString`/`DFString` (string), anything else raw. `#` starts a comment.

The whole stack is saved in `state.json`. It can be exported and imported as
JSON, either merging (duplicate layer names get a ` (2)` suffix) or replacing
the stack.

Flags can also be pasted or uploaded in the dashboard. Plain text accepts one
`NAME = VALUE` or `NAME VALUE` per line (comments start with `#`, `//` or `;`).
JSON can be a flat flag map, a `flags` or `applicationSettings` wrapper, or a
full Fluorite stack export. Flag maps can be applied as pins or saved as a new
layer; invalid entries are skipped and reported in the preview.

## Requirements

- Python 3.10 or newer
- `cryptography` and `certifi` (installed automatically)
- Windows 10/11 with Roblox Player for the primary hosts mode, run elevated
- Linux with root for hosts mode; proxy mode needs no privileges

## Install

From this repository:

```bash
git clone https://github.com/Eggblocked/fluorite.git ~/fluorite
cd ~/fluorite
```

Create a virtual environment and install:

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

**Linux / macOS**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Both `fluorite ...` and `python -m fluorite ...` work after installation.

Then run the dashboard:

```bash
fluorite run --mode proxy --proxy-port 8899 --web-port 8787
```

Open <http://127.0.0.1:8787>.

Both `fluorite ...` and `python -m fluorite ...` work after installation.

## Windows: hosts mode (default)

Open an elevated PowerShell (Run as administrator) in the repository or any
directory after installing, then:

```powershell
fluorite run
```

If it is started without elevation on Windows, it tries to relaunch itself
with a UAC prompt (`--no-elevate` disables that). `run` saves the mode/port
flags to the config, starts the dashboard at <http://127.0.0.1:8787>, opens a
browser, patches Roblox `ssl/cacert.pem` bundles and installs the CA into the
current user's Root store, then adds a marked block to
`C:\Windows\System32\drivers\etc\hosts`:

```
127.0.0.1 clientsettingscdn.roblox.com
127.0.0.1 clientsettings.roblox.com
```

and listens on `127.0.0.1:443` (and `::1` when IPv6 is enabled). The block is
removed on clean shutdown; leftovers from a crash are cleaned up at the next
start. Restart Roblox after the first trust installation.

Useful options:

```text
fluorite run --mode hosts --listen-port 443 --web-port 8787
fluorite serve                      # same as run, never opens a browser
fluorite run --no-start             # dashboard only, capture stopped
fluorite run --no-ipv6              # IPv4 only
```

Roblox installs in non-standard places can be pointed at with
`FLUORITE_ROBLOX_DIR` (the `Versions` folder that contains `version-*\ssl\cacert.pem`).

## Linux: explicit proxy mode

No root and no hosts edit are needed:

```bash
fluorite run --mode proxy            # proxy on 127.0.0.1:8899, dashboard :8787
fluorite run --mode proxy --proxy-port 8899 --web-port 8787
```

Point the client at the HTTP proxy `127.0.0.1:8899` (for example
`HTTPS_PROXY=http://127.0.0.1:8899` for clients that honour it, or the
proxy setting of the Wine prefix / launcher). Plain HTTP requests use
absolute-form and are forwarded; `CONNECT` to the two Roblox settings hosts is
terminated and served locally; `CONNECT` to anything else is tunneled
byte-for-byte. The same startup patches the Roblox CA bundle and, when run as
root on Linux, updates the system CA store.

Hosts mode also works on Linux as root (`sudo fluorite run`) when you can edit
`/etc/hosts` and bind port 443.

## The dashboard

A single page at <http://127.0.0.1:8787> in a plain paper-and-ink style, no
build step or framework. Eleven flat color themes are available from the
header: Light, Dark, Fluorite, Fluorite Dark, Solarized Light, Solarized Dark,
Nord, Dracula, Gruvbox, Tokyo Night and Catppuccin. The choice is saved in
the browser.

- **Flags** - live overview of capture, baseline, pins, layers and removals;
  search the full available flag catalog with ranked suggestions, filter by
  all / changed / pinned / layered / disabled / removed, pin or remove a flag,
  and jump to a flag's detail. Typing a valid flag name that is not in the
  catalog offers to pin it as a custom flag. Every row has a JSON copy button
  (`{"FlagName":"value"}`), and **Copy page JSON** copies the visible page as
  one JSON object.
- **Layers** - create, edit, reorder, toggle and delete layers; shows the
  effective order.
- **Keybinds** - record system-wide shortcuts that toggle a flag override from
  any focused app while Fluorite is running. A shortcut disables an enabled
  pin, enables a disabled pin, restores a removed flag, or removes an unpinned
  baseline flag. Keybinds are saved to `keybinds.json` in the data folder and
  registered by the local process, not by the browser.
- **Import** - paste or upload `.json` and `.txt` flag data, drop a file onto
  the box, preview the detected format and flag count, then add to pins or a
  new layer (or merge/replace a full stack export).
- **Network** - start/stop capture, switch hosts/proxy mode, refresh the
  baseline, run trust patching, view traffic counters and the traffic log.
- **Doctor** - runs the same checks as `fluorite doctor`, plus self-test.

### Global keybinds

Global shortcuts are handled by the running Fluorite process so they keep
working while Roblox or another application has focus:

- **Windows** uses `RegisterHotKey` on a dedicated message-loop thread.
- **Linux/X11** uses passive `XGrabKey` grabs on the root window, covering X11
  and XWayland applications (including Caps Lock and Num Lock variants).
- **Linux input fallback** reads keyboard events from `/dev/input/event*`
  without consuming them. It is preferred on Wayland when readable (run as
  root or add your user to the `input` group) and also works without X11. It
  needs read access to the input devices; native Wayland apps are not covered
  by the X11 backend alone.

The Keybinds tab reports which backend is active and marks shortcuts the OS
refused as inactive, with the reason (for example, already claimed by another
app). Unregistered shortcuts still work while the dashboard itself is focused;
registered shortcuts are never toggled twice. Set `FLUORITE_NO_HOTKEYS=1` to
disable global registration. Choose uncommon combinations, because registered
shortcuts fire regardless of which field or app has focus.

The default data folder starts with an empty stack, so the Flags tab shows a
short setup banner and quick actions (start capture, refresh baseline, paste
flags) until the first live baseline is fetched.

The JSON API is local-only: it requires a valid `Host` header and the
`X-Fluorite: 1` header on every request; writes must be `application/json`
and same-origin.

## CLI quick reference

```text
fluorite status                      # capture state, baseline age, stack size
fluorite flags -f pinned -q speed    # list flags from the current stack
fluorite pin FFlagExample True       # single-flag pin (value type checked)
fluorite pin FIntQuality 3
fluorite pin FFlagExample False --off  # store pin disabled
fluorite unpin FFlagExample          # drop pin, also restores a removed flag
fluorite remove FFlagExample         # omit a flag from the payload
fluorite restore FFlagExample

fluorite layer list
fluorite layer new "fps" --text $'FIntFpsCap=240\nFFlagSmooth=True'
fluorite layer new "pins copy" --from-pins
fluorite layer on|off|rm|move <ref> [up|down|top|bottom]
fluorite layer set "fps" FIntFpsCap=144        # replace flags (use --add to merge)
fluorite layer set "fps" --file fps.txt

fluorite refresh [channel]           # re-fetch the live baseline
fluorite doctor                      # requirements + live checks
fluorite selftest                    # offline end-to-end relay test
fluorite trust                       # patch Roblox bundles / OS trust store
fluorite untrust                     # undo trust/hosts; asks before deleting stack
fluorite export stack.json           # '-' for stdout
fluorite import stack.json --replace # without --replace: merge
```

Layer references accept a full id, a unique id prefix, or the layer name.

## Files and paths

| What | Windows | Linux |
| --- | --- | --- |
| Config | `%APPDATA%\Fluorite\config.json` | `~/.config/fluorite/config.json` |
| State, CA, cache | `%LOCALAPPDATA%\Fluorite\` | `~/.local/share/fluorite/` |
| CA certificate | `...\certs\ca.pem` | `.../certs/ca.pem` |
| CA private key | `...\certs\ca-key.pem` | `.../certs/ca-key.pem` |
| Roblox CA bundle backup | `cacert.pem.fluorite.bak` next to the bundle | same |

`XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `APPDATA` and `LOCALAPPDATA` are honoured.
Config fields worth knowing (edit `config.json` while Fluorite is stopped):
`mode`, `listen_port`, `proxy_port`, `web_port`, `listen_ipv6`,
`upstream_ttl_seconds`, `auto_dynamic_reload`, `auto_refresh_baseline`,
`keep_alive_timeout`, `intercept_hosts`.

## Troubleshooting

- **Start with `fluorite doctor`.** It checks the data folder, CA validity,
  privileges, listen port, redirect, Roblox bundles, baseline freshness, and
  when capture is running, verifies the TLS chain through the proxy and makes
  a live settings request. `fluorite selftest` runs a completely offline
  end-to-end test.
- **`Listen port ... unavailable` / permission denied on 443.** Run elevated
  for hosts mode, or use `--mode proxy`.
- **Roblox reports a network or certificate error.** Make sure the CA was
  installed for the user/installation running Roblox after Roblox was closed,
  then restart Roblox. `fluorite trust` can patch bundles and install the CA
  again without starting capture. Antivirus or an enterprise policy that
  blocks `certutil` root installs can prevent the OS step; the Roblox bundle
  patch is independent of that.
- **Flags do not change.** Check `fluorite status` for a fresh baseline, and
  that the flag is actually in the loaded channel. Roblox can ignore or remove
  flags server-side.
- **No settings in the payload.** On a cold start with no cached baseline and
  no network, the payload only contains the forced dynamic-reload flag. Click
  Refresh once internet is available.
- **Clean removal.** `fluorite untrust` restores `cacert.pem` from its backup,
  removes the CA from the user/system store where applicable, strips the hosts
  block and asks whether to delete `state.json` (answer `y` to drop pins and
  layers too). The generated CA files stay in the data folder; delete that
  folder manually if you want them gone as well.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

122 tests cover HTTP/1.1 parsing, the stack store and validation, paste/JSON
import parsing, full-catalog search ranking, flag toggle and keybind API
behavior, global shortcut parsing/persistence/backend selection (plus an
optional Xvfb/X11 integration check), hosts block management, certificate
generation, Roblox bundle patching, upstream fetch and retry logic, TLS
interception end-to-end (including keep-alive, HEAD, `Expect: 100-continue`,
chunked bodies, CONNECT tunnels and 502 handling), the service
lifecycle/doctor/selftest and the dashboard API including preview and
paste-import endpoints.

## Notes

This is a community tool for personal use and experimentation. Roblox's
settings format and endpoints can change at any time. Use it only where doing
so is allowed; you are responsible for your own account and machine.

MIT licensed. See `LICENSE`.
