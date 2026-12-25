"""Fast sidecar manifest (.fscdl-playlist.json) for instant O(1) playlist diff/sync."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fscdl.utils import AUDIO_EXTENSIONS, normalize_url, sanitize_filename, strip_bracketed_numbers

MANIFEST_FILENAME = ".fscdl-playlist.json"
MANIFEST_VERSION = 1
_INDEX_PREFIX_RE = re.compile(r"^\d{1,5}\s*-\s*")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_stem_for_match(name: str) -> str:
    """Normalize a filename stem for fallback matching on legacy folders without a manifest."""
    cleaned = strip_bracketed_numbers(name)
    cleaned = _INDEX_PREFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


@dataclass
class ManifestEntry:
    """Single downloaded track recorded in a playlist manifest."""

    id: str | None
    url: str
    title: str
    uploader: str
    filename: str


@dataclass
class PlaylistManifest:
    """Persistent per-playlist manifest stored at ``<playlist_dir>/.fscdl-playlist.json``."""

    path: Path
    playlist_url: str
    playlist_title: str
    playlist_id: str | None = None
    updated_at: str = field(default_factory=_now_iso)
    tracks: dict[str, ManifestEntry] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": MANIFEST_VERSION,
                "playlist_url": self.playlist_url,
                "playlist_id": self.playlist_id,
                "playlist_title": self.playlist_title,
                "updated_at": self.updated_at,
                "tracks": {
                    key: {
                        "id": entry.id,
                        "url": entry.url,
                        "title": entry.title,
                        "uploader": entry.uploader,
                        "filename": entry.filename,
                    }
                    for key, entry in self.tracks.items()
                },
            }

    def record_track(
        self,
        *,
        key: str,
        entry_id: str | None,
        url: str,
        title: str,
        uploader: str,
        filepath: str | Path,
    ) -> None:
        """Record a completed track in memory (thread-safe)."""
        filename = Path(filepath).name
        entry = ManifestEntry(
            id=entry_id,
            url=normalize_url(url),
            title=title,
            uploader=uploader,
            filename=filename,
        )
        with self._lock:
            self.tracks[key] = entry
            self.updated_at = _now_iso()

    def save(self) -> Path:
        """Atomically persist the manifest JSON to disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".fscdl-manifest-",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return self.path


def load_manifest(path: Path) -> PlaylistManifest | None:
    """Load a ``.fscdl-playlist.json`` manifest safely, returning ``None`` on failure."""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    playlist_url = normalize_url(str(raw.get("playlist_url") or ""))
    playlist_title = str(raw.get("playlist_title") or path.parent.name)
    playlist_id = str(raw["playlist_id"]) if raw.get("playlist_id") is not None else None
    updated_at = str(raw.get("updated_at") or _now_iso())

    tracks: dict[str, ManifestEntry] = {}
    raw_tracks = raw.get("tracks")
    if isinstance(raw_tracks, dict):
        for key, item in raw_tracks.items():
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or "").strip()
            if not fname:
                continue
            tracks[str(key)] = ManifestEntry(
                id=str(item["id"]) if item.get("id") is not None else None,
                url=normalize_url(str(item.get("url") or "")),
                title=str(item.get("title") or ""),
                uploader=str(item.get("uploader") or ""),
                filename=fname,
            )

    return PlaylistManifest(
        path=path,
        playlist_url=playlist_url,
        playlist_title=playlist_title,
        playlist_id=playlist_id,
        updated_at=updated_at,
        tracks=tracks,
    )


def open_or_create_manifest(
    folder: Path,
    *,
    playlist_url: str,
    playlist_title: str,
    playlist_id: str | None = None,
) -> PlaylistManifest:
    """Load an existing manifest in ``folder`` or return a fresh one."""
    manifest_path = folder / MANIFEST_FILENAME
    existing = load_manifest(manifest_path)
    if existing is not None:
        if playlist_url:
            existing.playlist_url = normalize_url(playlist_url)
        if playlist_title:
            existing.playlist_title = playlist_title
        if playlist_id:
            existing.playlist_id = playlist_id
        return existing
    return PlaylistManifest(
        path=manifest_path,
        playlist_url=normalize_url(playlist_url),
        playlist_title=playlist_title,
        playlist_id=playlist_id,
    )


def _scan_dir_manifest(directory: Path) -> PlaylistManifest | None:
    manifest_file = directory / MANIFEST_FILENAME
    if manifest_file.is_file():
        return load_manifest(manifest_file)
    return None


