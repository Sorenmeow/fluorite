"""Locate Roblox installations and their bundled CA stores."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

BOOTSTRAPPERS = (
    "Roblox",
    "Bloxstrap",
    "Fishstrap",
    "Voidstrap",
    "Froststrap",
    "Plexity",
    "Ramphastos",
)


@dataclass(frozen=True)
class Bundle:
    cacert: Path
    version_dir: Path
    source: str

    @property
    def label(self) -> str:
        return f"{self.source}: {self.version_dir.name}"


@dataclass
class Discovery:
    bundles: list[Bundle] = field(default_factory=list)
    roots: list[Path] = field(default_factory=list)
    scanned: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.bundles)


def _home() -> Path:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            import pwd

            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except Exception:
            pass
    return Path.home()


def _local_appdata() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or _home() / "AppData" / "Local")
    return _home() / "AppData" / "Local"


def candidate_version_dirs() -> list[tuple[Path, str]]:
    """Return (Versions directory, source label) pairs that may exist."""
    out: list[tuple[Path, str]] = []
    if os.name == "nt":
        local = _local_appdata()
        for name in BOOTSTRAPPERS:
            out.append((local / name / "Versions", name))
        out.append((local / "Roblox" / "Versions", "Roblox"))
    else:
        home = _home()
        out.append((home / ".local" / "share" / "vinegar" / "versions", "Vinegar"))
        out.append((home / ".var" / "app" / "org.vinegarhq.Sober" / "data" / "sober", "Sober"))
        out.append((home / ".local" / "share" / "sober", "Sober"))
        for wine_root in (
            home / ".wine" / "drive_c" / "users",
            home / ".local" / "share" / "wine" / "drive_c" / "users",
        ):
            if wine_root.is_dir():
                try:
                    for user_dir in wine_root.iterdir():
                        out.append(
                            (
                                user_dir / "AppData" / "Local" / "Roblox" / "Versions",
                                "Wine",
                            )
                        )
                except OSError:
                    pass
        steam_roots = [
            home / ".steam" / "steam" / "steamapps" / "compatdata",
            home / ".local" / "share" / "Steam" / "steamapps" / "compatdata",
            home
            / ".var"
            / "app"
            / "com.valvesoftware.Steam"
            / ".local"
            / "share"
            / "Steam"
            / "steamapps"
            / "compatdata",
        ]
        for root in steam_roots:
            if not root.is_dir():
                continue
            try:
                for prefix in root.iterdir():
                    users = prefix / "pfx" / "drive_c" / "users"
                    if not users.is_dir():
                        continue
                    try:
                        for user_dir in users.iterdir():
                            out.append(
                                (
                                    user_dir
                                    / "AppData"
                                    / "Local"
                                    / "Roblox"
                                    / "Versions",
                                    "Proton",
                                )
                            )
                    except OSError:
                        pass
            except OSError:
                pass
    override = os.environ.get("FLUORITE_ROBLOX_DIR")
    if override:
        out.insert(0, (Path(override).expanduser(), "Custom"))
    return out


def _bundle_from_dir(version_dir: Path, source: str) -> Bundle | None:
    cacert = version_dir / "ssl" / "cacert.pem"
    if cacert.is_file():
        return Bundle(cacert=cacert, version_dir=version_dir, source=source)
    return None


def discover() -> Discovery:
    result = Discovery()
    seen: set[Path] = set()
    for versions_dir, source in candidate_version_dirs():
        if not versions_dir.is_dir():
            continue
        result.roots.append(versions_dir)
        try:
            entries = list(versions_dir.iterdir())
        except OSError:
            continue
        result.scanned += 1
        for entry in entries:
            if not entry.is_dir():
                continue
            bundle = _bundle_from_dir(entry, source)
            if bundle and bundle.cacert not in seen:
                seen.add(bundle.cacert)
                result.bundles.append(bundle)
        # Sober keeps its data in a nested tree rather than Versions/<hash>.
        if source == "Sober":
            try:
                for cacert in versions_dir.rglob("cacert.pem"):
                    if cacert in seen or "ssl" not in cacert.parts:
                        continue
                    seen.add(cacert)
                    result.bundles.append(
                        Bundle(cacert=cacert, version_dir=cacert.parent.parent, source=source)
                    )
            except OSError:
                pass
    return result


def running() -> bool:
    if os.name == "nt":
        flags = 0
        try:
            flags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        except AttributeError:
            pass
        for image in ("RobloxPlayerBeta.exe", "RobloxStudioBeta.exe"):
            try:
                result = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    creationflags=flags,
                )
                if image.lower() in result.stdout.lower():
                    return True
            except Exception:
                continue
        return False
    try:
        result = subprocess.run(
            ["pgrep", "-af", "RobloxPlayerBeta|sober|RobloxStudio"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False
