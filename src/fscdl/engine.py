"""Fast, ultra-robust yt-dlp download engine with retries, format fallback, and recovery pass."""

from __future__ import annotations

import json
import math
import os
import random
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fscdl.artwork import extract_artwork_url
from fscdl.config import Config
from fscdl.manifest import PlaylistManifest, open_or_create_manifest
from fscdl.ui import DownloadDisplay
from fscdl.utils import (
    AUDIO_EXTENSIONS,
    classify_error,
    clean_error_message,
    is_ffmpeg_available,
    normalize_auth_token,
    normalize_url,
    parse_rate_limit,
    sanitize_filename,
    strip_bracketed_numbers,
)

# Format selector cascade: fastest/highest-quality first -> safest universal fallbacks last.
_BEST_AUDIO_PRIMARY = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[ext=mp3]/bestaudio/best"
_M4A_PRIMARY = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[ext=mp4]/hls_aac_160/hls_aac_96/bestaudio/best"
_PROGRESSIVE_AAC_FALLBACK = "hls_aac_160/hls_aac_96/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
_PROGRESSIVE_MP3_FALLBACK = (
    "http_mp3_128/hls_mp3_128/http_mp3_1_0/hls_mp3_1_0/"
    "http_opus_64/hls_opus_64/bestaudio/best"
)

# Errors that indicate resuming a corrupt partial file might fail forever.
_BAD_PART_TOKENS = ("moov atom not found", "invalid data", "content too short", "corrupt")


@dataclass(frozen=True)
class DownloadStrategy:
    """Single download configuration step in the resilience fallback cascade."""

    name: str
    fmt: str | None
    convert_format: str | None
    embed_metadata: bool
    embed_thumbnail: bool
    hls_prefer_native: bool = True

    def signature(self) -> tuple[Any, ...]:
        return (
            self.fmt,
            self.convert_format,
            self.embed_metadata,
            self.embed_thumbnail,
            self.hls_prefer_native,
        )


@dataclass
class TrackTarget:
    """A resolved track entry ready to be downloaded."""

    task_id: str
    url: str
    title: str
    uploader: str = ""
    playlist_index: int | None = None
    playlist_title: str | None = None
    playlist_count: int | None = None
    entry_id: str | None = None
    extractor: str = ""
    custom_stem: str | None = None
    artwork_url: str | None = None

    @property
    def archive_key(self) -> str | None:
        if not self.entry_id:
            return None
        prefix = (self.extractor or "soundcloud").lower().split(":")[0]
        return f"{prefix} {self.entry_id}"

    @property
    def display_title(self) -> str:
        if self.custom_stem:
            return self.custom_stem
        clean_title = strip_bracketed_numbers(self.title or "")
        if self.uploader and clean_title and self.uploader.lower() not in clean_title.lower():
            return f"{self.uploader} - {clean_title}"
        return clean_title or self.url


@dataclass
class TrackResult:
    """Outcome of attempting to download a single track."""

    target: TrackTarget
    status: str  # "done" | "skipped" | "failed"
    filepath: str | None = None
    error: str = ""
    error_kind: str = ""
    strategy_used: str = ""
    attempts: int = 0
    recovered: bool = False
    artwork_url: str | None = None
    duration: float | int | None = None


@dataclass
class RunSummary:
    """Aggregate summary for an entire download invocation."""

    output_dir: Path
    succeeded: int = 0
    skipped: int = 0
    failed: int = 0
    recovered: int = 0
    elapsed: float = 0.0
    results: list[TrackResult] = field(default_factory=list)
    failed_items: list[tuple[str, str]] = field(default_factory=list)
    is_playlist: bool = False
    collection_title: str = ""
    collection_artwork_url: str | None = None

    @property
    def exit_code(self) -> int:
        return 0 if self.failed == 0 else 1


class _QuietLogger:
    """Captures yt-dlp log output without leaking text onto the Rich Live terminal."""

    def __init__(self) -> None:
        self.last_error: str = ""
        self.warnings: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def error(self, msg: str) -> None:
        self.last_error = msg


def build_strategies(
    *,
    requested_format: str,
    embed_metadata: bool,
    embed_thumbnail: bool,
    ffmpeg_available: bool,
    start_with_fallback: bool = False,
) -> list[DownloadStrategy]:
    """Construct a deduplicated fallback cascade from best quality to safest stream."""
    fmt_choice = (requested_format or "best").lower().lstrip(".")
    convert_target = fmt_choice if (fmt_choice != "best" and ffmpeg_available) else None

    if fmt_choice == "best":
        primary_fmt = _BEST_AUDIO_PRIMARY
    elif fmt_choice in ("m4a", "aac"):
        primary_fmt = _M4A_PRIMARY
    else:
        primary_fmt = f"bestaudio[ext={fmt_choice}]/bestaudio/best"

    want_meta = embed_metadata and ffmpeg_available
    want_thumb = embed_thumbnail and ffmpeg_available

    raw_candidates: list[DownloadStrategy] = [
        DownloadStrategy(
            name="primary",
            fmt=primary_fmt,
            convert_format=convert_target,
            embed_metadata=want_meta,
            embed_thumbnail=want_thumb,
            hls_prefer_native=True,
        ),
        DownloadStrategy(
            name="no_thumb",
            fmt=primary_fmt,
            convert_format=convert_target,
            embed_metadata=want_meta,
            embed_thumbnail=False,
            hls_prefer_native=True,
        ),
        DownloadStrategy(
            name="raw_audio",
            fmt=primary_fmt,
            convert_format=None,
            embed_metadata=False,
            embed_thumbnail=False,
            hls_prefer_native=True,
        ),
    ]
    if fmt_choice in ("m4a", "aac"):
        raw_candidates.append(
            DownloadStrategy(
                name="hls_aac",
                fmt=_PROGRESSIVE_AAC_FALLBACK,
                convert_format=convert_target,
                embed_metadata=False,
                embed_thumbnail=False,
                hls_prefer_native=True,
            )
        )
    raw_candidates.extend(
        [
            DownloadStrategy(
                name="progressive_mp3",
                fmt=_PROGRESSIVE_MP3_FALLBACK,
                convert_format=None,
                embed_metadata=False,
                embed_thumbnail=False,
                hls_prefer_native=True,
            ),
            DownloadStrategy(
                name="any_format",
                fmt=None,
                convert_format=None,
                embed_metadata=False,
                embed_thumbnail=False,
                hls_prefer_native=False,
            ),
        ]
    )

    deduped: list[DownloadStrategy] = []
    seen: set[tuple[Any, ...]] = set()
    for strat in raw_candidates:
        sig = strat.signature()
        if sig in seen:
            continue
        seen.add(sig)
        deduped.append(strat)

    if start_with_fallback and len(deduped) > 1:
        # On recovery pass, try safer raw/progressive streams first if primary was already tried.
        return deduped[1:] + deduped[:1]
    return deduped


