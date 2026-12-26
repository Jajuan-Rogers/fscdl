"""Tests for fscdl.cli."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fscdl.cli import main


def test_cli_config_set_show_get_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    target_dir = tmp_path / "Music" / "nested"

    assert not target_dir.exists()
    assert main(["config", "output", str(target_dir)]) == 0
    assert target_dir.is_dir()
    out_create = capsys.readouterr().out
    assert "did not exist" in out_create
    assert "created" in out_create
    assert cfg_path.exists()
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_output"] == str(target_dir.resolve())

    # Setting an existing directory should not print the "did not exist" notice.
    assert main(["config", "output", str(target_dir)]) == 0
    assert "did not exist" not in capsys.readouterr().out

    second_dir = tmp_path / "Other" / "SoundCloud"
    assert not second_dir.exists()
    assert main(["config", "set", "output", str(second_dir)]) == 0
    assert second_dir.is_dir()
    assert "did not exist" in capsys.readouterr().out

    assert main(["config", "get", "output"]) == 0
    out = capsys.readouterr().out
    assert str(second_dir.resolve()) in out

    assert main(["config", "path"]) == 0
    assert str(cfg_path) in capsys.readouterr().out

    assert main(["config", "set", "jobs", "6"]) == 0
    assert main(["config", "show"]) == 0
    assert "concurrency" in capsys.readouterr().out

    assert main(["config", "reset"]) == 0
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["default_output"] is None


def test_cli_get_creates_missing_output_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from fscdl import cli
    from fscdl.engine import RunSummary

    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    out_dir = tmp_path / "deeply" / "nested" / "tracks"
    assert not out_dir.exists()

    def fake_download(self, url: str) -> RunSummary:
        return RunSummary(output_dir=self.output_dir, succeeded=1)

    monkeypatch.setattr(cli.DownloadEngine, "download_url", fake_download)
    assert main(["get", "https://soundcloud.com/artist/track", "-o", str(out_dir)]) == 0
    assert out_dir.is_dir()
    out = capsys.readouterr().out
    assert "did not exist" in out
    assert "created" in out


def test_cli_get_without_output_or_default_returns_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    assert main(["get", "https://soundcloud.com/artist/track"]) == 2


def test_cli_version(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert "fscdl" in capsys.readouterr().out


def test_rename_targets_interactive_single_and_playlist() -> None:
    from rich.console import Console

    from fscdl.cli import rename_targets_interactive
    from fscdl.engine import TrackTarget

    console = Console(width=100, no_color=True)

    # Single track rename (also strips typed extension)
    single = [TrackTarget(task_id="1", url="https://soundcloud.com/a/b", title="Orig [123456]", uploader="Art")]
    assert rename_targets_interactive(
        single,
        is_playlist=False,
        collection_title="Orig",
        console=console,
        input_fn=lambda _p: "My Custom Title.m4a",
    )
    assert single[0].custom_stem == "My Custom Title"
    assert single[0].title == "My Custom Title"
    assert single[0].display_title == "My Custom Title"

    # Playlist: rename track 1, keep track 2 (blank), stop remaining at track 3 ('q')
    pl = [
        TrackTarget(task_id="1", url="https://soundcloud.com/a/1", title="One", uploader="A", playlist_index=1, playlist_count=4),
        TrackTarget(task_id="2", url="https://soundcloud.com/a/2", title="Two", uploader="A", playlist_index=2, playlist_count=4),
        TrackTarget(task_id="3", url="https://soundcloud.com/a/3", title="Three", uploader="A", playlist_index=3, playlist_count=4),
        TrackTarget(task_id="4", url="https://soundcloud.com/a/4", title="Four", uploader="A", playlist_index=4, playlist_count=4),
    ]
    answers = iter(["Renamed One", "", "q"])
    assert rename_targets_interactive(
        pl,
        is_playlist=True,
        collection_title="My Set",
        console=console,
        input_fn=lambda _p: next(answers),
    )
    assert pl[0].custom_stem == "Renamed One"
    assert pl[1].custom_stem is None
    assert pl[2].custom_stem is None
    assert pl[3].custom_stem is None

    # Cancelled via KeyboardInterrupt
    def _raise_int(_p: str) -> str:
        raise KeyboardInterrupt

    assert not rename_targets_interactive(
        [TrackTarget(task_id="x", url="u", title="T")],
        is_playlist=False,
        collection_title="T",
        console=console,
        input_fn=_raise_int,
    )


def test_cli_get_with_rename_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fscdl import cli
    from fscdl.engine import RunSummary

    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    captured_stems: list[str | None] = []
    stream_called = False
    dry_called = False

    def fake_probe_with_art(self, url: str):
        return {
            "id": "1",
            "title": "Old Name",
            "uploader": "Artist",
            "webpage_url": url,
            "thumbnail": "https://cdn.example/art.jpg",
        }

    def fake_dl_targets(self, c_title, targets, *, is_playlist, collection_artwork_url=None, **kwargs):
        captured_stems.extend(t.custom_stem for t in targets)
        return RunSummary(output_dir=self.output_dir, succeeded=len(targets))

    def fake_renamer(targets, *, is_playlist, collection_title, console, collection_artwork_url=None, input_fn=None):
        nonlocal dry_called
        dry_called = True
        assert collection_artwork_url == "https://cdn.example/art.jpg"
        targets[0].custom_stem = "Fresh Track Name"
        targets[0].title = "Fresh Track Name"
        return True

    def fake_stream_renamer(engine, targets, *, is_playlist, collection_title, console, collection_artwork_url=None, **kwargs):
        nonlocal stream_called
        stream_called = True
        assert collection_artwork_url == "https://cdn.example/art.jpg"
        return RunSummary(output_dir=engine.output_dir, succeeded=len(targets)), False

    monkeypatch.setattr(cli.DownloadEngine, "probe", fake_probe_with_art)
    monkeypatch.setattr(cli.DownloadEngine, "download_targets", fake_dl_targets)
    monkeypatch.setattr(cli, "rename_targets_interactive", fake_renamer)
    monkeypatch.setattr(cli, "rename_targets_with_downloads", fake_stream_renamer)

    # Normal --rename uses streaming download-while-renaming pipeline
    assert main(["get", "https://soundcloud.com/artist/old", "-o", str(out_dir), "--rename"]) == 0
    assert stream_called is True
    assert dry_called is False

    # --dry-run --rename uses pre-download interactive renamer without downloading
    stream_called = False
    assert main(["get", "https://soundcloud.com/artist/old", "-o", str(out_dir), "--rename", "--dry-run"]) == 0
    assert dry_called is True
    assert stream_called is False
    assert captured_stems == ["Fresh Track Name"]


def test_cli_likes_requires_token_and_masks_in_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    monkeypatch.delenv("FSCDL_AUTH_TOKEN", raising=False)

    assert main(["likes", "-o", str(tmp_path / "likes")]) == 2
    assert "auth token" in capsys.readouterr().out.lower()

    secret = "2-123456-999999-abcdef"
    assert main(["config", "set", "token", f"OAuth {secret}"]) == 0
    set_out = capsys.readouterr().out
    assert secret not in set_out
    assert "2-12…cdef" in set_out

    assert main(["config", "show"]) == 0
    show_out = capsys.readouterr().out
    assert secret not in show_out
    assert "2-12…cdef" in show_out


def test_cli_likes_resolves_and_respects_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fscdl import cli
    from fscdl.engine import RunSummary

    cfg_path = tmp_path / "fscdl.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    monkeypatch.setenv("FSCDL_AUTH_TOKEN", "2-111-token-xyz")
    out_dir = tmp_path / "likes"
    out_dir.mkdir()

    seen_count: list[int] = []
    seen_tokens: list[str | None] = []

    monkeypatch.setattr(
        cli,
        "resolve_authenticated_likes_url",
        lambda tok: ("https://soundcloud.com/tester/likes", "Tester"),
    )

    def fake_probe(self, url: str):
        seen_tokens.append(self.config.auth_token)
        assert url == "https://soundcloud.com/tester/likes"
        return {
            "_type": "playlist",
            "title": "Tester (Likes)",
            "entries": [
                {"id": str(i), "title": f"Song {i}", "uploader": "Art", "url": f"https://soundcloud.com/art/s{i}"}
                for i in range(5)
            ],
        }

    def fake_dl_targets(self, c_title, targets, *, is_playlist, collection_artwork_url=None, **kwargs):
        seen_count.append(len(targets))
        return RunSummary(output_dir=self.output_dir, succeeded=len(targets))

    monkeypatch.setattr(cli.DownloadEngine, "probe", fake_probe)
    monkeypatch.setattr(cli.DownloadEngine, "download_targets", fake_dl_targets)

    assert main(["likes", "-o", str(out_dir), "--limit", "2"]) == 0
    assert seen_tokens == ["2-111-token-xyz"]
    assert seen_count == [2]

    # Also verify `fscdl get https://soundcloud.com/you/likes` auto-resolves
    seen_count.clear()
    assert main(["get", "https://soundcloud.com/you/likes", "-o", str(out_dir), "--limit", "3"]) == 0
    assert seen_count == [3]


def test_all_commands_omit_output_use_config_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fscdl import cli
    from fscdl.engine import RunSummary

    cfg_path = tmp_path / "fscdl.json"
    default_dir = tmp_path / "DefaultMusic"
    # Test alias key ("output") directly in JSON to ensure manual edits work too.
    cfg_path.write_text(
        json.dumps({"output": str(default_dir), "auth_token": "2-test-tok"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FSCDL_CONFIG", str(cfg_path))
    monkeypatch.setattr(
        cli,
        "resolve_authenticated_likes_url",
        lambda tok: ("https://soundcloud.com/me/likes", "Me"),
    )

    seen_dirs: list[Path] = []

    def fake_probe(self, url: str):
        return {
            "_type": "playlist",
            "id": "123",
            "title": "Demo Set",
            "webpage_url": url,
            "entries": [
                {"id": "1", "title": "Track 1", "uploader": "Art", "url": "https://soundcloud.com/art/1"}
            ],
        }

    def fake_dl_url(self, url: str) -> RunSummary:
        seen_dirs.append(self.output_dir)
        return RunSummary(output_dir=self.output_dir, succeeded=1)

    def fake_dl_targets(self, c_title, targets, *, is_playlist, **kwargs) -> RunSummary:
        seen_dirs.append(self.output_dir)
        return RunSummary(output_dir=self.output_dir, succeeded=len(targets))

    monkeypatch.setattr(cli.DownloadEngine, "probe", fake_probe)
    monkeypatch.setattr(cli.DownloadEngine, "download_url", fake_dl_url)
    monkeypatch.setattr(cli.DownloadEngine, "download_targets", fake_dl_targets)

    # Every download entry point works cleanly without -o!
    assert main(["get", "https://soundcloud.com/art/1"]) == 0
    assert main(["https://soundcloud.com/art/1"]) == 0
    assert main(["diff", "https://soundcloud.com/art/sets/demo"]) == 0
    assert main(["likes"]) == 0
    assert main(["get", "https://soundcloud.com/art/1", "-o", ""]) == 0

    assert len(seen_dirs) == 5
    assert all(d == default_dir.resolve() for d in seen_dirs)
    assert default_dir.is_dir()



