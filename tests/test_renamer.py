"""Tests for fscdl.renamer: TextInputBuffer, key decoding, Kitty vs Live dispatch, and artwork prefetch."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from rich.cells import cell_len
from rich.console import Console

from fscdl import renamer
from fscdl.engine import TrackTarget
from fscdl.renamer import (
    KeyEvent,
    TextInputBuffer,
    _apply_renamed_value,
    _build_live_rename_view,
    _clean_initial_stem,
    parse_key_sequence,
    prefetch_artwork_map,
    rename_targets_interactive,
)


def test_text_input_buffer_editing_and_viewport() -> None:
    buf = TextInputBuffer("Hello World")
    buf.move_left()
    buf.move_left()
    buf.insert("X")
    assert buf.text == "Hello WorXld"
    buf.backspace()
    assert buf.text == "Hello World"
    buf.delete()
    assert buf.text == "Hello Word"
    buf.move_home()
    buf.insert("> ")
    assert buf.text == "> Hello Word"
    buf.move_end()
    buf.delete_word_back()
    assert buf.text == "> Hello "
    buf.kill_to_start()
    assert buf.text == ""

    # Long Unicode title scrolls cleanly inside narrow viewport
    long_buf = TextInputBuffer("🎵 Artist Name - Very Long Song Title (Extended Mix)")
    vis, cur_col = long_buf.visible_slice(20)
    assert cell_len(vis) <= 20
    assert 0 <= cur_col < 20


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"\r", KeyEvent("ENTER")),
        (b"\n", KeyEvent("ENTER")),
        (b"\x1b[13u", KeyEvent("ENTER")),
        (b"\x1b[13;1u", KeyEvent("ENTER")),
        (b"\x1bOM", KeyEvent("ENTER")),
        (b"\x1b[13;2u", KeyEvent("SHIFT_ENTER")),
        (b"\x1b[27;2;13~", KeyEvent("SHIFT_ENTER")),
        (b"\x1b", KeyEvent("ESCAPE")),
        (b"\x1b[27u", KeyEvent("ESCAPE")),
        (b"\x1b[27;1u", KeyEvent("ESCAPE")),
        (b"\x03", KeyEvent("CTRL_C")),
        (b"\x7f", KeyEvent("BACKSPACE")),
        (b"\x08", KeyEvent("BACKSPACE")),
        (b"\x1b[3~", KeyEvent("DELETE")),
        (b"\x1b[D", KeyEvent("LEFT")),
        (b"\x1b[C", KeyEvent("RIGHT")),
        (b"\x1b[H", KeyEvent("HOME")),
        (b"\x1b[F", KeyEvent("END")),
        (b"\x01", KeyEvent("HOME")),
        (b"\x05", KeyEvent("END")),
        (b"\x15", KeyEvent("CTRL_U")),
        (b"\x0b", KeyEvent("CTRL_K")),
        (b"\x17", KeyEvent("CTRL_W")),
        (b"a", KeyEvent("CHAR", "a")),
        ("é".encode("utf-8"), KeyEvent("CHAR", "é")),
        ("🎵".encode("utf-8"), KeyEvent("CHAR", "🎵")),
        (b"\x1b[99Z", KeyEvent("NOOP")),
    ],
)
def test_parse_key_sequence(raw: bytes, expected: KeyEvent) -> None:
    ev, consumed = parse_key_sequence(raw)
    assert ev == expected
    assert consumed == len(raw)


def test_clean_and_apply_rename_value() -> None:
    t = TrackTarget(task_id="1", url="u", title="Track [1849203847]", uploader="Artist")
    assert _clean_initial_stem(t) == "Track"
    assert _apply_renamed_value(t, "Track", "Track") is False
    assert _apply_renamed_value(t, "", "Track") is False
    assert _apply_renamed_value(t, "New: Name.m4a", "Track") is True
    assert t.custom_stem == "New_ Name"
    assert t.title == "New_ Name"


def test_dispatch_kitty_vs_non_kitty(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = [TrackTarget(task_id="1", url="u", title="Song", uploader="Artist")]
    console = Console(width=80, no_color=True)

    curses_mock = MagicMock(return_value=(True, 1, 0))
    live_mock = MagicMock(return_value=(True, 0, 1))
    monkeypatch.setattr(renamer, "_rename_with_curses_kitty", curses_mock)
    monkeypatch.setattr(renamer, "_rename_with_live_fallback", live_mock)
    monkeypatch.setattr(renamer.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(renamer.sys, "platform", "linux")

    # Kitty + kitten available -> uses curses floating pane
    monkeypatch.setattr(renamer, "is_kitty_terminal", lambda: True)
    monkeypatch.setattr(renamer, "find_icat_command", lambda: ["kitten", "icat"])
    assert rename_targets_interactive(
        targets, is_playlist=False, collection_title="Song", console=console
    )
    assert curses_mock.call_count == 1
    assert live_mock.call_count == 0

    # Non-Kitty -> strictly uses simple Rich Live fallback (no curses, no cover art)
    curses_mock.reset_mock()
    monkeypatch.setattr(renamer, "is_kitty_terminal", lambda: False)
    assert rename_targets_interactive(
        targets, is_playlist=False, collection_title="Song", console=console
    )
    assert curses_mock.call_count == 0
    assert live_mock.call_count == 1


def test_live_fallback_view_renders_cleanly() -> None:
    console = Console(width=80, force_terminal=True, color_system="truecolor")
    buf = TextInputBuffer("My Editable Track")
    view = _build_live_rename_view(
        idx=2,
        total=5,
        is_playlist=True,
        original_clean="Original Track",
        artist="Cool Artist",
        buf=buf,
        width=80,
    )
    with console.capture() as cap:
        console.print(view)
    out = cap.get()
    assert "2/5" in out
    assert "My Editable Track" in out
    assert "Shift+Enter" in out


def test_prefetch_artwork_deduplicates_urls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_dl(url: str, dest: Path, timeout: float = 3.5) -> Path:
        calls.append(url)
        out = dest.with_suffix(".jpg")
        out.write_bytes(b"jpg")
        return out

    monkeypatch.setattr(renamer, "_download_single_art", fake_dl)
    targets = [
        TrackTarget(task_id=str(i), url=f"u{i}", title=f"T{i}", artwork_url="https://cdn.example/cover.jpg")
        for i in range(6)
    ]
    art_map = prefetch_artwork_map(targets, tmp_path)
    assert calls == ["https://cdn.example/cover.jpg"]
    assert "https://cdn.example/cover.jpg" in art_map