def _default_ydl_factory(opts: dict[str, Any]) -> Any:
    """Lazily import yt-dlp so CLI startup for config/help stays instant."""
    import yt_dlp

    return yt_dlp.YoutubeDL(opts)


def _find_existing_file(
    directory: Path,
    stem: str,
    expected_ext: str | None = None,
) -> Path | None:
    """Return an existing non-empty audio file matching ``stem`` in ``directory``.

    When ``expected_ext`` is given (e.g. ``'m4a'``), only matches that exact
    extension so requesting ``song.m4a`` does not falsely skip when only
    ``song.mp3`` exists.
    """
    exts = (f".{expected_ext.lower().lstrip('.')}",) if expected_ext else tuple(AUDIO_EXTENSIONS)
    for ext in exts:
        candidate = directory / f"{stem}{ext}"
        try:
            if candidate.exists() and candidate.stat().st_size > 1024:
                return candidate
        except OSError:
            continue
    return None


def _clean_downloaded_filename(path_str: str, *, overwrite: bool = False) -> str:
    """Rename a downloaded file to strip random bracketed numbers (e.g. ``[1234567890]``)."""
    try:
        src = Path(path_str)
        if not src.exists() or not src.is_file():
            return path_str
        cleaned_name = strip_bracketed_numbers(src.name)
        if cleaned_name == src.name:
            return path_str
        dst = src.with_name(cleaned_name)
        if dst.exists() and dst != src and not overwrite:
            return path_str
        src.replace(dst)
        return str(dst)
    except OSError:
        return path_str


_INDEX_PREFIX_RE = re.compile(r"^(\d{1,5}\s*-\s*)")


def update_audio_metadata(
    filepath: Path,
    *,
    title: str | None = None,
    artist: str | None = None,
    ffmpeg_available: bool = True,
    timeout: float = 30.0,
) -> bool:
    """Losslessly update embedded ``title`` / ``artist`` tags using ``ffmpeg -c copy``.

    Preserves audio streams, existing tags, and embedded cover art without
    re-encoding. Atomically replaces ``filepath`` on success and leaves the
    original file untouched if ``ffmpeg`` is unavailable or fails.
    """
    if not ffmpeg_available or (title is None and artist is None):
        return False
    if not filepath.exists() or not filepath.is_file():
        return False

    suffix = filepath.suffix or ".m4a"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".fscdl-meta-",
        suffix=suffix,
        dir=str(filepath.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(filepath),
        "-map",
        "0",
        "-map_metadata",
        "0",
        "-c",
        "copy",
    ]
    if title is not None:
        cmd.extend(["-metadata", f"title={title}"])
    if artist is not None:
        cmd.extend(["-metadata", f"artist={artist}"])
    cmd.append(str(tmp_path))

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
        if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
            os.replace(tmp_path, filepath)
            return True
    except Exception:
        pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return False


def _is_non_empty_file(path_str: str | None) -> bool:
    if not path_str:
        return False
    try:
        p = Path(path_str)
        return p.exists() and p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def _cleanup_corrupt_partials(paths: list[str]) -> None:
    for raw in paths:
        if not raw:
            continue
        for candidate in (Path(raw), Path(f"{raw}.part"), Path(f"{raw}.ytdl")):
            try:
                if candidate.exists() and candidate.suffix in (".part", ".ytdl"):
                    candidate.unlink(missing_ok=True)
                elif candidate.exists() and candidate.stat().st_size == 0:
                    candidate.unlink(missing_ok=True)
            except OSError:
                pass


def _salvage_audio_file(directory: Path, recorded_paths: list[str], started_at: float) -> Path | None:
    """If postprocessing failed after audio finished downloading, find the saved audio file."""
    for raw in reversed(recorded_paths):
        p = Path(raw)
        if p.exists() and p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and p.stat().st_size > 1024:
            return p
        # Check same stem with any audio extension
        if p.parent.exists():
            hit = _find_existing_file(p.parent, p.stem)
            if hit is not None:
                return hit

    # Last resort: any newly created audio file in directory matching start window
    try:
        for child in directory.iterdir():
            if (
                child.is_file()
                and child.suffix.lower() in AUDIO_EXTENSIONS
                and child.stat().st_size > 1024
                and child.stat().st_mtime >= started_at - 1.0
            ):
                return child
    except OSError:
        pass
    return None


