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
