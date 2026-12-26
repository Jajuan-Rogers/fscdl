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
        (b"\t", KeyEvent("TAB")),
        (b"\x1b[9u", KeyEvent("TAB")),
        (b"\x1b[9;1u", KeyEvent("TAB")),
        (b"\x1b[Z", KeyEvent("SHIFT_TAB")),
        (b"\x1b[9;2u", KeyEvent("SHIFT_TAB")),
        (b"\x1b[A", KeyEvent("UP")),
        (b"\x1b[B", KeyEvent("DOWN")),
        (b"\x1bOA", KeyEvent("UP")),
        (b"\x1bOB", KeyEvent("DOWN")),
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


def test_live_fallback_view_renders_title_and_artist_fields() -> None:
    console = Console(width=80, force_terminal=True, color_system="truecolor")
    title_buf = TextInputBuffer("My Editable Track")
    artist_buf = TextInputBuffer("Editable Artist")
    view = _build_live_rename_view(
        idx=2,
        total=5,
        is_playlist=True,
        original_clean="Original Track",
        artist="ORIGINAL ARTIST",
        buf=title_buf,
        artist_buf=artist_buf,
        active_field=1,
        width=80,
    )
    with console.capture() as cap:
        console.print(view)
    out = cap.get()
    assert "2/5" in out
    assert "Title" in out
    assert "Artist" in out
    assert "My Editable Track" in out
    assert "Editable Artist" in out
    assert "Tab" in out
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


def test_streaming_rename_downloads_first_then_backgrounds_rest_and_updates_artist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import threading

    from fscdl.config import Config
    from fscdl.engine import DownloadEngine, TrackResult
    from fscdl.renamer import rename_targets_with_downloads

    cfg = Config(playlist_subfolder=True, embed_metadata=False, embed_thumbnail=False)
    engine = DownloadEngine(cfg, output_dir=tmp_path, ffmpeg_available=False)
    console = Console(width=100, no_color=True)

    # Flat playlist extraction initially yields generic "Track #" placeholders
    targets = [
        TrackTarget(task_id="1", url="https://soundcloud.com/dj/t1", title="Track 1", uploader="", playlist_index=1, playlist_title="Demo Set", playlist_count=3, entry_id="101"),
        TrackTarget(task_id="2", url="https://soundcloud.com/dj/t2", title="Track 2", uploader="", playlist_index=2, playlist_title="Demo Set", playlist_count=3, entry_id="102"),
        TrackTarget(task_id="3", url="https://soundcloud.com/dj/t3", title="Track 3", uploader="", playlist_index=3, playlist_title="Demo Set", playlist_count=3, entry_id="103"),
    ]

    track1_done = threading.Event()
    track2_started_during_prompt1 = threading.Event()
    pl_dir = tmp_path / "Demo Set"
    pl_dir.mkdir()

    def fake_download_single(target: TrackTarget, *, is_playlist: bool, is_recovery: bool = False) -> TrackResult:
        if target.entry_id == "101":
            target.title = "Real Midnight Song"
            target.uploader = "ALLCAPS DJ"
            fp = pl_dir / "01 - ALLCAPS DJ - Real Midnight Song.m4a"
            fp.write_bytes(b"a" * 2048)
            track1_done.set()
            return TrackResult(target=target, status="done", filepath=str(fp))
        if target.entry_id == "102":
            track2_started_during_prompt1.set()
            target.title = "Second Real Song"
            target.uploader = "COOL PRODUCER"
            fp = pl_dir / "02 - COOL PRODUCER - Second Real Song.m4a"
            fp.write_bytes(b"b" * 2048)
            return TrackResult(target=target, status="done", filepath=str(fp))
        return TrackResult(target=target, status="failed", error="track removed", error_kind="permanent")

    monkeypatch.setattr(engine, "_download_single", fake_download_single)

    prompt_count = 0
    seen_titles_on_prompt: list[str] = []

    def fake_title_input(_prompt: str) -> str:
        nonlocal prompt_count
        prompt_count += 1
        if prompt_count == 1:
            # Track 1 MUST already be downloaded before prompt 1 opens!
            assert track1_done.is_set()
            seen_titles_on_prompt.append(targets[0].title)
            # Track 2 MUST already be downloading in the background while renaming track 1!
            assert track2_started_during_prompt1.wait(timeout=2.0)
            return "Better Midnight"
        # Press 'q' on track 2 to stop renaming while keeping downloaded files intact
        seen_titles_on_prompt.append(targets[1].title)
        return "q"

    def fake_artist_input(_prompt: str) -> str:
        return "Proper DJ"

    summary, interrupted = rename_targets_with_downloads(
        engine,
        targets,
        is_playlist=True,
        collection_title="Demo Set",
        console=console,
        playlist_url="https://soundcloud.com/dj/sets/demo",
        playlist_id="999",
        input_fn=fake_title_input,
        artist_input_fn=fake_artist_input,
    )

    assert interrupted is False
    # Prompt saw real fetched titles, never "Track 1" / "Track 2"!
    assert seen_titles_on_prompt == ["Real Midnight Song", "Second Real Song"]
    assert summary.succeeded == 2
    assert summary.failed == 1

    # Track 1 was renamed with BOTH new title and new artist!
    renamed_fp = pl_dir / "01 - Proper DJ - Better Midnight.m4a"
    assert renamed_fp.exists()
    assert summary.results[0].filepath == str(renamed_fp)
    assert summary.results[0].target.title == "Better Midnight"
    assert summary.results[0].target.uploader == "Proper DJ"

    # Track 2 kept its downloaded file untouched after stopping rename on track 2!
    assert (pl_dir / "02 - COOL PRODUCER - Second Real Song.m4a").exists()

    # Manifest recorded the renamed title, artist, and filename!
    manifest_data = json.loads((pl_dir / ".fscdl-playlist.json").read_text(encoding="utf-8"))
    t1_entry = manifest_data["tracks"]["soundcloud 101"]
    assert t1_entry["title"] == "Better Midnight"
    assert t1_entry["uploader"] == "Proper DJ"
    assert t1_entry["filename"] == "01 - Proper DJ - Better Midnight.m4a"


