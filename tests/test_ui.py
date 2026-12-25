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