class DownloadArchive:
    """Thread-safe download archive backed by a plain text file compatible with yt-dlp."""

    def __init__(self, path: Path, enabled: bool) -> None:
        self.path = path
        self.enabled = enabled
        self._lock = threading.Lock()
        self._entries: set[str] = set()
        if enabled and path.exists():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    stripped = line.strip()
                    if stripped:
                        self._entries.add(stripped)
            except OSError:
                pass

    def contains(self, key: str | None) -> bool:
        if not self.enabled or not key:
            return False
        with self._lock:
            return key in self._entries

    def add(self, key: str | None) -> None:
        if not self.enabled or not key:
            return
        with self._lock:
            if key in self._entries:
                return
            self._entries.add(key)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(f"{key}\n")
            except OSError:
                pass


def _is_soundcloud_url(url: str | None) -> bool:
    if not url:
        return False
    low = url.lower()
    return "soundcloud.com" in low or "sndcdn.com" in low


def resolve_authenticated_likes_url(auth_token: str, timeout: float = 10.0) -> tuple[str, str | None]:
    """Resolve the signed-in SoundCloud user's likes URL via ``/me`` using an OAuth token.

    Returns ``(likes_url, username)``. Raises ``RuntimeError`` without ever
    including the raw token in the error message.
    """
    token = normalize_auth_token(auth_token)
    if not token:
        raise RuntimeError("SoundCloud auth token is empty or invalid.")

    req = urllib.request.Request(
        "https://api-v2.soundcloud.com/me",
        headers={
            "Authorization": f"OAuth {token}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (fscdl)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError(
                f"SoundCloud rejected the auth token (HTTP {exc.code}). Check or refresh your token."
            ) from exc
        raise RuntimeError(f"SoundCloud API error while resolving likes (HTTP {exc.code}).") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not contact SoundCloud API to resolve likes ({clean_error_message(str(exc))}).") from exc

    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected response from SoundCloud /me endpoint.")

    username = payload.get("username") or payload.get("permalink")
    permalink_url = (payload.get("permalink_url") or "").strip().rstrip("/")
    if permalink_url and _is_soundcloud_url(permalink_url):
        likes_url = permalink_url if permalink_url.endswith("/likes") else f"{permalink_url}/likes"
        return likes_url, (str(username) if username else None)

    permalink = (payload.get("permalink") or "").strip().strip("/")
    if permalink:
        return f"https://soundcloud.com/{permalink}/likes", (str(username) if username else permalink)

    raise RuntimeError("SoundCloud /me response did not include a user profile URL.")


class DownloadEngine:
    """Concurrent, fault-tolerant SoundCloud downloader built on yt-dlp."""

    def __init__(
        self,
        config: Config,
        *,
        output_dir: Path,
        custom_stem: str | None = None,
        display: DownloadDisplay | None = None,
        ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
        ffmpeg_available: bool | None = None,
        dry_run: bool = False,
        base_backoff: float = 1.0,
        max_backoff: float = 20.0,
    ) -> None:
        self.config = config
        self.output_dir = output_dir
        self.custom_stem = custom_stem
        self.display = display
        self._ydl_factory = ydl_factory or _default_ydl_factory
        self.ffmpeg_available = is_ffmpeg_available() if ffmpeg_available is None else ffmpeg_available
        self.dry_run = dry_run
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff

        self.archive = DownloadArchive(config.resolved_archive_path(), enabled=config.use_archive)
        self._cancel = threading.Event()
        self._cooldown_lock = threading.Lock()
        self._rename_lock = threading.Lock()
        self._cooldown_until = 0.0
        self._auth_token = normalize_auth_token(config.auth_token)
        self._has_cookies = bool(config.cookies_file or config.cookies_from_browser or self._auth_token)
        self._warned_no_ffmpeg = False

    def cancel(self) -> None:
        """Signal all active workers to stop gracefully."""
        self._cancel.set()

    def _effective_workers(self, count: int) -> int:
        """Return the parallel worker count for ``count`` tracks."""
        auto_parallel_cap = 64
        if count <= 0:
            return 1
        if self.config.concurrency <= 0:
            return max(1, min(count, auto_parallel_cap))
        return max(1, min(self.config.concurrency, count))

    def _wait_cooldown(self) -> None:
        while not self._cancel.is_set():
            with self._cooldown_lock:
                wait = self._cooldown_until - time.monotonic()
            if wait <= 0:
                return
            self._cancel.wait(timeout=min(wait, 0.5))

    def _trigger_cooldown(self, seconds: float) -> None:
        with self._cooldown_lock:
            target = time.monotonic() + seconds
            if target > self._cooldown_until:
                self._cooldown_until = target

    def _sleep(self, seconds: float) -> bool:
        """Interruptible sleep; returns True if cancelled."""
        if seconds <= 0:
            return self._cancel.is_set()
        return self._cancel.wait(timeout=seconds)

    def _base_ydl_opts(self, logger: _QuietLogger, *, for_url: str | None = None) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": logger,
            "socket_timeout": self.config.socket_timeout,
            "retries": 3,
            "fragment_retries": 5,
            "file_access_retries": 3,
            "extractor_retries": 3,
            "concurrent_fragment_downloads": self.config.fragment_concurrency,
            "http_chunk_size": 10 * 1024 * 1024,  # 10 MB chunks for fast progressive downloads
            "continuedl": True,
            "part": True,
            "nopart": False,
            "windowsfilenames": True,
            "trim_file_name": 180,
            "ignoreerrors": False,
            "noplaylist": False,
            "geo_bypass": True,
            "source_address": None,
            "nocolor": True,
        }
        if self._auth_token and (for_url is None or _is_soundcloud_url(for_url)):
            # yt-dlp's SoundCloud extractor verifies this via connect/session and scopes
            # the Authorization: OAuth header to API calls (never leaking it to CDN hosts).
            opts["username"] = "oauth"
            opts["password"] = self._auth_token
        if self.config.cookies_file:
            opts["cookiefile"] = self.config.cookies_file
        if self.config.cookies_from_browser:
            opts["cookiesfrombrowser"] = (self.config.cookies_from_browser,)
        rate = parse_rate_limit(self.config.rate_limit)
        if rate:
            opts["ratelimit"] = rate
        return opts

    def probe(self, url: str) -> dict[str, Any]:
        """Extract metadata rapidly using flat playlist resolution."""
        clean_url = normalize_url(url)
        logger = _QuietLogger()
        opts = self._base_ydl_opts(logger, for_url=clean_url)
        opts.update(
            {
                "extract_flat": "in_playlist",
                "skip_download": True,
                "ignoreerrors": True,
            }
        )
        with self._ydl_factory(opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
        if not info:
            msg = clean_error_message(logger.last_error or "Could not extract metadata for URL")
            raise RuntimeError(msg)
        return info

    def _build_targets(self, url: str, info: dict[str, Any]) -> tuple[str, list[TrackTarget], bool]:
        """Convert yt-dlp info dict into a list of TrackTarget objects."""
        is_playlist = info.get("_type") in ("playlist", "multi_video") or (
            isinstance(info.get("entries"), list)
        )
        if not is_playlist:
            title = info.get("title") or "track"
            uploader = info.get("uploader") or info.get("channel") or ""
            target = TrackTarget(
                task_id=str(info.get("id") or "single"),
                url=normalize_url(info.get("webpage_url") or url),
                title=title,
                uploader=uploader,
                entry_id=str(info.get("id")) if info.get("id") is not None else None,
                extractor=str(info.get("extractor_key") or info.get("extractor") or "soundcloud"),
                artwork_url=extract_artwork_url(info),
            )
            return target.display_title, [target], False

        playlist_title = info.get("title") or "Playlist"
        playlist_art = extract_artwork_url(info)
        raw_entries = [e for e in (info.get("entries") or []) if e]
        total = len(raw_entries)
        targets: list[TrackTarget] = []

        for idx, entry in enumerate(raw_entries, start=1):
            entry_url = entry.get("webpage_url") or entry.get("url") or ""
            if not entry_url:
                continue
            entry_url = normalize_url(entry_url)
            entry_id = str(entry.get("id")) if entry.get("id") is not None else None
            targets.append(
                TrackTarget(
                    task_id=f"{idx}-{entry_id or idx}",
                    url=entry_url,
                    title=entry.get("title") or f"Track {idx}",
                    uploader=entry.get("uploader") or entry.get("channel") or "",
                    playlist_index=idx,
                    playlist_title=playlist_title,
                    playlist_count=total,
                    entry_id=entry_id,
                    extractor=str(entry.get("ie_key") or entry.get("extractor_key") or info.get("extractor_key") or "soundcloud"),
                    artwork_url=extract_artwork_url(entry) or playlist_art,
                )
            )

        return playlist_title, targets, True

    def _target_output_dir(self, target: TrackTarget, is_playlist: bool) -> Path:
        override = getattr(self, "_playlist_folder_override", None)
        if is_playlist and override is not None:
            return override
        if is_playlist and self.config.playlist_subfolder and target.playlist_title:
            return self.output_dir / sanitize_filename(target.playlist_title, fallback="playlist")
        return self.output_dir

    def _build_outtmpl(self, target: TrackTarget, target_dir: Path, is_playlist: bool) -> str:
        if target.custom_stem:
            safe_stem = sanitize_filename(target.custom_stem, fallback="track").replace("%", "%%")
            if is_playlist and self.config.playlist_subfolder and target.playlist_index is not None:
                digits = max(2, len(str(target.playlist_count or 99)))
                return str(target_dir / f"{target.playlist_index:0{digits}d} - {safe_stem}.%(ext)s")
            return str(target_dir / f"{safe_stem}.%(ext)s")

        if not is_playlist and self.custom_stem:
            safe_stem = self.custom_stem.replace("%", "%%")
            return str(target_dir / f"{safe_stem}.%(ext)s")

        base_tmpl = self.config.filename_template or "%(uploader)s - %(title)s.%(ext)s"
        if is_playlist and self.config.playlist_subfolder and target.playlist_index is not None:
            digits = max(2, len(str(target.playlist_count or 99)))
            if "%(playlist_index" not in base_tmpl:
                return str(target_dir / f"{target.playlist_index:0{digits}d} - {base_tmpl}")
        return str(target_dir / base_tmpl)

    def _build_postprocessors(self, strategy: DownloadStrategy) -> list[dict[str, Any]]:
        pps: list[dict[str, Any]] = []
        if strategy.convert_format:
            pps.append(
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": strategy.convert_format,
                    "preferredquality": self.config.audio_quality or "0",
                    "nopostoverwrites": not self.config.overwrite,
                }
            )
        if strategy.embed_metadata:
            pps.append({"key": "FFmpegMetadata", "add_metadata": True})
        if strategy.embed_thumbnail:
            # Convert webp/unsupported artwork to JPG first so .m4a/.mp4 cover embedding succeeds.
            pps.append({"key": "FFmpegThumbnailsConvertor", "format": "jpg"})
            pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
        return pps

    def _download_single(
        self,
        target: TrackTarget,
        *,
        is_playlist: bool,
        is_recovery: bool = False,
    ) -> TrackResult:
        target_dir = self._target_output_dir(target, is_playlist)
        target_dir.mkdir(parents=True, exist_ok=True)
        title = target.display_title

        if self.display:
            self.display.register_task(target.task_id, title, is_recovery=is_recovery)

        # Fast path: archive hit
        if not self.config.overwrite and self.archive.contains(target.archive_key):
            if self.display:
                self.display.finish_task(target.task_id, "skipped", title=title, detail="archived")
            return TrackResult(target=target, status="skipped", error="in archive")

        # Fast path: exact custom output file already exists
        active_stem = target.custom_stem or (self.custom_stem if not is_playlist else None)
        if active_stem and self.config.skip_existing and not self.config.overwrite:
            expected_stem = sanitize_filename(active_stem, fallback="track")
            if target.custom_stem and is_playlist and self.config.playlist_subfolder and target.playlist_index is not None:
                digits = max(2, len(str(target.playlist_count or 99)))
                expected_stem = f"{target.playlist_index:0{digits}d} - {expected_stem}"
            expected_ext = self.config.audio_format if self.config.audio_format != "best" else None
            existing = _find_existing_file(target_dir, expected_stem, expected_ext=expected_ext)
            if existing is not None:
                if self.display:
                    self.display.finish_task(target.task_id, "skipped", title=title, detail="exists")
                return TrackResult(target=target, status="skipped", filepath=str(existing))

        if self.dry_run:
            if self.display:
                self.display.finish_task(target.task_id, "skipped", title=title, detail="dry-run")
            return TrackResult(target=target, status="skipped", error="dry-run")

        strategies = build_strategies(
            requested_format=self.config.audio_format,
            embed_metadata=self.config.embed_metadata,
            embed_thumbnail=self.config.embed_thumbnail,
            ffmpeg_available=self.ffmpeg_available,
            start_with_fallback=is_recovery,
        )

        max_retries = max(1, self.config.retries + (2 if is_recovery else 0))
        outtmpl = self._build_outtmpl(target, target_dir, is_playlist)

        strat_idx = 0
        retries_on_current = 0
        total_attempts = 0
        last_error = ""
        last_kind = "unknown"
        recorded_paths: list[str] = []
        started_at = time.monotonic()

        while strat_idx < len(strategies):
            if self._cancel.is_set():
                return TrackResult(
                    target=target,
                    status="failed",
                    error="cancelled",
                    error_kind="cancelled",
                    attempts=total_attempts,
                )

            self._wait_cooldown()
            strategy = strategies[strat_idx]
            total_attempts += 1
            logger = _QuietLogger()
            skipped_by_ytdlp = False
            attempt_paths: list[str] = []

            if self.display:
                self.display.update_task(
                    target.task_id,
                    title=title,
                    phase="recovering" if is_recovery else "extracting",
                    attempt=total_attempts,
                    strategy=strategy.name,
                    status_note="",
                )

            def _progress_hook(d: dict[str, Any]) -> None:
                status = d.get("status")
                filename = d.get("filename")
                if filename:
                    attempt_paths.append(filename)
                    recorded_paths.append(filename)

                if status == "downloading":
                    downloaded = int(d.get("downloaded_bytes") or 0)
                    total = d.get("total_bytes") or d.get("total_bytes_estimate")
                    if not total:
                        frag_idx = d.get("fragment_index")
                        frag_cnt = d.get("fragment_count")
                        if frag_idx and frag_cnt and frag_cnt > 0:
                            # Smooth HLS progress estimation when byte length is unknown
                            total = max(downloaded, int(downloaded * (frag_cnt / max(1, frag_idx))))
                    speed = d.get("speed")
                    eta = d.get("eta")
                    if self.display:
                        self.display.update_task(
                            target.task_id,
                            phase="recovering" if is_recovery else "downloading",
                            downloaded=downloaded,
                            total=int(total) if total else None,
                            speed=float(speed) if speed is not None else None,
                            eta=float(eta) if eta is not None else None,
                            strategy=strategy.name,
                        )
                elif status == "finished":
                    total = int(d.get("total_bytes") or d.get("downloaded_bytes") or 0)
                    if self.display:
                        self.display.update_task(
                            target.task_id,
                            phase="postprocessing" if (strategy.convert_format or strategy.embed_metadata or strategy.embed_thumbnail) else "downloading",
                            downloaded=total,
                            total=total or None,
                            status_note="saving" if not (strategy.convert_format or strategy.embed_metadata or strategy.embed_thumbnail) else "tagging",
                        )

            def _pp_hook(d: dict[str, Any]) -> None:
                pp_name = str(d.get("postprocessor") or "")
                info_dict = d.get("info_dict") or {}
                fp = info_dict.get("filepath") or info_dict.get("_filename")
                if fp:
                    attempt_paths.append(fp)
                    recorded_paths.append(fp)
                if d.get("status") in ("started", "processing") and self.display:
                    label = "converting" if "ExtractAudio" in pp_name else ("artwork" if "Thumbnail" in pp_name else "tagging")
                    self.display.update_task(
                        target.task_id,
                        phase="postprocessing",
                        status_note=label,
                    )

            opts = self._base_ydl_opts(logger, for_url=target.url)
            opts.update(
                {
                    "outtmpl": {"default": outtmpl},
                    "progress_hooks": [_progress_hook],
                    "postprocessor_hooks": [_pp_hook],
                    "nooverwrites": self.config.skip_existing and not self.config.overwrite,
                    "overwrites": self.config.overwrite,
                    "writethumbnail": strategy.embed_thumbnail,
                    "hls_prefer_native": strategy.hls_prefer_native,
                    "postprocessors": self._build_postprocessors(strategy),
                    "noplaylist": True,
                }
            )
            if strategy.fmt is not None:
                opts["format"] = strategy.fmt

            try:
                with self._ydl_factory(opts) as ydl:
                    info = ydl.extract_info(target.url, download=True)

                # Refresh title/archive key/artwork metadata if flat entry was minimal
                artwork_url: str | None = None
                duration: float | int | None = None
                if isinstance(info, dict):
                    real_title = info.get("title")
                    real_uploader = info.get("uploader") or info.get("channel") or target.uploader
                    if real_title and not target.custom_stem:
                        target.title = real_title
                        target.uploader = real_uploader
                        title = target.display_title
                    elif real_uploader and not target.uploader:
                        target.uploader = real_uploader
                    if info.get("id") and not target.entry_id:
                        target.entry_id = str(info["id"])
                    if info.get("extractor_key"):
                        target.extractor = str(info["extractor_key"])
                    artwork_url = extract_artwork_url(info)
                    if artwork_url:
                        target.artwork_url = artwork_url
                    duration = info.get("duration")

                    # Extract resolved filepath(s)
                    for req in info.get("requested_downloads") or []:
                        fp = req.get("filepath") or req.get("_filename")
                        if fp:
                            attempt_paths.append(fp)
                            recorded_paths.append(fp)
                    fp_top = info.get("filepath") or info.get("_filename")
                    if fp_top:
                        attempt_paths.append(fp_top)
                        recorded_paths.append(fp_top)
                    elif hasattr(ydl, "prepare_filename"):
                        try:
                            prepared = ydl.prepare_filename(info)
                            if prepared:
                                attempt_paths.append(prepared)
                                recorded_paths.append(prepared)
                        except Exception:
                            pass

                    # If no progress events fired and file already existed -> skipped
                    if not attempt_paths and self.config.skip_existing and not self.config.overwrite:
                        skipped_by_ytdlp = True

                # Verify final file actually exists and is non-empty
                final_path = next((p for p in reversed(attempt_paths) if _is_non_empty_file(p)), None)
                if final_path is None:
                    salvaged = _salvage_audio_file(target_dir, recorded_paths, started_at)
                    if salvaged is not None:
                        final_path = str(salvaged)

                if final_path is not None:
                    final_path = _clean_downloaded_filename(final_path, overwrite=self.config.overwrite)
                    self.archive.add(target.archive_key)
                    status = "skipped" if skipped_by_ytdlp else "done"
                    if self.display:
                        self.display.finish_task(
                            target.task_id,
                            status,
                            title=title,
                            detail=strategy.name if strategy.name != "primary" else "",
                            recovered=is_recovery and status == "done",
                        )
                    return TrackResult(
                        target=target,
                        status=status,
                        filepath=final_path,
                        strategy_used=strategy.name,
                        attempts=total_attempts,
                        recovered=is_recovery and status == "done",
                        artwork_url=artwork_url,
                        duration=duration,
                    )

                if skipped_by_ytdlp:
                    if self.display:
                        self.display.finish_task(target.task_id, "skipped", title=title, detail="exists")
                    return TrackResult(
                        target=target,
                        status="skipped",
                        attempts=total_attempts,
                        artwork_url=artwork_url,
                        duration=duration,
                    )

                # yt-dlp returned without raising, yet no non-empty file exists -> retry/fallback!
                raise RuntimeError("Download finished without producing a non-empty audio file")

            except Exception as exc:
                raw_msg = logger.last_error or str(exc)
                last_error = clean_error_message(raw_msg)
                last_kind = classify_error(raw_msg, has_cookies=self._has_cookies)

                # If postprocessing failed AFTER the audio file was already downloaded, salvage it immediately!
                if last_kind == "postprocess":
                    salvaged = _salvage_audio_file(target_dir, recorded_paths, started_at)
                    if salvaged is not None:
                        clean_salvaged = _clean_downloaded_filename(str(salvaged), overwrite=self.config.overwrite)
                        self.archive.add(target.archive_key)
                        if self.display:
                            self.display.finish_task(
                                target.task_id,
                                "done",
                                title=title,
                                detail="saved without extra tags",
                                recovered=is_recovery,
                            )
                        return TrackResult(
                            target=target,
                            status="done",
                            filepath=clean_salvaged,
                            strategy_used=f"{strategy.name}+salvaged",
                            attempts=total_attempts,
                            recovered=is_recovery,
                        )

                # Clean corrupt/empty partial files when indicated
                if any(tok in raw_msg.lower() for tok in _BAD_PART_TOKENS):
                    _cleanup_corrupt_partials(attempt_paths)

                # Decide whether to retry same strategy OR advance to next strategy
                if last_kind == "permanent":
                    # Still avoid looping forever; break immediately for definitely removed/private tracks.
                    break

                if last_kind in ("postprocess", "format"):
                    strat_idx += 1
                    retries_on_current = 0
                    if strat_idx < len(strategies) and self.display:
                        self.display.update_task(
                            target.task_id,
                            phase="retrying",
                            attempt=total_attempts + 1,
                            strategy=strategies[strat_idx].name,
                            status_note=f"fallback:{strategies[strat_idx].name}",
                        )
                    continue

                if last_kind == "rate_limit":
                    delay = min(self.max_backoff * 1.5, self.base_backoff * (2 ** min(retries_on_current + 1, 5)) + random.uniform(0.5, 2.0))
                    self._trigger_cooldown(delay)
                elif last_kind == "stale_url":
                    delay = min(self.max_backoff, self.base_backoff * (1.5 ** retries_on_current) + random.uniform(0.1, 0.6))
                else:
                    delay = min(self.max_backoff, self.base_backoff * (2 ** min(retries_on_current, 4)) + random.uniform(0.0, 0.5))

                retries_on_current += 1
                if retries_on_current >= max_retries:
                    strat_idx += 1
                    retries_on_current = 0
                    if strat_idx >= len(strategies):
                        break
                    continue

                if self.display:
                    self.display.update_task(
                        target.task_id,
                        phase="retrying",
                        attempt=total_attempts + 1,
                        strategy=strategy.name,
                        status_note=f"retry {retries_on_current}/{max_retries} ({math.ceil(delay)}s)",
                    )
                if self._sleep(delay):
                    break

        return TrackResult(
            target=target,
            status="failed",
            error=last_error or "download failed after all retries and fallbacks",
            error_kind=last_kind,
            attempts=total_attempts,
        )

    def apply_track_rename(
        self,
        res: TrackResult,
        *,
        new_title: str | None = None,
        new_artist: str | None = None,
        is_playlist: bool = False,
        update_tags: bool = True,
    ) -> TrackResult:
        """Apply edited ``title`` and/or ``artist`` to a downloaded ``TrackResult``.

        - Renames the audio file on disk atomically (preserving any playlist index
          prefix, stripping bracketed numeric IDs, and avoiding silent overwrites).
        - Updates ``res.target.title``, ``res.target.uploader``, ``res.target.custom_stem``,
          and ``res.filepath`` so previews, summaries, and ``.fscdl-playlist.json``
          manifests reflect the new values everywhere.
        - Losslessly updates embedded audio tags (``title`` / ``artist``) when
          ``ffmpeg`` is available. Never loses the audio file if tagging fails.
        """
        target = res.target
        orig_title = strip_bracketed_numbers(target.title or "").strip()
        orig_artist = (target.uploader or "").strip()

        final_title = orig_title
        if new_title is not None:
            raw_t = new_title.strip()
            dot = raw_t.rfind(".")
            if dot > 0 and raw_t[dot:].lower() in AUDIO_EXTENSIONS:
                raw_t = raw_t[:dot].strip()
            raw_t = strip_bracketed_numbers(raw_t).strip()
            if raw_t:
                final_title = raw_t

        final_artist = orig_artist if new_artist is None else new_artist.strip()

        title_changed = final_title != orig_title
        artist_changed = final_artist != orig_artist
        if not title_changed and not artist_changed:
            return res

        # Update target metadata immediately
        target.title = final_title
        target.uploader = final_artist

        tmpl = self.config.filename_template or "%(uploader)s - %(title)s.%(ext)s"
        tmpl_has_uploader = "%(uploader)s" in tmpl or "%(artist)s" in tmpl or "%(channel)s" in tmpl
        if tmpl_has_uploader and final_artist:
            if final_title.lower().startswith(f"{final_artist.lower()} - "):
                stem_no_prefix = final_title
            else:
                stem_no_prefix = f"{final_artist} - {final_title}"
        else:
            stem_no_prefix = final_title

        safe_stem = sanitize_filename(stem_no_prefix, fallback="track")
        target.custom_stem = safe_stem

        if not res.filepath:
            return res

        src = Path(res.filepath)
        if not src.exists() or not src.is_file():
            return res

        ext = src.suffix
        prefix = ""
        if is_playlist and self.config.playlist_subfolder:
            match = _INDEX_PREFIX_RE.match(src.stem)
            if match:
                prefix = match.group(1)
            elif target.playlist_index is not None:
                digits = max(2, len(str(target.playlist_count or 99)))
                prefix = f"{target.playlist_index:0{digits}d} - "

        desired_name = f"{prefix}{safe_stem}{ext}"
        with self._rename_lock:
            dst = src.with_name(desired_name)
            if dst != src:
                if dst.exists() and not self.config.overwrite:
                    counter = 2
                    while True:
                        candidate = src.with_name(f"{prefix}{safe_stem} ({counter}){ext}")
                        if not candidate.exists() or candidate == src:
                            dst = candidate
                            break
                        counter += 1
                try:
                    src.replace(dst)
                except OSError:
                    dst = src
            res.filepath = str(dst)

        if update_tags and self.ffmpeg_available:
            update_audio_metadata(
                dst,
                title=final_title,
                artist=final_artist,
                ffmpeg_available=self.ffmpeg_available,
            )

        return res

    def download_url(self, url: str) -> RunSummary:
        """Download a single track, playlist, artist, likes, or any yt-dlp URL."""
        started_at = time.monotonic()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        summary = RunSummary(output_dir=self.output_dir)

        if not self.ffmpeg_available and not self._warned_no_ffmpeg:
            needs_ffmpeg = (
                self.config.audio_format != "best"
                or self.config.embed_metadata
                or self.config.embed_thumbnail
            )
            if needs_ffmpeg and self.display:
                self._warned_no_ffmpeg = True
                self.display.warn(
                    "ffmpeg not found — saving native audio without conversion/embedding (install ffmpeg to enable)."
                )

        # Probe URL rapidly (single track or flat playlist listing)
        if self.display:
            self.display.register_task("probe", normalize_url(url))
        try:
            info = self.probe(url)
        except Exception as exc:
            if self.display:
                self.display.clear_task("probe")
            # If flat probe fails unexpectedly, still attempt a direct single-track download
            # with the full retry/fallback cascade rather than giving up!
            fallback_target = TrackTarget(
                task_id="direct",
                url=normalize_url(url),
                title=normalize_url(url),
            )
            if self.display:
                self.display.set_total(1, fallback_target.display_title)
            res = self._download_single(fallback_target, is_playlist=False, is_recovery=False)
            summary.results.append(res)
            if res.status == "done":
                summary.succeeded = 1
            elif res.status == "skipped":
                summary.skipped = 1
            else:
                summary.failed = 1
                msg = res.error or clean_error_message(str(exc))
                summary.failed_items.append((fallback_target.display_title, msg))
            summary.elapsed = time.monotonic() - started_at
            return summary

        if self.display:
            self.display.clear_task("probe")
        collection_title, targets, is_playlist = self._build_targets(url, info)
        pl_id = str(info["id"]) if is_playlist and info.get("id") is not None else None
        pl_url = normalize_url(info.get("webpage_url") or url) if is_playlist else None
        return self.download_targets(
            collection_title,
            targets,
            is_playlist=is_playlist,
            collection_artwork_url=extract_artwork_url(info),
            playlist_url=pl_url,
            playlist_id=pl_id,
            started_at=started_at,
        )

    def download_targets(
        self,
        collection_title: str,
        targets: list[TrackTarget],
        *,
        is_playlist: bool,
        collection_artwork_url: str | None = None,
        playlist_url: str | None = None,
        playlist_id: str | None = None,
        target_folder_override: Path | None = None,
        started_at: float | None = None,
    ) -> RunSummary:
        """Download already-probed TrackTarget entries (used by download_url, --rename, and diff)."""
        if started_at is None:
            started_at = time.monotonic()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        summary = RunSummary(
            output_dir=target_folder_override or self.output_dir,
            is_playlist=is_playlist,
            collection_title=collection_title,
            collection_artwork_url=collection_artwork_url,
        )
        if not targets:
            summary.elapsed = time.monotonic() - started_at
            return summary

        if self.display:
            if is_playlist and not self.dry_run and hasattr(self.display, "start_playlist_view"):
                pl_art = collection_artwork_url or next((t.artwork_url for t in targets if t.artwork_url), None)
                self.display.start_playlist_view(
                    collection_title,
                    len(targets),
                    artwork_url=pl_art,
                    kitty_artwork=self.config.kitty_artwork,
                )
            else:
                self.display.set_total(len(targets), collection_title)

        if is_playlist and self.custom_stem and self.display:
            self.display.warn(
                f"URL is a playlist ({len(targets)} tracks) — saving into folder '{self.output_dir}'."
            )

        self._playlist_folder_override = target_folder_override
        manifest: PlaylistManifest | None = None
        if is_playlist and not self.dry_run:
            pl_folder = self._target_output_dir(targets[0], is_playlist=True)
            manifest = open_or_create_manifest(
                pl_folder,
                playlist_url=playlist_url or "",
                playlist_title=collection_title,
                playlist_id=playlist_id,
            )

        def _record_result(res: TrackResult) -> None:
            if manifest is not None and res.status in ("done", "skipped") and res.filepath:
                key = res.target.archive_key or res.target.url
                manifest.record_track(
                    key=key,
                    entry_id=res.target.entry_id,
                    url=res.target.url,
                    title=res.target.title,
                    uploader=res.target.uploader,
                    filepath=res.filepath,
                )

        def _flush_manifest() -> None:
            if manifest is not None and manifest.tracks:
                try:
                    manifest.save()
                except OSError:
                    pass

        try:
            # Fast path: single track (or 1 missing track in a diff!)
            if not is_playlist or len(targets) == 1:
                res = self._download_single(targets[0], is_playlist=is_playlist, is_recovery=False)
                summary.results.append(res)
                if res.status == "done":
                    summary.succeeded = 1
                    _record_result(res)
                elif res.status == "skipped":
                    summary.skipped = 1
                    _record_result(res)
                else:
                    summary.failed = 1
                    summary.failed_items.append((targets[0].display_title, res.error))
                    if self.display:
                        self.display.finish_task(targets[0].task_id, "failed", title=targets[0].display_title, detail=res.error)
                summary.elapsed = time.monotonic() - started_at
                return summary

            # Parallel pass for playlists / collections
            deferred_for_recovery: list[TrackResult] = []
            workers = self._effective_workers(len(targets))

            # When launching many tracks simultaneously, keep per-track fragment threads lean
            # so total open sockets stay fast instead of thrashing SoundCloud CDN.
            prev_frag_conc = self.config.fragment_concurrency
            if workers > 12 and prev_frag_conc > 4:
                self.config.fragment_concurrency = 4

            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    future_map = {
                        pool.submit(self._download_single, t, is_playlist=True, is_recovery=False): t
                        for t in targets
                    }
                    for fut in as_completed(future_map):
                        target = future_map[fut]
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = TrackResult(
                                target=target,
                                status="failed",
                                error=clean_error_message(str(exc)),
                                error_kind="unknown",
                            )

                        if res.status == "done":
                            summary.succeeded += 1
                            summary.results.append(res)
                            _record_result(res)
                        elif res.status == "skipped":
                            summary.skipped += 1
                            summary.results.append(res)
                            _record_result(res)
                        elif (
                            self.config.recovery_pass
                            and res.error_kind not in ("permanent", "cancelled")
                            and not self._cancel.is_set()
                        ):
                            deferred_for_recovery.append(res)
                            if self.display:
                                self.display.finish_task(target.task_id, "deferred", title=target.display_title, detail=res.error)
                        else:
                            summary.failed += 1
                            summary.results.append(res)
                            summary.failed_items.append((target.display_title, res.error))
                            if self.display:
                                self.display.finish_task(target.task_id, "failed", title=target.display_title, detail=res.error)
            finally:
                self.config.fragment_concurrency = prev_frag_conc

            # Gentle sequential Recovery Pass for stubborn tracks that failed during parallel pass
            if deferred_for_recovery and not self._cancel.is_set():
                if self.display:
                    self.display.set_recovery_pass(True)
                for prev_res in deferred_for_recovery:
                    if self._cancel.is_set():
                        summary.failed += 1
                        summary.results.append(prev_res)
                        summary.failed_items.append((prev_res.target.display_title, "cancelled"))
                        continue
                    rec_res = self._download_single(prev_res.target, is_playlist=True, is_recovery=True)
                    summary.results.append(rec_res)
                    if rec_res.status == "done":
                        summary.succeeded += 1
                        summary.recovered += 1
                        _record_result(rec_res)
                    elif rec_res.status == "skipped":
                        summary.skipped += 1
                        _record_result(rec_res)
                    else:
                        summary.failed += 1
                        summary.failed_items.append((rec_res.target.display_title, rec_res.error))
                        if self.display:
                            self.display.finish_task(prev_res.target.task_id, "failed", title=prev_res.target.display_title, detail=rec_res.error)
                if self.display:
                    self.display.set_recovery_pass(False)

            summary.elapsed = time.monotonic() - started_at
            return summary
        finally:
            self._playlist_folder_override = None
            _flush_manifest()