def test_sync_terminal_cursor_emits_1based_ansi(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    buf = io.StringIO()
    monkeypatch.setattr(renamer.sys, "stdout", buf)
    renamer._sync_terminal_cursor(10, 14, visible=True)
    renamer._sync_terminal_cursor(0, 0, visible=False)
    assert buf.getvalue() == "\x1b[11;15H\x1b[?25h\x1b[1;1H\x1b[?25l"


@pytest.mark.skipif(renamer.sys.platform == "win32", reason="POSIX PTY test")
def test_curses_kitty_restores_cursor_from_artwork_and_deletes_last_char(tmp_path: Path) -> None:
    import fcntl
    import os
    import pty
    import select
    import struct
    import termios
    import time

    fake_art = tmp_path / "cover.jpg"
    fake_art.write_bytes(b"jpg")

    pid, master = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        renamer.sys.stdin = os.fdopen(0, "r")
        renamer.sys.stdout = os.fdopen(1, "w")
        console = Console(width=80, height=24, force_terminal=True)
        target = TrackTarget(task_id="1", url="u", title="Abc", uploader="Art", artwork_url="https://cdn.example/c.jpg")

        # Simulate kitten icat moving the physical cursor behind the artwork (row 3, col 20)
        def _fake_place(icat_cmd, image_path, *, x, y, width, height):
            renamer.sys.stdout.write("\x1b[3;20H")
            renamer.sys.stdout.flush()
            return True

        renamer._kitty_place_image = _fake_place  # type: ignore[assignment]
        renamer._kitty_clear_images = lambda: None  # type: ignore[assignment]

        seq = iter([
            KeyEvent("BACKSPACE"),
            KeyEvent("BACKSPACE"),
            KeyEvent("BACKSPACE"),
            KeyEvent("ENTER"),
        ])
        renamer._read_key_posix = lambda fd, resize_flag=None, **kw: next(seq)  # type: ignore[assignment]
        renamer._rename_with_curses_kitty(
            [target],
            is_playlist=False,
            collection_title="Abc",
            collection_artwork_url=None,
            icat_cmd=["kitten", "icat"],
            console=console,
            art_map_override={"https://cdn.example/c.jpg": fake_art},
            prefetch_static_art=False,
        )
        os._exit(0)

    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    out = b""
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.1)
        if not ready:
            break
        try:
            chunk = os.read(master, 8192)
            if not chunk:
                break
            out += chunk
        except OSError:
            break
    _, status = os.waitpid(pid, 0)
    os.close(master)
    assert os.waitstatus_to_exitcode(status) == 0

    rendered = out.decode("latin-1")
    # After fake kitten icat jumps to (3, 20), cursor MUST be restored to Title input right after "Abc"
    assert "\x1b[3;20H" in rendered
    after_icat = rendered.split("\x1b[3;20H", 1)[1]
    assert "\x1b[15;12H\x1b[38;5;231;48;5;236mAbc" in after_icat
    assert "\x1b[15;15H\x1b[?25h" in after_icat
    # Deleting all 3 characters clears the row completely (never leaves 'A' stuck on screen!)
    assert "          \x1b[0m\x1b[15;12H\x1b[?25h" in after_icat


