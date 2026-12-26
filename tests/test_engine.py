"""Tests for fscdl.engine resilience, retries, fallbacks, salvaging, and recovery pass."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fscdl.config import Config
from fscdl.engine import DownloadEngine, build_strategies


class _FakeYDL:
    """Configurable fake yt-dlp instance for deterministic resilience testing."""

    def __init__(self, opts: dict[str, Any], handler: Callable[[dict[str, Any], str, bool], dict[str, Any] | None]) -> None:
        self.opts = opts
        self._handler = handler

    def __enter__(self) -> _FakeYDL:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def extract_info(self, url: str, download: bool = False) -> dict[str, Any] | None:
        return self._handler(self.opts, url, download)

    def prepare_filename(self, info: dict[str, Any]) -> str:
        return info.get("_filename", "")


def test_build_strategies_deduplicates_without_ffmpeg() -> None:
    strats = build_strategies(
        requested_format="mp3",
        embed_metadata=True,
        embed_thumbnail=True,
        ffmpeg_available=False,
    )
    assert all(not s.embed_metadata and not s.embed_thumbnail and s.convert_format is None for s in strats)
    names = [s.name for s in strats]
    assert "primary" in names
    assert "progressive_mp3" in names
    assert "any_format" in names


def test_retries_transient_error_then_succeeds(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    out_file = tmp_path / "Artist - Track.m4a"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {"id": "1", "title": "Track", "uploader": "Artist", "webpage_url": url}
        calls.append(opts)
        if len(calls) < 3:
            raise RuntimeError("HTTP Error 503: Service Unavailable")
        out_file.write_bytes(b"audio" * 500)
        return {"id": "1", "title": "Track", "uploader": "Artist", "filepath": str(out_file)}

    cfg = Config(retries=4, embed_metadata=True, embed_thumbnail=True)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=True,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/artist/track")
    assert summary.succeeded == 1
    assert summary.failed == 0
    assert len(calls) == 3
    assert out_file.exists()


def test_thumbnail_failure_falls_back_to_no_thumb(tmp_path: Path) -> None:
    seen_thumb_flags: list[bool] = []
    out_file = tmp_path / "Artist - Track.mp3"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {"id": "2", "title": "Track", "uploader": "Artist", "webpage_url": url}
        seen_thumb_flags.append(bool(opts.get("writethumbnail")))
        if opts.get("writethumbnail"):
            raise RuntimeError("ERROR: EmbedThumbnail failed: artwork 404")
        out_file.write_bytes(b"mp3" * 500)
        return {"id": "2", "title": "Track", "uploader": "Artist", "filepath": str(out_file)}

    cfg = Config(audio_format="mp3", embed_metadata=True, embed_thumbnail=True, retries=3)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=True,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/artist/track")
    assert summary.succeeded == 1
    assert seen_thumb_flags == [True, False]


def test_postprocess_failure_salvages_already_downloaded_audio(tmp_path: Path) -> None:
    out_file = tmp_path / "Artist - Salvaged.m4a"
    attempts = 0

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        nonlocal attempts
        if not download:
            return {"id": "3", "title": "Salvaged", "uploader": "Artist", "webpage_url": url}
        attempts += 1
        out_file.write_bytes(b"m4a" * 800)
        # Notify progress hook before ffmpeg throws
        for hook in opts.get("progress_hooks", []):
            hook({"status": "finished", "filename": str(out_file), "total_bytes": out_file.stat().st_size})
        raise RuntimeError("Postprocessing: ffmpeg metadata write failed")

    cfg = Config(retries=3, embed_metadata=True, embed_thumbnail=True)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=True,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/artist/salvaged")
    assert summary.succeeded == 1
    assert attempts == 1  # salvaged immediately without re-downloading!
    assert summary.results[0].strategy_used.endswith("+salvaged")


def test_format_unavailable_falls_back_to_progressive_mp3(tmp_path: Path) -> None:
    seen_formats: list[str | None] = []
    out_file = tmp_path / "Artist - Fallback.mp3"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {"id": "4", "title": "Fallback", "uploader": "Artist", "webpage_url": url}
        fmt = opts.get("format")
        seen_formats.append(fmt)
        if fmt and "http_mp3_128" not in fmt:
            raise RuntimeError("ERROR: Requested format is not available")
        out_file.write_bytes(b"mp3" * 500)
        return {"id": "4", "title": "Fallback", "uploader": "Artist", "filepath": str(out_file)}

    cfg = Config(audio_format="best", embed_metadata=False, embed_thumbnail=False, retries=2)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/artist/fallback")
    assert summary.succeeded == 1
    assert any(f and "http_mp3_128" in f for f in seen_formats)


def test_playlist_recovery_pass_rescues_stubborn_track(tmp_path: Path) -> None:
    attempts_by_url: dict[str, int] = {}

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {
                "_type": "playlist",
                "title": "My Set",
                "entries": [
                    {"id": "10", "title": "Good Track", "uploader": "A", "url": "https://soundcloud.com/a/good"},
                    {"id": "11", "title": "Flaky Track", "uploader": "B", "url": "https://soundcloud.com/b/flaky"},
                ],
            }
        count = attempts_by_url.get(url, 0) + 1
        attempts_by_url[url] = count
        if "flaky" in url and opts.get("hls_prefer_native", True):
            # Only succeeds when fallback strategy toggles hls_prefer_native=False or retry count allows recovery
            raise RuntimeError("HTTP Error 502: Bad Gateway")
        target_file = tmp_path / "My Set" / f"{url.rsplit('/', 1)[-1]}.mp3"
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(b"ok" * 600)
        return {"id": "x", "title": "ok", "filepath": str(target_file)}

    cfg = Config(concurrency=2, retries=1, recovery_pass=True)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/a/sets/my-set")
    assert summary.succeeded == 2
    assert summary.failed == 0


def test_archive_skips_previously_downloaded_track(tmp_path: Path) -> None:
    archive_file = tmp_path / "archive.txt"
    archive_file.write_text("soundcloud 99\n", encoding="utf-8")
    download_called = False

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        nonlocal download_called
        if not download:
            return {"id": "99", "title": "Cached", "uploader": "Artist", "extractor_key": "Soundcloud"}
        download_called = True
        raise AssertionError("Should have skipped via archive!")

    cfg = Config(use_archive=True, archive_file=str(archive_file))
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
    )
    summary = engine.download_url("https://soundcloud.com/artist/cached")
    assert summary.skipped == 1
    assert not download_called


def test_direct_download_fallback_when_probe_fails(tmp_path: Path) -> None:
    out_file = tmp_path / "direct.mp3"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            raise RuntimeError("Transient probe failure")
        out_file.write_bytes(b"ok" * 600)
        return {"id": "77", "title": "Direct", "uploader": "Artist", "filepath": str(out_file)}

    cfg = Config(retries=2)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
        base_backoff=0.0,
        max_backoff=0.0,
    )
    summary = engine.download_url("https://soundcloud.com/artist/direct")
    assert summary.succeeded == 1
    assert summary.failed == 0


def test_m4a_strategy_prefers_aac_and_converts_thumbnail_to_jpg(tmp_path: Path) -> None:
    strats = build_strategies(
        requested_format="m4a",
        embed_metadata=True,
        embed_thumbnail=True,
        ffmpeg_available=True,
    )
    names = [s.name for s in strats]
    assert "hls_aac" in names
    assert names.index("hls_aac") < names.index("progressive_mp3")
    assert strats[0].fmt is not None
    assert "ext=m4a" in strats[0].fmt
    assert "acodec^=mp4a" in strats[0].fmt
    assert strats[0].convert_format == "m4a"

    seen_pps: list[list[dict[str, Any]]] = []
    out_file = tmp_path / "song.m4a"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {"id": "88", "title": "M4A Track", "uploader": "Artist", "webpage_url": url}
        seen_pps.append(list(opts.get("postprocessors", [])))
        out_file.write_bytes(b"m4a" * 600)
        return {"id": "88", "title": "M4A Track", "uploader": "Artist", "filepath": str(out_file)}

    cfg = Config(audio_format="m4a", embed_metadata=True, embed_thumbnail=True)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        custom_stem="song",
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=True,
    )
    summary = engine.download_url("https://soundcloud.com/artist/m4a-track")
    assert summary.succeeded == 1
    pp_keys = [p["key"] for p in seen_pps[0]]
    assert pp_keys == [
        "FFmpegExtractAudio",
        "FFmpegMetadata",
        "FFmpegThumbnailsConvertor",
        "EmbedThumbnail",
    ]
    assert seen_pps[0][0]["preferredcodec"] == "m4a"
    assert seen_pps[0][2]["format"] == "jpg"


def test_m4a_custom_output_does_not_skip_when_only_mp3_exists(tmp_path: Path) -> None:
    (tmp_path / "song.mp3").write_bytes(b"mp3" * 600)
    out_m4a = tmp_path / "song.m4a"
    downloaded = False

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        nonlocal downloaded
        if not download:
            return {"id": "89", "title": "Song", "uploader": "Artist", "webpage_url": url}
        downloaded = True
        out_m4a.write_bytes(b"m4a" * 600)
        return {"id": "89", "title": "Song", "uploader": "Artist", "filepath": str(out_m4a)}

    cfg = Config(audio_format="m4a", skip_existing=True, overwrite=False)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        custom_stem="song",
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=True,
    )
    summary = engine.download_url("https://soundcloud.com/artist/song")
    assert downloaded is True
    assert summary.succeeded == 1
    assert out_m4a.exists()

    # Second run now sees song.m4a and skips instantly.
    downloaded = False
    summary2 = engine.download_url("https://soundcloud.com/artist/song")
    assert downloaded is False
    assert summary2.skipped == 1


def test_downloaded_filename_strips_bracketed_id_and_captures_artwork(tmp_path: Path) -> None:
    dirty_file = tmp_path / "Artist - Night Drive [1849203847].m4a"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {
                "id": "1849203847",
                "title": "Night Drive [1849203847]",
                "uploader": "Artist",
                "webpage_url": url,
                "thumbnail": "https://i1.sndcdn.com/artworks-abc-t500x500.jpg",
            }
        dirty_file.write_bytes(b"m4a" * 600)
        return {
            "id": "1849203847",
            "title": "Night Drive [1849203847]",
            "uploader": "Artist",
            "filepath": str(dirty_file),
            "duration": 215,
            "thumbnail": "https://i1.sndcdn.com/artworks-abc-t500x500.jpg",
        }

    cfg = Config(audio_format="m4a", embed_metadata=False, embed_thumbnail=False)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
    )
    summary = engine.download_url("https://soundcloud.com/artist/night-drive")
    assert summary.succeeded == 1
    res = summary.results[0]
    assert res.filepath == str(tmp_path / "Artist - Night Drive.m4a")
    assert Path(res.filepath).exists()
    assert not dirty_file.exists()
    assert res.target.display_title == "Artist - Night Drive"
    assert res.artwork_url == "https://i1.sndcdn.com/artworks-abc-t500x500.jpg"
    assert res.duration == 215


def test_all_playlist_tracks_download_in_parallel(tmp_path: Path) -> None:
    import threading

    track_count = 8
    barrier = threading.Barrier(track_count, timeout=3.0)

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        if not download:
            return {
                "_type": "playlist",
                "title": "Parallel Set",
                "entries": [
                    {"id": str(i), "title": f"Track {i}", "uploader": "DJ", "url": f"https://soundcloud.com/dj/t{i}"}
                    for i in range(track_count)
                ],
            }
        # All 8 workers MUST be active simultaneously to pass the barrier!
        barrier.wait()
        slug = url.rsplit("/", 1)[-1]
        out_file = tmp_path / "Parallel Set" / f"{slug}.m4a"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"m4a" * 500)
        return {"id": slug, "title": slug, "uploader": "DJ", "filepath": str(out_file)}

    cfg = Config(concurrency=0, embed_metadata=False, embed_thumbnail=False)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
    )
    summary = engine.download_url("https://soundcloud.com/dj/sets/parallel-set")
    assert summary.succeeded == track_count
    assert summary.failed == 0


def test_custom_stem_overrides_outtmpl_and_preserves_title(tmp_path: Path) -> None:
    from fscdl.engine import TrackTarget

    seen_outtmpls: list[str] = []
    out_file = tmp_path / "My 100% Pure Track.m4a"

    def handler(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
        seen_outtmpls.append(opts["outtmpl"]["default"])
        out_file.write_bytes(b"m4a" * 600)
        return {"id": "55", "title": "Original Server Title", "uploader": "DJ", "filepath": str(out_file)}

    target = TrackTarget(
        task_id="55",
        url="https://soundcloud.com/dj/orig",
        title="My 100% Pure Track",
        uploader="DJ",
        custom_stem="My 100% Pure Track",
    )
    cfg = Config(embed_metadata=False, embed_thumbnail=False)
    engine = DownloadEngine(
        cfg,
        output_dir=tmp_path,
        ydl_factory=lambda o: _FakeYDL(o, handler),
        ffmpeg_available=False,
    )
    summary = engine.download_targets("My 100% Pure Track", [target], is_playlist=False)
    assert summary.succeeded == 1
    assert seen_outtmpls[0].endswith("My 100%% Pure Track.%(ext)s")
    assert summary.results[0].target.title == "My 100% Pure Track"
    assert summary.results[0].target.display_title == "My 100% Pure Track"


def test_auth_token_scoped_to_soundcloud_only(tmp_path: Path) -> None:
    from fscdl.engine import _QuietLogger

    cfg = Config(auth_token="OAuth 2-99999-secret-token")
    engine = DownloadEngine(cfg, output_dir=tmp_path, ffmpeg_available=False)
    assert engine._has_cookies is True

    sc_opts = engine._base_ydl_opts(_QuietLogger(), for_url="https://soundcloud.com/user/likes")
    assert sc_opts["username"] == "oauth"
    assert sc_opts["password"] == "2-99999-secret-token"
    assert "http_headers" not in sc_opts

    other_opts = engine._base_ydl_opts(_QuietLogger(), for_url="https://example.com/track")
    assert "username" not in other_opts
    assert "password" not in other_opts


def test_resolve_authenticated_likes_url(monkeypatch) -> None:
    import io
    import json
    import urllib.error
    import urllib.request

    from fscdl.engine import resolve_authenticated_likes_url

    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._data = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self) -> bytes:
            return self._data

    seen_auth: list[str] = []

    def fake_urlopen(req, timeout=10.0):
        seen_auth.append(req.get_header("Authorization"))
        return _FakeResp({"username": "Jajuan", "permalink_url": "https://soundcloud.com/jajuan-r"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    likes_url, username = resolve_authenticated_likes_url("OAuth 2-111-abc")
    assert likes_url == "https://soundcloud.com/jajuan-r/likes"
    assert username == "Jajuan"
    assert seen_auth == ["OAuth 2-111-abc"]

    def fake_401(req, timeout=10.0):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", fake_401)
    try:
        resolve_authenticated_likes_url("super-secret-tok")
        raise AssertionError("Expected RuntimeError on 401")
    except RuntimeError as exc:
        assert "401" in str(exc)
        assert "super-secret-tok" not in str(exc)


def test_apply_track_rename_updates_file_prefix_collision_and_metadata(monkeypatch, tmp_path: Path) -> None:
    import subprocess

    from fscdl.engine import TrackResult, TrackTarget, update_audio_metadata

    pl_dir = tmp_path / "My Set"
    pl_dir.mkdir()
    orig_file = pl_dir / "01 - ALLCAPS - Song Name.m4a"
    orig_file.write_bytes(b"audio-bytes" * 200)

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        # Simulate ffmpeg writing output temp file
        Path(cmd[-1]).write_bytes(b"tagged-bytes" * 200)

        class _Proc:
            returncode = 0

        return _Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    cfg = Config(playlist_subfolder=True, overwrite=False)
    engine = DownloadEngine(cfg, output_dir=tmp_path, ffmpeg_available=True)

    target = TrackTarget(
        task_id="1",
        url="https://soundcloud.com/allcaps/song",
        title="Song Name",
        uploader="ALLCAPS",
        playlist_index=1,
        playlist_title="My Set",
        playlist_count=10,
    )
    res = TrackResult(target=target, status="done", filepath=str(orig_file))

    # Change ONLY artist (fixing ALL-CAPS) -> filename, target, and metadata tags all update!
    engine.apply_track_rename(res, new_title="Song Name", new_artist="Proper Artist", is_playlist=True)
    expected = pl_dir / "01 - Proper Artist - Song Name.m4a"
    assert res.filepath == str(expected)
    assert expected.exists()
    assert not orig_file.exists()
    assert target.uploader == "Proper Artist"
    assert target.title == "Song Name"
    assert target.custom_stem == "Proper Artist - Song Name"
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    assert "-c" in cmd and "copy" in cmd
    assert "title=Song Name" in cmd
    assert "artist=Proper Artist" in cmd
    assert expected.read_bytes() == b"tagged-bytes" * 200

    # No-op when nothing changed -> zero ffmpeg work
    seen_cmds.clear()
    engine.apply_track_rename(res, new_title="Song Name", new_artist="Proper Artist", is_playlist=True)
    assert seen_cmds == []

    # Collision safety when renaming to an existing track name
    existing = pl_dir / "02 - New Artist - Hit.m4a"
    existing.write_bytes(b"other-song" * 200)
    t2_file = pl_dir / "02 - Old - Track.m4a"
    t2_file.write_bytes(b"my-song" * 200)
    t2 = TrackTarget(task_id="2", url="u2", title="Track", uploader="Old", playlist_index=2, playlist_count=10)
    r2 = TrackResult(target=t2, status="done", filepath=str(t2_file))
    engine.ffmpeg_available = False
    engine.apply_track_rename(r2, new_title="Hit.m4a", new_artist="New Artist", is_playlist=True)
    assert Path(r2.filepath).name == "02 - New Artist - Hit (2).m4a"
    assert existing.read_bytes() == b"other-song" * 200
    assert Path(r2.filepath).read_bytes() == b"my-song" * 200

    # Failed ffmpeg tag update leaves original audio file intact
    def fake_fail(cmd, **kwargs):
        class _Fail:
            returncode = 1

        return _Fail()

    monkeypatch.setattr(subprocess, "run", fake_fail)
    assert update_audio_metadata(existing, title="X", artist="Y", ffmpeg_available=True) is False
    assert existing.read_bytes() == b"other-song" * 200
