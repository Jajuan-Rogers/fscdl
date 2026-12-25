"""Tests for cross-platform OS/distro detection, paths, and Kitty artwork display."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from fscdl import artwork, config, platform_info


def test_config_dirs_per_os(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert platform_info.get_config_dir("linux") == tmp_path / "xdg" / "fscdl"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert platform_info.get_config_dir("linux") == Path.home() / ".config" / "fscdl"
    assert platform_info.get_config_dir("macos") == Path.home() / ".config" / "fscdl"

    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    assert platform_info.get_config_dir("windows") == tmp_path / "AppData" / "Roaming" / "fscdl"


def test_detect_platform_persists_once_on_first_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "fscdl.json"
    calls = 0

    def fake_detect() -> tuple[str, str | None]:
        nonlocal calls
        calls += 1
        return ("linux", "arch")

    monkeypatch.setattr(config, "detect_platform", fake_detect)

    cfg1, _ = config.ensure_platform_config(cfg_path)
    assert cfg1.os == "linux"
    assert cfg1.distro == "arch"
    assert calls == 1
    assert cfg_path.exists()
    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert on_disk["os"] == "linux"
    assert on_disk["distro"] == "arch"

    # Second call must NOT re-detect since os is already saved.
    cfg2, _ = config.ensure_platform_config(cfg_path)
    assert cfg2.os == "linux"
    assert cfg2.distro == "arch"
    assert calls == 1


def test_detect_linux_distro_returns_none_on_non_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_info, "detect_os", lambda: "macos")
    assert platform_info.detect_linux_distro() is None
    monkeypatch.setattr(platform_info, "detect_os", lambda: "windows")
    assert platform_info.detect_linux_distro() is None


def test_extract_artwork_url() -> None:
    assert (
        artwork.extract_artwork_url({"thumbnail": "https://example.com/cover.jpg"})
        == "https://example.com/cover.jpg"
    )
    thumbs = [
        {"url": "https://example.com/small.jpg", "width": 100, "height": 100},
        {"url": "https://example.com/big.jpg", "width": 500, "height": 500},
    ]
    assert artwork.extract_artwork_url({"thumbnails": thumbs}) == "https://example.com/big.jpg"
    assert artwork.extract_artwork_url({}) is None


def test_is_kitty_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artwork.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("KITTY_WINDOW_ID", "1")
    assert artwork.is_kitty_terminal() is True

    monkeypatch.delenv("KITTY_WINDOW_ID", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    assert artwork.is_kitty_terminal() is True

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    assert artwork.is_kitty_terminal() is False


def test_display_kitty_artwork_places_small_image_and_text_beside_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    img = tmp_path / "cover.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    fake_stdout = io.StringIO()
    monkeypatch.setattr(artwork, "is_kitty_terminal", lambda: True)
    monkeypatch.setattr(artwork, "find_icat_command", lambda: ["kitten", "icat"])
    monkeypatch.setattr(artwork, "_query_cursor_position", lambda timeout=0.15: (10, 1))
    monkeypatch.setattr(artwork.sys, "stdout", fake_stdout)

    run_mock = MagicMock(return_value=subprocess.CompletedProcess(args=[], returncode=0))
    monkeypatch.setattr(artwork.subprocess, "run", run_mock)

    ok = artwork.display_kitty_artwork(
        title="Midnight City [1234567890]",
        artist="M83",
        artwork_path=img,
        duration=243,
        fmt="m4a",
        console=Console(width=80),
        img_cols=12,
        img_rows=6,
    )
    assert ok is True
    assert run_mock.called
    cmd = run_mock.call_args.args[0]
    assert cmd[:2] == ["kitten", "icat"]
    assert "--transfer-mode=stream" in cmd
    assert "--stdin=no" in cmd
    assert "--place=12x6@0x9" in cmd

    output = fake_stdout.getvalue()
    assert ";15H" in output  # text placed cleanly right beside 12-col artwork
    assert "Midnight City" in output
    assert "[1234567890]" not in output
    assert "M83" in output
    assert "M4A · 4:03" in output


def test_display_kitty_artwork_noops_outside_kitty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    img = tmp_path / "cover.jpg"
    img.write_bytes(b"img")
    monkeypatch.setattr(artwork, "is_kitty_terminal", lambda: False)
    assert artwork.display_kitty_artwork(title="T", artist="A", artwork_path=img) is False
