"""Cross-platform OS / Linux distro detection and path configuration."""

from __future__ import annotations

import os
import platform
import re
import sys
from pathlib import Path
from typing import Literal

OSName = Literal["linux", "macos", "windows"]


def detect_os() -> OSName:
    """Detect normalized operating system name: 'linux', 'macos', or 'windows'."""
    plat = sys.platform.lower()
    if plat.startswith("win") or platform.system().lower() == "windows":
        return "windows"
    if plat == "darwin" or platform.system().lower() == "darwin":
        return "macos"
    return "linux"


def _parse_os_release_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            data[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        return {}
    return data


def detect_linux_distro() -> str | None:
    """Detect the Linux distribution identifier (e.g. 'ubuntu', 'arch', 'fedora').

    Returns ``None`` on non-Linux platforms or when distro metadata is unavailable.
    """
    if detect_os() != "linux":
        return None

    info: dict[str, str] = {}
    if hasattr(platform, "freedesktop_os_release"):
        try:
            info = platform.freedesktop_os_release()
        except OSError:
            info = {}

    if not info:
        for candidate in (Path("/etc/os-release"), Path("/usr/lib/os-release")):
            if candidate.exists():
                info = _parse_os_release_file(candidate)
                if info:
                    break

    distro_id = (info.get("ID") or "").strip().lower()
    if distro_id:
        return distro_id
    pretty = (info.get("PRETTY_NAME") or info.get("NAME") or "").strip()
    if pretty:
        return pretty.lower()
    return None


def detect_platform() -> tuple[OSName, str | None]:
    """Return ``(os_name, distro)`` where ``distro`` is set only on Linux."""
    os_name = detect_os()
    distro = detect_linux_distro() if os_name == "linux" else None
    return os_name, distro


def get_config_dir(os_name: str | None = None) -> Path:
    """Return the platform-appropriate configuration directory for fscdl.

    - Windows: ``%APPDATA%\\fscdl`` (fallback: ``~/AppData/Roaming/fscdl``)
    - Linux:   ``$XDG_CONFIG_HOME/fscdl`` (fallback: ``~/.config/fscdl``)
    - macOS:   ``~/.config/fscdl``
    """
    target_os = (os_name or detect_os()).lower()

    if target_os == "windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "fscdl"
        return Path.home() / "AppData" / "Roaming" / "fscdl"

    if target_os == "linux":
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            xdg_path = Path(xdg).expanduser()
            if xdg_path.is_absolute():
                return xdg_path / "fscdl"

    return Path.home() / ".config" / "fscdl"


def default_config_file(os_name: str | None = None) -> Path:
    """Return the platform-appropriate path to ``fscdl.json``."""
    return get_config_dir(os_name) / "fscdl.json"


def default_archive_file(os_name: str | None = None) -> Path:
    """Return the platform-appropriate path to ``archive.txt``."""
    return get_config_dir(os_name) / "archive.txt"


def _read_xdg_music_dir() -> Path | None:
    user_dirs = get_config_dir("linux").parent / "user-dirs.dirs"
    if not user_dirs.exists():
        return None
    try:
        content = user_dirs.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = re.search(r'^XDG_MUSIC_DIR\s*=\s*"([^"]+)"', content, flags=re.MULTILINE)
    if not match:
        return None
    raw = match.group(1).replace("$HOME", str(Path.home()))
    return Path(os.path.expandvars(raw)).expanduser()


def get_default_music_dir(os_name: str | None = None) -> Path:
    """Return a sensible platform-appropriate music folder (``.../Music/fscdl``)."""
    target_os = (os_name or detect_os()).lower()
    if target_os == "linux":
        xdg_music = _read_xdg_music_dir()
        if xdg_music is not None:
            return xdg_music / "fscdl"
    return Path.home() / "Music" / "fscdl"
