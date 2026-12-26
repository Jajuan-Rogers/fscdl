"""Tests for fscdl.ui single-line Rich Live rendering."""

from __future__ import annotations

import pytest
from rich.cells import cell_len
from rich.console import Console

from fscdl.ui import (
    DownloadDisplay,
    TaskState,
    render_overall_line,
    render_single_line_task,
)


@pytest.mark.parametrize("width", [30, 48, 64, 80, 100, 140])
@pytest.mark.parametrize(
    "phase",
    ["extracting", "downloading", "postprocessing", "retrying", "recovering", "done", "skipped", "failed"],
)
def test_single_line_task_never_wraps(width: int, phase: str) -> None:
    state = TaskState(
        task_id="t1",
        title="🎵 Super Long Artist Name With Emoji 🔥 & 日本語タイトル - Track (Extended VIP Remix) [2026]",
        phase=phase,  # type: ignore[arg-type]
        downloaded=3_500_000,
        total=5_000_000,
        speed=4_200_000.0,
        eta=1.0,
        attempt=2,
        strategy="no_thumb" if phase == "retrying" else "primary",
        status_note="retry 2/5 (2s)" if phase == "retrying" else "",
        is_recovery=(phase == "recovering"),
    )
    rendered = render_single_line_task(state, width=width, frame_idx=3)
    plain = rendered.plain
    assert "\n" not in plain
    assert cell_len(plain) < width


@pytest.mark.parametrize("width", [30, 50, 72, 100, 140])
def test_overall_line_never_wraps(width: int) -> None:
    rendered = render_overall_line(
        "My Giant SoundCloud Favorites & Late Night Vibes 🔥",
        completed=17,
        total=42,
        succeeded=15,
        skipped=1,
        failed=1,
        aggregate_speed=12_500_000.0,
        width=width,
        frame_idx=5,
        is_recovery_pass=False,
    )
    plain = rendered.plain
    assert "\n" not in plain
    assert cell_len(plain) < width


def test_download_display_live_render_single_and_clear_probe() -> None:
    console = Console(width=80, force_terminal=True, color_system="truecolor")
    display = DownloadDisplay(console=console, total_items=1, collection_title="probe")
    with display:
        display.register_task("probe", "https://soundcloud.com/a/b")
        display.clear_task("probe")
        display.register_task("123", "Cool Artist - Cool Track")
        display.update_task("123", phase="downloading", downloaded=50, total=100, speed=1024.0, eta=1.0)
        frame = display.render()
        assert "\n" not in frame.plain
        assert "Cool Artist" in frame.plain
        display.finish_task("123", "done")


def test_bar_sits_right_next_to_title_and_uses_thin_glyphs() -> None:
    st = TaskState(
        task_id="t",
        title="Short Song",
        phase="downloading",
        downloaded=50,
        total=100,
        speed=1_000_000.0,
        eta=1.0,
    )
    single = render_single_line_task(st, width=120, frame_idx=1).plain
    assert "Short Song ━" in single
    assert "█" not in single

    overall = render_overall_line("My Mix", 5, 10, 5, 0, 0, 2_000_000.0, width=120, frame_idx=1).plain
    assert "My Mix ━" in overall
    assert "█" not in overall


def test_finish_task_uses_nerd_font_icons() -> None:
    import io

    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=True, color_system="truecolor")
    display = DownloadDisplay(console=console, total_items=2, collection_title="Playlist")
    display.register_task("a", "Artist - Good Track")
    display.finish_task("a", "done")
    display.register_task("b", "Artist - Bad Track")
    display.finish_task("b", "failed", detail="network error")

    output = buf.getvalue()
    assert "(done)" not in output
    assert "Artist - Good Track" in output
    assert "\U000f0e1e" in output  # nf-md-check_bold
    assert "Artist - Bad Track" in output
    assert "\uf00d" in output  # nf-fa-xmark


def test_playlist_ratio_color_lerps_grey_to_green() -> None:
    from fscdl.ui import build_playlist_ratio_text, downloaded_ratio_color

    c0 = downloaded_ratio_color(0, 10)
    c5 = downloaded_ratio_color(5, 10)
    c10 = downloaded_ratio_color(10, 10)

    assert c0 == "#8a8a96"   # starts grey
    assert c10 == "#00e676"  # ends green
    # Midpoint strictly between grey and green in every channel
    assert int(c10[1:3], 16) < int(c5[1:3], 16) < int(c0[1:3], 16)
    assert int(c0[3:5], 16) < int(c5[3:5], 16) < int(c10[3:5], 16)

    ratio = build_playlist_ratio_text(3, 10)
    assert ratio.plain == "3 / 10"
    assert downloaded_ratio_color(3, 10) in str(ratio.spans[0].style)
    assert "#00e676" in str(ratio.spans[-1].style)


def test_compute_playlist_block_layout_alignment() -> None:
    from fscdl.ui import compute_playlist_block_layout

    # Normal title wider than ratio -> ratio centered beneath title, block vertically centered on 6-row art
    fmt_title, ratio_str, t_col, r_col, t_row, r_row = compute_playlist_block_layout(
        "Late Night Drive [123456]",
        0,
        12,
        img_cols=12,
        img_rows=6,
        term_width=80,
    )
    assert fmt_title == "Late Night Drive"
    assert ratio_str == "0 / 12"
    assert t_row == 2
    assert r_row == 3
    assert t_col == 15
    assert r_col == 15 + (len("Late Night Drive") - len("0 / 12")) // 2

    # Short title narrower than ratio -> title centered above ratio
    fmt_short, ratio_wide, t_col2, r_col2, _, _ = compute_playlist_block_layout(
        "Mix",
        12,
        100,
        img_cols=12,
        img_rows=6,
        term_width=80,
    )
    assert fmt_short == "Mix"
    assert ratio_wide == "12 / 100"
    assert r_col2 == 15
    assert t_col2 == 15 + (len("12 / 100") - len("Mix")) // 2


