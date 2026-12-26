"""Persistent configuration management for fscdl (~/.config/fscdl/fscdl.json)."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from fscdl.platform_info import (
    default_archive_file,
    default_config_file,
    detect_platform,
)
from fscdl.utils import normalize_auth_token

VALID_AUDIO_FORMATS = ("best", "mp3", "m4a", "opus", "flac", "wav", "ogg", "aac")

KEY_ALIASES: dict[str, str] = {
    # default_output
    "output": "default_output",
    "out": "default_output",
    "o": "default_output",
    "path": "default_output",
    "dir": "default_output",
    "directory": "default_output",
    "default_dir": "default_output",
    "default_path": "default_output",
    "default_output": "default_output",
    # filename_template
    "template": "filename_template",
    "tmpl": "filename_template",
    "filename_template": "filename_template",
    # playlist_subfolder
    "subfolder": "playlist_subfolder",
    "playlist_subfolder": "playlist_subfolder",
    # audio_format
    "format": "audio_format",
    "fmt": "audio_format",
    "audio_format": "audio_format",
    # audio_quality
    "quality": "audio_quality",
    "audio_quality": "audio_quality",
    # concurrency
    "jobs": "concurrency",
    "workers": "concurrency",
    "threads": "concurrency",
    "concurrency": "concurrency",
    # fragment_concurrency
    "fragments": "fragment_concurrency",
    "fragment_jobs": "fragment_concurrency",
    "fragment_concurrency": "fragment_concurrency",
    # retries
    "retries": "retries",
    "max_retries": "retries",
    # recovery_pass
    "recovery": "recovery_pass",
    "recovery_pass": "recovery_pass",
    # metadata & thumbnail
    "metadata": "embed_metadata",
    "embed_metadata": "embed_metadata",
    "thumbnail": "embed_thumbnail",
    "artwork": "embed_thumbnail",
    "cover": "embed_thumbnail",
    "embed_thumbnail": "embed_thumbnail",
    # kitty artwork preview
    "kitty_artwork": "kitty_artwork",
    "show_artwork": "kitty_artwork",
    "icat": "kitty_artwork",
    # archive
    "archive": "use_archive",
    "use_archive": "use_archive",
    "archive_file": "archive_file",
    # auth / cookies
    "token": "auth_token",
    "auth": "auth_token",
    "oauth": "auth_token",
    "oauth_token": "auth_token",
    "auth_token": "auth_token",
    "cookies": "cookies_file",
    "cookies_file": "cookies_file",
    "browser": "cookies_from_browser",
    "cookies_from_browser": "cookies_from_browser",
    # network
    "rate_limit": "rate_limit",
    "limit_rate": "rate_limit",
    "timeout": "socket_timeout",
    "socket_timeout": "socket_timeout",
    # overwrite / skip
    "skip_existing": "skip_existing",
    "overwrite": "overwrite",
    # platform (auto-detected on first use)
    "os": "os",
    "distro": "distro",
}

INT_FIELDS = {
    "concurrency": (0, 512),  # 0 = all playlist tracks in parallel (auto-capped safely for huge playlists)
    "fragment_concurrency": (1, 32),
    "retries": (0, 25),
    "socket_timeout": (5, 300),
}

BOOL_FIELDS = {
    "playlist_subfolder",
    "recovery_pass",
    "embed_metadata",
    "embed_thumbnail",
    "kitty_artwork",
    "use_archive",
    "skip_existing",
    "overwrite",
}

OPTIONAL_STR_FIELDS = {
    "default_output",
    "auth_token",
    "cookies_file",
    "cookies_from_browser",
    "rate_limit",
    "os",
    "distro",
}

PATH_FIELDS = {
    "default_output",
    "archive_file",
    "cookies_file",
}


def get_config_path() -> Path:
    """Return the platform-appropriate path to fscdl's JSON config file.

    - Linux:   ``$XDG_CONFIG_HOME/fscdl/fscdl.json`` (default ``~/.config/fscdl/fscdl.json``)
    - macOS:   ``~/.config/fscdl/fscdl.json``
    - Windows: ``%APPDATA%\\fscdl\\fscdl.json``

    Respects the ``FSCDL_CONFIG`` environment variable for overrides.
    """
    override = os.environ.get("FSCDL_CONFIG")
    if override:
        return Path(os.path.expandvars(override)).expanduser()
    return default_config_file()


def default_archive_path() -> str:
    """Return the default download archive file path string."""
    override = os.environ.get("FSCDL_CONFIG")
    if override:
        return str(Path(os.path.expandvars(override)).expanduser().parent / "archive.txt")
    return str(default_archive_file())


@dataclass
class Config:
    """User configuration persisted at the platform config path."""

    default_output: str | None = None
    filename_template: str = "%(uploader)s - %(title)s.%(ext)s"
    playlist_subfolder: bool = True
    audio_format: str = "best"
    audio_quality: str = "0"
    concurrency: int = 0
    fragment_concurrency: int = 8
    retries: int = 5
    recovery_pass: bool = True
    embed_metadata: bool = True
    embed_thumbnail: bool = True
    kitty_artwork: bool = True
    use_archive: bool = False
    archive_file: str = field(default_factory=default_archive_path)
    auth_token: str | None = None
    cookies_file: str | None = None
    cookies_from_browser: str | None = None
    rate_limit: str | None = None
    socket_timeout: int = 20
    skip_existing: bool = True
    overwrite: bool = False
    os: str | None = None
    distro: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize config to a JSON-friendly dictionary."""
        return asdict(self)

    def resolved_output_dir(self) -> Path | None:
        """Return expanded default_output as a Path if configured."""
        if not self.default_output:
            return None
        return Path(os.path.expandvars(self.default_output)).expanduser()

    def resolved_archive_path(self) -> Path:
        """Return expanded archive_file path."""
        raw = self.archive_file or default_archive_path()
        return Path(os.path.expandvars(raw)).expanduser()


