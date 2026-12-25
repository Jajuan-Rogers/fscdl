"""Tests for fscdl.manifest and end-to-end `fscdl diff` playlist syncing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fscdl.cli import main
from fscdl.config import Config
from fscdl.engine import DownloadEngine, TrackTarget
from fscdl.manifest import (
    MANIFEST_FILENAME,
    diff_playlist_targets,
    find_existing_playlist_folder,
    load_manifest,
    open_or_create_manifest,
)


def _touch_audio(path: Path, size: int = 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"a" * size)
    return path


def test_find_existing_playlist_folder_matches_url_id_and_legacy_title(tmp_path: Path) -> None:
    # Create 12 decoy folders to exercise parallel manifest scanning (> 8 dirs).
    for i in range(12):
        d = tmp_path / f"Decoy {i}"
        m = open_or_create_manifest(
            d,
            playlist_url=f"https://soundcloud.com/u/sets/decoy-{i}",
            playlist_title=f"Decoy {i}",
            playlist_id=str(1000 + i),
        )
        m.save()

    # Renamed playlist folder — still matches by normalized URL and by playlist_id!
    old_dir = tmp_path / "Old Folder Name"
    pl_m = open_or_create_manifest(
        old_dir,
        playlist_url="https://soundcloud.com/artist/sets/late-night",
        playlist_title="Old Folder Name",
        playlist_id="77777",
    )
    pl_m.save()

    found_url, loaded_url = find_existing_playlist_folder(
        tmp_path,
        playlist_url="http://m.soundcloud.com/artist/sets/late-night/?si=tracking",
        playlist_id="99999",
        playlist_title="Completely Renamed Playlist",
    )
    assert found_url == old_dir
    assert loaded_url is not None
    assert loaded_url.playlist_id == "77777"

    found_id, _ = find_existing_playlist_folder(
        tmp_path,
        playlist_url="https://soundcloud.com/artist/sets/new-slug",
        playlist_id="77777",
        playlist_title="New Slug",
    )
    assert found_id == old_dir

    # Legacy folder without a manifest — falls back to sanitized title match.
    legacy = tmp_path / "Legacy Vibes"
    legacy.mkdir()
    found_legacy, loaded_legacy = find_existing_playlist_folder(
        tmp_path,
        playlist_url="https://soundcloud.com/x/sets/legacy",
        playlist_id="55555",
        playlist_title="Legacy Vibes",
    )
    assert found_legacy == legacy
    assert loaded_legacy is None


def test_diff_playlist_targets_handles_rename_reorder_delete_and_legacy(tmp_path: Path) -> None:
    folder = tmp_path / "My Set"
    manifest = open_or_create_manifest(
        folder,
        playlist_url="https://soundcloud.com/dj/sets/my-set",
        playlist_title="My Set",
        playlist_id="42",
    )
    # Track 1 exists under a custom renamed filename
    f1 = _touch_audio(folder / "01 - My Custom Name.m4a")
    manifest.record_track(
        key="soundcloud 1",
        entry_id="1",
        url="https://soundcloud.com/a/one",
        title="One",
        uploader="A",
        filepath=f1,
    )
    # Track 2 recorded in manifest, but deleted from disk -> must show up as missing!
    manifest.record_track(
        key="soundcloud 2",
        entry_id="2",
        url="https://soundcloud.com/a/two",
        title="Two",
        uploader="A",
        filepath=folder / "02 - A - Two.m4a",
    )
    manifest.save()

    # Track 3 exists on disk as legacy file (with numeric ID and index prefix) without manifest entry
    _touch_audio(folder / "09 - B - Three [1234567].mp3")

    targets = [
        TrackTarget(task_id="1", url="https://soundcloud.com/a/one", title="One", uploader="A", entry_id="1", playlist_index=2),
        TrackTarget(task_id="2", url="https://soundcloud.com/a/two", title="Two", uploader="A", entry_id="2", playlist_index=1),
        TrackTarget(task_id="3", url="https://soundcloud.com/b/three", title="Three", uploader="B", entry_id="3", playlist_index=3),
        TrackTarget(task_id="4", url="https://soundcloud.com/c/four", title="Four", uploader="C", entry_id="4", playlist_index=4),
    ]

    missing, present = diff_playlist_targets(targets, folder, load_manifest(folder / MANIFEST_FILENAME))
    assert [t.entry_id for t in present] == ["1", "3"]
    assert [t.entry_id for t in missing] == ["2", "4"]


def test_engine_writes_manifest_and_cli_diff_downloads_only_new_tracks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from fscdl import cli

    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    out_dir = tmp_path / "Music"
    out_dir.mkdir()

    # Initial playlist download (2 tracks) writes .fscdl-playlist.json automatically.
    initial_tracks = [
        {"id": "101", "title": "Alpha", "uploader": "DJ", "url": "https://soundcloud.com/dj/alpha"},
        {"id": "102", "title": "Beta", "uploader": "DJ", "url": "https://soundcloud.com/dj/beta"},
    ]

    class _FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def extract_info(self, url: str, download: bool = False):
            if not download:
                return {
                    "_type": "playlist",
                    "id": "9001",
                    "title": "Synth Set",
                    "webpage_url": "https://soundcloud.com/dj/sets/synth-set",
                    "entries": current_entries,
                }
            downloaded_urls.append(url)
            slug = url.rsplit("/", 1)[-1]
            dest = out_dir / "Synth Set" / f"{slug}.m4a"
            _touch_audio(dest)
            return {"id": slug, "title": slug.title(), "uploader": "DJ", "filepath": str(dest)}

    downloaded_urls: list[str] = []
    current_entries = list(initial_tracks)

    monkeypatch.setattr("fscdl.engine._default_ydl_factory", lambda o: _FakeYDL(o))
    monkeypatch.setattr("fscdl.engine.is_ffmpeg_available", lambda: False)

    assert main(["get", "https://soundcloud.com/dj/sets/synth-set", "-o", str(out_dir)]) == 0
    assert len(downloaded_urls) == 2

    manifest_path = out_dir / "Synth Set" / MANIFEST_FILENAME
    assert manifest_path.exists()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["playlist_url"] == "https://soundcloud.com/dj/sets/synth-set"
    assert data["playlist_id"] == "9001"
    assert len(data["tracks"]) == 2

    # Diff when nothing changed -> up to date, zero downloads!
    downloaded_urls.clear()
    capsys.readouterr()
    assert main(["diff", "https://soundcloud.com/dj/sets/synth-set", "-o", str(out_dir)]) == 0
    assert downloaded_urls == []
    assert "up to date" in capsys.readouterr().out.lower()

    # Add a 3rd track to the playlist -> diff --dry-run reports only Gamma, downloads nothing!
    current_entries.append(
        {"id": "103", "title": "Gamma", "uploader": "DJ", "url": "https://soundcloud.com/dj/gamma"}
    )
    capsys.readouterr()
    assert main(["diff", "https://soundcloud.com/dj/sets/synth-set", "-o", str(out_dir), "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "Gamma" in dry_out
    assert downloaded_urls == []

    # Now run real diff -> downloads ONLY Gamma and updates manifest to 3 tracks!
    assert main(["diff", "https://soundcloud.com/dj/sets/synth-set", "-o", str(out_dir)]) == 0
    assert downloaded_urls == ["https://soundcloud.com/dj/gamma"]
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(updated["tracks"]) == 3