def test_playlist_progress_group_non_kitty_and_failures() -> None:
    from fscdl.ui import render_playlist_progress_group

    console = Console(width=80, force_terminal=True, color_system="truecolor")
    grp = render_playlist_progress_group(
        "My Cool Playlist",
        2,
        3,
        ["Broken Song [987654]"],
        width=80,
    )
    with console.capture() as cap:
        console.print(grp)
    out = cap.get()
    assert "My Cool Playlist" in out
    assert "2" in out and "3" in out
    assert "\uf00d" in out
    assert "Broken Song" in out
    assert "[987654]" not in out
    # Nerd font red x appears to the LEFT of the song title
    assert out.index("\uf00d") < out.index("Broken Song")


def test_playlist_view_kitty_icat_renders_once_lerps_and_prints_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import io
    import subprocess

    from fscdl import artwork

    fake_img = tmp_path / "cover.jpg"
    fake_img.write_bytes(b"jpg-data")
    icat_calls: list[list[str]] = []
    stdout_buf = io.StringIO()

    monkeypatch.setattr(artwork, "is_kitty_terminal", lambda: True)
    monkeypatch.setattr(artwork, "find_icat_command", lambda: ["kitten", "icat"])
    monkeypatch.setattr(artwork, "download_artwork_temp", lambda url, d: fake_img)
    monkeypatch.setattr(artwork, "_query_cursor_position", lambda: (20, 1))

    def fake_run(cmd, **kwargs):
        icat_calls.append(list(cmd))

        class _Proc:
            returncode = 0

        return _Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("fscdl.ui.sys.stdout", stdout_buf)

    console = Console(file=stdout_buf, width=80, height=24, force_terminal=True, color_system="truecolor")
    display = DownloadDisplay(console=console, total_items=2, collection_title="Set")
    with display:
        started = display.start_playlist_view(
            "Night Set",
            2,
            artwork_url="https://cdn.example/pl.jpg",
            kitty_artwork=True,
        )
        assert started is True
        assert display.playlist_rendered_kitty is True
        # Cursor row 20 + 6 rows = 26 > 24 -> scrolled up 2 rows so artwork sits on rows 18..23 (place@0x17)
        assert len(icat_calls) == 1
        assert "--place=12x6@0x17" in icat_calls[0]

        display.register_task("1", "Good Song")
        display.finish_task("1", "done")
        display.register_task("2", "Bad Song")
        display.finish_task("2", "failed", detail="404")

    out = stdout_buf.getvalue()
    # icat ran only ONCE (no flicker/re-drawing on updates!)
    assert len(icat_calls) == 1
    assert "Night Set" in out
    assert "0" in out and "2" in out
    assert "\uf00d" in out
    assert "Bad Song" in out
    assert "Good Song" not in out
    # Initial ratio starts grey (#8a8a96 -> 138;138;150) and updates toward green
    assert "38;2;138;138;150m0" in out
    assert "38;2;0;230;118m" in out
    import re
    ratios = re.findall(r"(\d+)\x1b\[2;37m / \x1b\[0m\x1b\[1;38;2;0;230;118m(\d+)", out)
    assert ratios[0] == ("0", "2")
    assert all(r[1] == "2" for r in ratios)
    assert ratios[-1] == ("1", "2")


def test_playlist_finish_task_deduplicates_by_task_id() -> None:
    console = Console(width=80, force_terminal=True, color_system="truecolor")
    display = DownloadDisplay(console=console, total_items=2, collection_title="Two Track Set")
    display.start_playlist_view("Two Track Set", 2, artwork_url=None, kitty_artwork=False)
    assert display._playlist_counts_locked() == (0, 2, 2)

    display.register_task("1-a", "Track A")
    display.finish_task("1-a", "done")
    # Duplicate completion for the same task_id must NOT double-count!
    display.finish_task("1-a", "done")
    display.finish_task("1-a", "skipped")
    assert display._playlist_counts_locked() == (1, 1, 2)

    display.register_task("2-b", "Track B")
    display.finish_task("2-b", "done")
    display.finish_task("2-b", "done")
    assert display._playlist_counts_locked() == (2, 0, 2)


def test_playlist_kitty_does_not_flash_live_before_artwork_loads(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import io
    import subprocess

    from fscdl import artwork

    fake_img = tmp_path / "cover.jpg"
    fake_img.write_bytes(b"jpg")
    stdout_buf = io.StringIO()
    saw_active_during_download: list[bool] = []

    console = Console(file=stdout_buf, width=80, height=24, force_terminal=True, color_system="truecolor")
    display = DownloadDisplay(console=console, total_items=1, collection_title="probe")

    def fake_dl_art(url, d):
        saw_active_during_download.append(display.playlist_view_active)
        return fake_img

    monkeypatch.setattr(artwork, "is_kitty_terminal", lambda: True)
    monkeypatch.setattr(artwork, "find_icat_command", lambda: ["kitten", "icat"])
    monkeypatch.setattr(artwork, "download_artwork_temp", fake_dl_art)
    monkeypatch.setattr(artwork, "_query_cursor_position", lambda: (10, 1))
    monkeypatch.setattr("fscdl.ui.sys.stdout", stdout_buf)

    def fake_run(cmd, **kwargs):
        class _Proc:
            returncode = 0

        return _Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    with display:
        assert display.start_playlist_view("Clean Set", 4, artwork_url="https://cdn.example/a.jpg") is True
    assert saw_active_during_download == [False]
    assert display._playlist_counts_locked() == (0, 4, 4)