def resolve_key(key: str) -> str:
    """Normalize a user-supplied config key or alias to a canonical field name."""
    normalized = key.strip().lower().replace("-", "_")
    if normalized in KEY_ALIASES:
        return KEY_ALIASES[normalized]
    valid_names = ", ".join(f.name for f in fields(Config))
    raise ValueError(f"Unknown config key {key!r}. Valid keys: {valid_names}")


def _coerce_bool(value: Any, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on", "y"):
            return True
        if low in ("false", "0", "no", "off", "n"):
            return False
    raise ValueError(f"Expected boolean for {key!r}, got {value!r}")


def _coerce_value(key: str, raw: Any) -> Any:
    """Validate and coerce a raw config value for the given canonical key."""
    if key in BOOL_FIELDS:
        return _coerce_bool(raw, key)

    if key in INT_FIELDS:
        low, high = INT_FIELDS[key]
        if isinstance(raw, bool):
            raise ValueError(f"Expected integer for {key!r}, got {raw!r}")
        if key == "concurrency" and isinstance(raw, str):
            if raw.strip().lower() in ("all", "max", "auto", "unlimited"):
                return 0
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Expected integer for {key!r}, got {raw!r}") from exc
        return max(low, min(high, val))

    if key == "auth_token":
        return normalize_auth_token(None if raw is None else str(raw))

    if key in OPTIONAL_STR_FIELDS:
        if raw is None:
            return None
        text = str(raw).strip()
        if text.lower() in ("", "none", "null", "unset"):
            return None
        if key in PATH_FIELDS:
            return str(Path(os.path.expandvars(text)).expanduser().resolve())
        return text

    if key == "audio_format":
        fmt = str(raw).strip().lower().lstrip(".")
        if fmt == "original":
            fmt = "best"
        if fmt not in VALID_AUDIO_FORMATS:
            allowed = ", ".join(VALID_AUDIO_FORMATS)
            raise ValueError(f"Invalid audio_format {raw!r}. Allowed: {allowed}")
        return fmt

    if key == "archive_file":
        text = str(raw).strip()
        if not text:
            return default_archive_path()
        return str(Path(os.path.expandvars(text)).expanduser().resolve())

    if key == "filename_template":
        text = str(raw).strip()
        if not text:
            raise ValueError("filename_template cannot be empty")
        return text

    if key == "audio_quality":
        text = str(raw).strip()
        if not text:
            return "0"
        return text

    return raw


def load_config(path: Path | None = None) -> tuple[Config, str | None]:
    """Load config from disk, returning ``(config, warning_message)``.

    Never raises on missing or corrupted JSON — falls back safely to defaults
    while preserving any valid keys it can recover.
    """
    cfg_path = path or get_config_path()
    defaults = Config()

    if not cfg_path.exists():
        return defaults, None

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        return defaults, f"Could not read config at {cfg_path} ({exc}); using defaults."

    if not isinstance(data, dict):
        return defaults, f"Config at {cfg_path} must be a JSON object; using defaults."

    valid_field_names = {f.name for f in fields(Config)}
    warnings: list[str] = []
    kwargs: dict[str, Any] = defaults.to_dict()

    for key, value in data.items():
        norm_key = key.strip().lower().replace("-", "_")
        if key in valid_field_names:
            canonical = key
        elif norm_key in KEY_ALIASES:
            canonical = KEY_ALIASES[norm_key]
            # Never let an alias overwrite an explicit canonical key in the same file.
            if canonical in data:
                continue
        else:
            continue
        try:
            kwargs[canonical] = _coerce_value(canonical, value)
        except ValueError as exc:
            warnings.append(str(exc))

    warning_msg = "; ".join(warnings) if warnings else None
    return Config(**kwargs), warning_msg


def save_config(cfg: Config, path: Path | None = None) -> Path:
    """Atomically write ``cfg`` to JSON on disk and return the saved path."""
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(cfg.to_dict(), indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".fscdl-",
        suffix=".tmp",
        dir=str(cfg_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if cfg.auth_token and os.name == "posix":
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
        os.replace(tmp_name, cfg_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return cfg_path


def ensure_platform_config(path: Path | None = None) -> tuple[Config, str | None]:
    """Load config and, on first use (when ``os`` is unset), detect and save OS/distro once.

    Once ``os`` is saved in the config file, detection is skipped on subsequent runs.
    """
    cfg_path = path or get_config_path()
    cfg, warning = load_config(cfg_path)
    if cfg.os is None:
        os_name, distro = detect_platform()
        cfg.os = os_name
        cfg.distro = distro
        try:
            save_config(cfg, cfg_path)
        except OSError:
            pass
    return cfg, warning


def set_config_value(key: str, raw_value: str, path: Path | None = None) -> tuple[str, Any, Path]:
    """Update a single setting in the config file and save atomically.

    Returns ``(canonical_key, coerced_value, saved_path)``.
    """
    canonical = resolve_key(key)
    coerced = _coerce_value(canonical, raw_value)
    cfg, _ = ensure_platform_config(path)
    setattr(cfg, canonical, coerced)
    saved_path = save_config(cfg, path)
    return canonical, coerced, saved_path


def reset_config(path: Path | None = None) -> tuple[Config, Path]:
    """Reset the config file to default values (preserving detected OS/distro) and return ``(config, path)``."""
    os_name, distro = detect_platform()
    cfg = Config(os=os_name, distro=distro)
    saved_path = save_config(cfg, path)
    return cfg, saved_path
