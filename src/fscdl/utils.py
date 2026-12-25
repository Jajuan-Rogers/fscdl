"""Utility helpers: URL normalization, filename safety, formatting, and error classification."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

AUDIO_EXTENSIONS = {
    ".mp3",
    ".m4a",
    ".opus",
    ".flac",
    ".wav",
    ".ogg",
    ".aac",
    ".webm",
    ".wma",
}

# Tracking / share parameters that add noise without affecting resource identity.
_STRIP_QUERY_PARAMS = {
    "si",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "in_system_playlist",
}

_FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
# Matches scdl/yt-dlp numeric IDs in square brackets (5+ digits), keeping years like [2024] or text like [Remix].
_BRACKETED_ID_RE = re.compile(r"\s*\[\s*\d{5,}\s*\]")

ErrorKind = Literal["transient", "rate_limit", "format", "postprocess", "stale_url", "permanent", "unknown"]


def strip_bracketed_numbers(name: str) -> str:
    """Strip random numeric IDs in square brackets (e.g. ``[1234567890]``) from a name or filename.

    Preserves file extensions (like ``.m4a`` / ``.mp3``), short numbers/years
    (like ``[2]`` or ``[2024]``), and text tags (like ``[Remix]``).
    """
    if not name:
        return name

    # Split only a trailing audio extension without treating '/' or '\\' as directory separators.
    dot = name.rfind(".")
    if dot > 0 and name[dot:].lower() in AUDIO_EXTENSIONS:
        stem, suffix = name[:dot], name[dot:]
    else:
        stem, suffix = name, ""

    cleaned, count = _BRACKETED_ID_RE.subn("", stem)
    if count == 0:
        return name
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" -_")
    if not cleaned:
        return name
    return f"{cleaned}{suffix}"


def normalize_auth_token(raw: str | None) -> str | None:
    """Clean a pasted SoundCloud OAuth token (strips quotes, whitespace, and 'OAuth '/'Bearer ' prefix)."""
    if raw is None:
        return None
    token = str(raw).strip().strip('"').strip("'").strip()
    if not token or token.lower() in ("none", "null", "unset"):
        return None
    for prefix in ("oauth ", "bearer "):
        if token.lower().startswith(prefix):
            token = token[len(prefix):].strip()
    return token or None


def mask_secret(value: str | None) -> str:
    """Return a masked display string for sensitive values like auth tokens."""
    if not value:
        return "not set"
    if len(value) <= 8:
        return "••••"
    return f"{value[:4]}…{value[-4:]}"


def is_ffmpeg_available() -> bool:
    """Return True if ffmpeg is installed and executable on PATH."""
    return shutil.which("ffmpeg") is not None


def looks_like_url(text: str) -> bool:
    """Return True if text looks like an HTTP(S) URL or SoundCloud link."""
    stripped = text.strip().lower()
    return stripped.startswith(("http://", "https://", "soundcloud.com/", "m.soundcloud.com/", "on.soundcloud.com/"))


def normalize_url(raw_url: str) -> str:
    """Normalize SoundCloud and general media URLs for reliable extraction.

    - Prepends ``https://`` when missing
    - Converts ``m.soundcloud.com`` to ``soundcloud.com``
    - Strips tracking query params like ``si=`` and ``utm_*``
    - Removes duplicate trailing slashes
    """
    url = raw_url.strip()
    if not url:
        return url

    if not re.match(r"^https?://", url, flags=re.IGNORECASE):
        url = f"https://{url.lstrip('/')}"

    parts = urlsplit(url)
    scheme = "https" if parts.scheme.lower() in ("http", "https") and "soundcloud.com" in parts.netloc.lower() else parts.scheme.lower()
    netloc = parts.netloc.lower()

    if netloc == "m.soundcloud.com" or netloc == "www.soundcloud.com":
        netloc = "soundcloud.com"

    # Preserve non-tracking query parameters (e.g. secret token `s-xxxx` or `t=`)
    query_items = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _STRIP_QUERY_PARAMS
    ]
    query = urlencode(query_items, doseq=True)

    path = parts.path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    # SoundCloud fragments like `#t=1:23` aren't needed for downloading the full track.
    fragment = "" if "soundcloud.com" in netloc else parts.fragment

    return urlunsplit((scheme, netloc, path, query, fragment))


def sanitize_filename(name: str, max_bytes: int = 160, fallback: str = "untitled") -> str:
    """Sanitize a string for safe cross-platform filesystem usage."""
    if not name:
        return fallback

    cleaned = _FORBIDDEN_CHARS_RE.sub("_", name)
    cleaned = strip_bracketed_numbers(cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        return fallback

    # Truncate safely by UTF-8 byte length (POSIX NAME_MAX is 255 bytes).
    encoded = cleaned.encode("utf-8")
    if len(encoded) > max_bytes:
        truncated = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" ._")
        cleaned = truncated or fallback

    # Avoid Windows reserved device names just in case.
    stem = cleaned.split(".")[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        cleaned = f"_{cleaned}"

    return cleaned


def resolve_output_target(raw_output: str | Path) -> tuple[Path, str | None, str | None]:
    """Classify an ``-o`` output argument as either a directory or an exact file path.

    Returns ``(directory, custom_stem, inferred_format)``.
    - If ``raw_output`` ends in a known audio extension (and isn't an existing dir),
      returns ``(parent_dir, stem, ext_without_dot)``.
    - Otherwise treats ``raw_output`` as a directory and returns ``(dir, None, None)``.
    """
    raw_str = str(raw_output)
    expanded = Path(os.path.expandvars(raw_str)).expanduser()

    if raw_str.endswith(("/", "\\")) or (expanded.exists() and expanded.is_dir()):
        return expanded.resolve(), None, None

    suffix = expanded.suffix.lower()
    if suffix in AUDIO_EXTENSIONS and expanded.name not in AUDIO_EXTENSIONS:
        fmt = suffix.lstrip(".")
        stem = sanitize_filename(expanded.stem, fallback="track")
        return expanded.parent.resolve(), stem, fmt

    return expanded.resolve(), None, None


def format_bytes(num_bytes: float | None) -> str:
    """Format byte count concisely (e.g. '4.2M', '812K')."""
    if num_bytes is None or num_bytes < 0:
        return "--"
    value = float(num_bytes)
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024.0 or unit == "T":
            if unit == "B":
                return f"{int(value)}{unit}"
            if value >= 100:
                return f"{value:.0f}{unit}"
            return f"{value:.1f}{unit}"
        value /= 1024.0
    return f"{value:.1f}T"


def format_speed(bytes_per_sec: float | None) -> str:
    """Format transfer speed concisely (e.g. '6.4M/s')."""
    if bytes_per_sec is None or bytes_per_sec <= 0:
        return "--/s"
    return f"{format_bytes(bytes_per_sec)}/s"


def format_eta(seconds: float | int | None) -> str:
    """Format ETA seconds concisely (e.g. '00:12', '1:04:02')."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_duration(seconds: float | int | None) -> str:
    """Format media duration as M:SS or H:MM:SS."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_rate_limit(limit: str | None) -> int | None:
    """Convert a human rate limit string like '2M' or '500K' to bytes/second."""
    if not limit:
        return None
    text = limit.strip().upper().replace("/S", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG]?B?)?", text)
    if not match:
        return None
    num = float(match.group(1))
    unit = (match.group(2) or "B")[0]
    mult = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3}.get(unit, 1)
    result = int(num * mult)
    return result if result > 0 else None


def classify_error(message: str, has_cookies: bool = False) -> ErrorKind:
    """Classify a yt-dlp error message to drive smart retries & format fallbacks."""
    low = message.lower()

    # Rate limits — back off harder and pause shared concurrency briefly
    if any(tok in low for tok in ("http error 429", "too many requests", "rate limit", "ratelimit")):
        return "rate_limit"

    # Expired signed URL / CDN 403 — fresh re-extraction usually fixes it
    if any(tok in low for tok in ("http error 403", "forbidden", "expired", "signature")):
        return "stale_url"

    # Postprocessor / ffmpeg / thumbnail / metadata failures — degrade postprocessing
    if any(
        tok in low
        for tok in (
            "postprocessing",
            "postprocessor",
            "ffprobe",
            "ffmpeg",
            "embedthumbnail",
            "embed metadata",
            "thumbnail",
            "mutagen",
            "error converting",
            "audio conversion failed",
            "file conversion failed",
            "metadata",
        )
    ):
        return "postprocess"

    # Format / codec / manifest issues — switch format selector immediately
    if any(
        tok in low
        for tok in (
            "requested format is not available",
            "no suitable format",
            "format is not available",
            "no audio format",
            "unable to extract",
            "no video formats found",
            "m3u8",
            "empty media",
            "unsupported url",
        )
    ):
        return "format"

    # Definitely gone / unavailable — don't waste minutes retrying endlessly
    permanent_tokens = (
        "this track is no longer available",
        "track has been removed",
        "has been deleted",
        "account has been suspended",
        "user has not uploaded",
        "geo-restricted",
        "not available in your country",
        "drm protected",
    )
    if any(tok in low for tok in permanent_tokens):
        return "permanent"

    if not has_cookies and any(
        tok in low
        for tok in (
            "go+ track",
            "subscriber-only",
            "members-only",
            "private track",
            "sign in to confirm",
            "login required",
            "requires authentication",
        )
    ):
        return "permanent"

    # Transient network / server / fragment hiccups — retry with backoff
    transient_tokens = (
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "connection refused",
        "temporarily unavailable",
        "temporary failure",
        "name resolution",
        "network is unreachable",
        "incomplete read",
        "content too short",
        "did not get any data blocks",
        "unable to download",
        "http error 5",
        "502 bad gateway",
        "503 service unavailable",
        "504 gateway timeout",
        "500 internal server error",
        "ssl",
        "eof occurred",
        "broken pipe",
        "fragment",
        "read error",
        "socket",
        "http error 404",  # SoundCloud CDN edge nodes intermittently 404 during propagation
    )
    if any(tok in low for tok in transient_tokens):
        return "transient"

    return "unknown"


def clean_error_message(message: str, max_len: int = 160) -> str:
    """Strip yt-dlp prefixes and ANSI escape codes for clean user-facing errors."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", message or "")
    text = re.sub(r"^ERROR:\s*", "", text.strip(), flags=re.IGNORECASE)
    text = re.sub(r"^\[[^\]]+\]\s*[^:]*:\s*", "", text).strip()
    text = _WHITESPACE_RE.sub(" ", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text or "unknown error"