def find_existing_playlist_folder(
    base_dir: Path,
    *,
    playlist_url: str,
    playlist_id: str | None = None,
    playlist_title: str | None = None,
) -> tuple[Path | None, PlaylistManifest | None]:
    """Find an existing playlist directory inside ``base_dir`` as fast as possible.

    Matches manifests by:
    1. Exact normalized ``playlist_url`` (survives playlist renames!)
    2. Exact ``playlist_id`` (survives slug/URL changes!)
    3. Fallback: sanitized ``playlist_title`` subfolder (handles legacy folders
       downloaded before manifests existed).
    """
    if not base_dir.exists() or not base_dir.is_dir():
        return None, None

    norm_url = normalize_url(playlist_url).lower() if playlist_url else ""
    candidate_dirs: list[Path] = [base_dir]
    try:
        with os.scandir(base_dir) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        candidate_dirs.append(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        return None, None

    # Read manifests in parallel when a library has many playlist folders.
    manifests: list[PlaylistManifest] = []
    if len(candidate_dirs) > 8:
        with ThreadPoolExecutor(max_workers=min(16, len(candidate_dirs))) as pool:
            for result in pool.map(_scan_dir_manifest, candidate_dirs):
                if result is not None:
                    manifests.append(result)
    else:
        for d in candidate_dirs:
            m = _scan_dir_manifest(d)
            if m is not None:
                manifests.append(m)

    # 1) Exact normalized URL match
    if norm_url:
        for m in manifests:
            if m.playlist_url and m.playlist_url.lower() == norm_url:
                return m.path.parent, m

    # 2) Exact playlist ID match
    if playlist_id:
        pid = str(playlist_id)
        for m in manifests:
            if m.playlist_id and str(m.playlist_id) == pid:
                return m.path.parent, m

    # 3) Fallback: folder matching sanitized playlist title
    if playlist_title:
        expected = base_dir / sanitize_filename(playlist_title, fallback="playlist")
        if expected.exists() and expected.is_dir():
            return expected, _scan_dir_manifest(expected)

    return None, None


def _snapshot_audio_files(folder: Path) -> tuple[dict[str, int], set[str]]:
    """Capture ``(filename -> size, normalized_stems)`` in a single ``os.scandir`` pass."""
    files_by_name: dict[str, int] = {}
    norm_stems: set[str] = set()
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    name = entry.name
                    dot = name.rfind(".")
                    if dot <= 0 or name[dot:].lower() not in AUDIO_EXTENSIONS:
                        continue
                    size = entry.stat(follow_symlinks=False).st_size
                    if size <= 1024:
                        continue
                    key_name = name.lower() if os.name == "nt" else name
                    files_by_name[key_name] = size
                    norm_stems.add(_normalize_stem_for_match(name[:dot]))
                except OSError:
                    continue
    except OSError:
        return {}, set()
    return files_by_name, norm_stems


def diff_playlist_targets(
    targets: list[Any],
    folder: Path | None,
    manifest: PlaylistManifest | None,
) -> tuple[list[Any], list[Any]]:
    """Split ``targets`` into ``(missing_targets, present_targets)`` in O(N) time.

    - Checks manifest entries by archive key, normalized URL, or entry ID AND
      verifies the recorded file still exists (non-empty) on disk.
    - Falls back to normalized stem matching for legacy folders without a manifest.
    """
    if folder is None or not folder.exists() or not folder.is_dir():
        return list(targets), []

    disk_files, disk_stems = _snapshot_audio_files(folder)
    if not disk_files:
        return list(targets), []

    # Build O(1) lookup tables from manifest entries whose files are verified on disk.
    present_keys: set[str] = set()
    present_urls: set[str] = set()
    present_ids: set[str] = set()
    if manifest is not None:
        for key, entry in manifest.tracks.items():
            lookup_name = entry.filename.lower() if os.name == "nt" else entry.filename
            if lookup_name in disk_files:
                present_keys.add(key)
                if entry.url:
                    present_urls.add(entry.url.lower())
                if entry.id:
                    present_ids.add(str(entry.id))

    missing: list[Any] = []
    present: list[Any] = []

    for target in targets:
        arch_key = getattr(target, "archive_key", None)
        norm_url = normalize_url(getattr(target, "url", "")).lower()
        entry_id = str(target.entry_id) if getattr(target, "entry_id", None) is not None else None

        found = False
        if arch_key and arch_key in present_keys:
            found = True
        elif norm_url and norm_url in present_urls:
            found = True
        elif entry_id and entry_id in present_ids:
            found = True
        elif disk_stems:
            # Legacy fallback: match by sanitized display title / bare title on disk.
            candidates = (
                getattr(target, "display_title", ""),
                getattr(target, "title", ""),
                getattr(target, "custom_stem", "") or "",
            )
            for cand in candidates:
                if not cand:
                    continue
                sanitized = sanitize_filename(cand, fallback="")
                if sanitized and _normalize_stem_for_match(sanitized) in disk_stems:
                    found = True
                    break

        if found:
            present.append(target)
        else:
            missing.append(target)

    return missing, present
