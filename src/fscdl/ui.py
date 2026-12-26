"""Rich Live single-line colorful progress UI for fscdl."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from fscdl.utils import format_bytes, format_duration, format_eta, format_speed, strip_bracketed_numbers

TaskPhase = Literal[
    "queued",
    "extracting",
    "downloading",
    "postprocessing",
    "retrying",
    "recovering",
    "done",
    "skipped",
    "failed",
]

# Smooth braille spinner frames & Nerd Font status icons
_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_ICON_CHECK = "\U000f0e1e"  # nf-md-check_bold
_ICON_XMARK = "\uf00d"      # nf-fa-xmark

# Signature fscdl palette for crisp thin horizontal bars (never blend vertically when stacked)
_DOWNLOAD_GRADIENT = ((255, 85, 0), (255, 160, 30), (255, 215, 64))
_OVERALL_GRADIENT = ((0, 200, 255), (0, 230, 150))
_POST_GRADIENT = ((190, 90, 255), (255, 80, 190))
_RECOVERY_GRADIENT = ((0, 210, 255), (170, 100, 255))
_RETRY_COLOR = "#ffb300"
_DONE_COLOR = "#00e676"
_SKIP_COLOR = "#4fc3f7"
_FAIL_COLOR = "#ff5252"
_TRACK_EMPTY_COLOR = "#3c3c4c"


def _lerp_rgb(stops: tuple[tuple[int, int, int], ...], t: float) -> str:
    """Interpolate a hex RGB color along two or more color stops."""
    t = max(0.0, min(1.0, t))
    if len(stops) == 1:
        r, g, b = stops[0]
        return f"#{r:02x}{g:02x}{b:02x}"
    scaled = t * (len(stops) - 1)
    idx = min(int(scaled), len(stops) - 2)
    local_t = scaled - idx
    r1, g1, b1 = stops[idx]
    r2, g2, b2 = stops[idx + 1]
    r = int(r1 + (r2 - r1) * local_t)
    g = int(g1 + (g2 - g1) * local_t)
    b = int(b1 + (b2 - b1) * local_t)
    return f"#{r:02x}{g:02x}{b:02x}"


# Playlist progress overhaul palette: downloaded lerps grey -> green; left stays green.
_RATIO_GREY_RGB = (138, 138, 150)
_RATIO_GREEN_RGB = (0, 230, 118)
_WS_RE = re.compile(r"\s+")


def _hex_to_ansi_fg(hex_color: str, *, bold: bool = False) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    prefix = "1;" if bold else ""
    return f"\x1b[{prefix}38;2;{r};{g};{b}m"


def downloaded_ratio_color(downloaded: int, total: int) -> str:
    """Return hex RGB color lerped from grey (0) to green (total)."""
    t = (downloaded / total) if total > 0 else 0.0
    return _lerp_rgb((_RATIO_GREY_RGB, _RATIO_GREEN_RGB), t)


def format_playlist_title(title: str, max_width: int) -> str:
    """Clean and format a playlist title for bold header display."""
    cleaned = strip_bracketed_numbers(title or "Playlist")
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if not cleaned:
        cleaned = "Playlist"
    return _fit_text(cleaned, max(4, max_width))


def build_playlist_ratio_text(downloaded: int, left: int, total: int) -> Text:
    """Build styled ``<downloaded> / <left>`` ratio with grey→green lerp on downloaded."""
    dl_color = downloaded_ratio_color(downloaded, total)
    ratio = Text(no_wrap=True, overflow="ignore")
    ratio.append(str(max(0, downloaded)), style=f"bold {dl_color}")
    ratio.append(" / ", style="dim #7a7a88")
    ratio.append(str(max(0, left)), style=f"bold {_DONE_COLOR}")
    return ratio


def compute_playlist_block_layout(
    title: str,
    downloaded: int,
    left: int,
    *,
    img_cols: int,
    img_rows: int,
    term_width: int,
) -> tuple[str, str, int, int, int, int]:
    """Compute exact 0-based column offsets and row offsets beside Kitty playlist artwork.

    Returns ``(formatted_title, ratio_plain, title_col_0, ratio_col_0, title_row_off, ratio_row_off)``.
    """
    text_col_0 = img_cols + 3  # artwork cols + 2-space visual margin + 1-col gap
    max_text_cols = max(8, term_width - text_col_0 - 1)
    fmt_title = format_playlist_title(title, max_text_cols)
    ratio_plain = f"{max(0, downloaded)} / {max(0, left)}"

    title_w = cell_len(fmt_title)
    ratio_w = cell_len(ratio_plain)
    block_w = max(title_w, ratio_w)

    title_col_0 = text_col_0 + max(0, (block_w - title_w) // 2)
    ratio_col_0 = text_col_0 + max(0, (block_w - ratio_w) // 2)
    title_row_off = max(0, (img_rows - 2) // 2)
    ratio_row_off = title_row_off + 1
    return fmt_title, ratio_plain, title_col_0, ratio_col_0, title_row_off, ratio_row_off


def render_playlist_progress_group(
    title: str,
    downloaded: int,
    left: int,
    total: int,
    failed_titles: list[str],
    *,
    width: int,
) -> Group:
    """Render the clean playlist header, lerped ratio, and any failed tracks (non-Kitty fallback)."""
    max_w = max(20, width - 2)
    fmt_title = format_playlist_title(title, max_w)
    ratio_text = build_playlist_ratio_text(downloaded, left, total)

    title_w = cell_len(fmt_title)
    ratio_w = cell_len(ratio_text.plain)
    block_w = max(title_w, ratio_w)
    title_pad = max(0, (block_w - title_w) // 2)
    ratio_pad = max(0, (block_w - ratio_w) // 2)

    title_line = Text(no_wrap=True, overflow="ellipsis")
    if title_pad:
        title_line.append(" " * title_pad)
    title_line.append(fmt_title, style="bold white")

    ratio_line = Text(no_wrap=True, overflow="crop")
    if ratio_pad:
        ratio_line.append(" " * ratio_pad)
    ratio_line.append_text(ratio_text)

    lines: list[RenderableType] = [title_line, ratio_line]
    for song in failed_titles:
        clean_song = _fit_text(strip_bracketed_numbers(song), max(6, max_w - 2))
        fail_line = Text(no_wrap=True, overflow="ellipsis")
        fail_line.append(f"{_ICON_XMARK} ", style=f"bold {_FAIL_COLOR}")
        fail_line.append(clean_song, style="bold white")
        lines.append(fail_line)

    return Group(*lines)


def _build_bar(
    ratio: float,
    width: int,
    gradient: tuple[tuple[int, int, int], ...],
    *,
    pulse_offset: float | None = None,
    solid_color: str | None = None,
) -> Text:
    """Build a crisp thin single-line Unicode bar of exact cell width."""
    width = max(4, width)
    ratio = max(0.0, min(1.0, ratio))
    bar = Text(no_wrap=True, overflow="ignore")

    if pulse_offset is not None:
        center = pulse_offset % 1.0
        for i in range(width):
            pos = i / max(1, width - 1)
            dist = abs(pos - center)
            dist = min(dist, 1.0 - dist)
            if dist < 0.22:
                color = solid_color or _lerp_rgb(gradient, pos)
                bar.append("━", style=f"bold {color}")
            else:
                bar.append("─", style=_TRACK_EMPTY_COLOR)
        return bar

    exact_fill = ratio * width
    full = int(exact_fill)
    frac = exact_fill - full

    for i in range(full):
        pos = i / max(1, width - 1)
        color = solid_color or _lerp_rgb(gradient, pos)
        bar.append("━", style=color)

    remaining = width - full
    if remaining > 0 and frac >= 0.35:
        pos = full / max(1, width - 1)
        color = solid_color or _lerp_rgb(gradient, pos)
        bar.append("╸", style=color)
        remaining -= 1

    if remaining > 0:
        bar.append("─" * remaining, style=_TRACK_EMPTY_COLOR)

    return bar


def _fit_text(value: str, max_width: int) -> str:
    """Clamp a string to at most ``max_width`` terminal cells with ellipsis (no trailing padding)."""
    if max_width <= 0:
        return ""
    cleaned = value.replace("\n", " ").replace("\r", " ").replace("\t", " ").strip()
    if cell_len(cleaned) <= max_width:
        return cleaned
    if max_width == 1:
        return "…"
    truncated = set_cell_size(cleaned, max_width - 1)
    while truncated and cell_len(truncated) > max_width - 1:
        truncated = truncated[:-1]
    return truncated.rstrip() + "…"


def _append_fitted(line: Text, content: str, style: str, max_width: int) -> None:
    """Append styled text without allowing the total line cell width to exceed max_width."""
    used = cell_len(line.plain)
    avail = max_width - used
    if avail <= 0:
        return
    if cell_len(content) <= avail:
        line.append(content, style=style)
    else:
        line.append(set_cell_size(content, avail), style=style)


@dataclass
class TaskState:
    """Live state of a single track download."""

    task_id: str
    title: str
    phase: TaskPhase = "queued"
    downloaded: int = 0
    total: int | None = None
    speed: float | None = None
    eta: float | None = None
    attempt: int = 1
    strategy: str = ""
    status_note: str = ""
    updated_at: float = field(default_factory=time.monotonic)
    is_recovery: bool = False

    @property
    def ratio(self) -> float:
        if self.phase in ("done", "skipped"):
            return 1.0
        if self.total and self.total > 0:
            return max(0.0, min(1.0, self.downloaded / self.total))
        return 0.0


def render_single_line_task(
    state: TaskState,
    width: int,
    frame_idx: int,
) -> Text:
    """Render a task strictly onto ONE terminal line (never wraps)."""
    # Leave 1-cell margin so terminals never auto-wrap on the last column.
    max_w = max(20, width - 1)
    line = Text(no_wrap=True, overflow="crop")
    spinner = _SPINNER_FRAMES[frame_idx % len(_SPINNER_FRAMES)]

    # 1) Status glyph (2 cols: icon + space)
    if state.phase == "done":
        icon, icon_style = _ICON_CHECK, f"bold {_DONE_COLOR}"
    elif state.phase == "skipped":
        icon, icon_style = "↷", f"bold {_SKIP_COLOR}"
    elif state.phase == "failed":
        icon, icon_style = _ICON_XMARK, f"bold {_FAIL_COLOR}"
    elif state.phase == "retrying":
        icon, icon_style = spinner, f"bold {_RETRY_COLOR}"
    elif state.phase == "postprocessing":
        icon, icon_style = spinner, "bold #d580ff"
    elif state.phase == "recovering":
        icon, icon_style = spinner, "bold #00e5ff"
    else:
        icon, icon_style = spinner, "bold #ff7722"

    # 2) Optional short badge (e.g. 'r2', 'fb', 'fix')
    badge = ""
    badge_style = "dim"
    if state.phase == "retrying":
        badge = f"r{state.attempt}"
        badge_style = f"bold {_RETRY_COLOR}"
    elif state.is_recovery and state.phase not in ("done", "failed", "skipped"):
        badge = "rc"
        badge_style = "bold #00e5ff"
    elif state.strategy and state.strategy != "primary" and state.phase not in ("done", "failed", "skipped"):
        badge = "fb"
        badge_style = "bold #e040fb"

    # 3) Right-hand metrics (adapt cleanly to terminal width)
    pct_str = f"{int(round(state.ratio * 100)):3d}%"
    size_str = ""
    if state.total and state.total > 0:
        size_str = f"{format_bytes(state.downloaded)}/{format_bytes(state.total)}"
    elif state.downloaded > 0:
        size_str = format_bytes(state.downloaded)

    if state.phase == "extracting":
        tail_parts = ["loading"]
    elif state.phase == "postprocessing":
        tail_parts = [state.status_note or "tagging"]
    elif state.phase == "retrying":
        tail_parts = [state.status_note or f"retry {state.attempt}"]
    elif state.phase == "done":
        tail_parts = [pct_str]
        if size_str and max_w >= 65:
            tail_parts.append(size_str)
    elif state.phase == "skipped":
        tail_parts = ["exists"]
    elif state.phase == "failed":
        tail_parts = ["failed"]
    else:
        tail_parts = [pct_str]
        if max_w >= 78 and size_str:
            tail_parts.append(size_str)
        if max_w >= 60 and state.speed:
            tail_parts.append(format_speed(state.speed))
        if max_w >= 48 and state.eta is not None:
            tail_parts.append(format_eta(state.eta))

    tail_str = " ".join(tail_parts)
    if badge:
        badge_block = f" [{badge}]"
    else:
        badge_block = ""

    # 4) Budget exact widths: icon(2) + title + gap(1) + bar + gap(1) + tail + badge
    fixed = 2 + 1 + 1 + cell_len(tail_str) + cell_len(badge_block)
    remaining = max(8, max_w - fixed)

    if max_w >= 110:
        bar_w = 32
    elif max_w >= 80:
        bar_w = min(28, max(16, remaining // 2))
    elif max_w >= 55:
        bar_w = min(22, max(12, remaining // 2))
    else:
        bar_w = min(14, max(6, remaining // 2))

    # Ensure title always keeps at least a readable slice on narrow terminals
    bar_w = min(bar_w, max(6, remaining - 8))
    title_w = max(4, remaining - bar_w)

    title_display = _fit_text(state.title, title_w)

    # 5) Choose bar style / animation
    pulse = (time.monotonic() * 1.15) if state.phase in ("extracting", "postprocessing", "retrying", "queued") or (
        state.phase in ("downloading", "recovering") and not state.total
    ) else None

    if state.phase == "done":
        bar = _build_bar(1.0, bar_w, _DOWNLOAD_GRADIENT, solid_color=_DONE_COLOR)
        tail_style = f"bold {_DONE_COLOR}"
    elif state.phase == "skipped":
        bar = _build_bar(1.0, bar_w, _DOWNLOAD_GRADIENT, solid_color=_SKIP_COLOR)
        tail_style = _SKIP_COLOR
    elif state.phase == "failed":
        bar = _build_bar(state.ratio, bar_w, _DOWNLOAD_GRADIENT, solid_color=_FAIL_COLOR)
        tail_style = f"bold {_FAIL_COLOR}"
    elif state.phase == "postprocessing":
        bar = _build_bar(1.0, bar_w, _POST_GRADIENT, pulse_offset=pulse)
        tail_style = "bold #d580ff"
    elif state.phase == "retrying":
        bar = _build_bar(state.ratio, bar_w, _DOWNLOAD_GRADIENT, pulse_offset=pulse, solid_color=_RETRY_COLOR)
        tail_style = f"bold {_RETRY_COLOR}"
    elif state.phase == "recovering" or state.is_recovery:
        bar = _build_bar(state.ratio, bar_w, _RECOVERY_GRADIENT, pulse_offset=pulse)
        tail_style = "bold #00e5ff"
    else:
        bar = _build_bar(state.ratio, bar_w, _DOWNLOAD_GRADIENT, pulse_offset=pulse)
        tail_style = "bold #ffd54f"

    line.append(f"{icon} ", style=icon_style)
    line.append(title_display, style="bold white" if state.phase not in ("skipped", "failed") else "dim white")
    line.append(" ")
    line.append_text(bar)
    line.append(" ")
    _append_fitted(line, tail_str, tail_style, max_w)
    if badge_block:
        _append_fitted(line, badge_block, badge_style, max_w)

    # Guarantee final length never exceeds max_w
    if cell_len(line.plain) > max_w:
        trimmed = set_cell_size(line.plain, max_w)
        return Text(trimmed, style="white", no_wrap=True, overflow="crop")
    return line


def render_overall_line(
    label: str,
    completed: int,
    total: int,
    succeeded: int,
    skipped: int,
    failed: int,
    aggregate_speed: float,
    width: int,
    frame_idx: int,
    is_recovery_pass: bool = False,
) -> Text:
    """Render a compact, colorful single-line overall playlist progress bar."""
    max_w = max(20, width - 1)
    line = Text(no_wrap=True, overflow="crop")
    spinner = _SPINNER_FRAMES[frame_idx % len(_SPINNER_FRAMES)]
    done_all = completed >= total and total > 0

    ratio = (completed / total) if total > 0 else 0.0
    pct_str = f"{int(round(ratio * 100)):3d}%"
    counter = f"{completed}/{total}"

    stats_parts = [pct_str, counter]
    if max_w >= 68:
        stats_parts.append(f"{_ICON_CHECK}{succeeded}")
        if skipped:
            stats_parts.append(f"↷{skipped}")
        if failed:
            stats_parts.append(f"{_ICON_XMARK}{failed}")
    if max_w >= 80 and aggregate_speed > 0 and not done_all:
        stats_parts.append(format_speed(aggregate_speed))

    tail_str = " ".join(stats_parts)
    prefix_icon = f"{_ICON_CHECK} " if done_all else f"{spinner} "
    prefix_style = f"bold {_DONE_COLOR}" if done_all else ("bold #00e5ff" if is_recovery_pass else "bold #ff7722")
    fixed = cell_len(prefix_icon) + 1 + 1 + cell_len(tail_str)
    remaining = max(8, max_w - fixed)
    if max_w >= 110:
        bar_w = 32
    elif max_w >= 80:
        bar_w = min(28, max(16, remaining // 2))
    else:
        bar_w = min(22, max(8, remaining // 2))
    bar_w = min(bar_w, max(6, remaining - 6))
    label_w = max(4, remaining - bar_w)

    title = f"[recovery] {label}" if is_recovery_pass else label
    title_display = _fit_text(title, label_w)

    gradient = _RECOVERY_GRADIENT if is_recovery_pass else _OVERALL_GRADIENT
    bar = _build_bar(
        ratio,
        bar_w,
        gradient,
        solid_color=_DONE_COLOR if (done_all and failed == 0) else None,
    )

    line.append(prefix_icon, style=prefix_style)
    line.append(title_display, style="bold #00e5ff" if is_recovery_pass else "bold #ff9e2c")
    line.append(" ")
    line.append_text(bar)
    line.append(" ")
    _append_fitted(line, tail_str, "bold white", max_w)
    return line


class _LiveViewRenderable:
    """Thin renderable wrapper queried by Rich Live on every refresh tick."""

    def __init__(self, display: DownloadDisplay) -> None:
        self._display = display

    def __rich__(self) -> RenderableType:
        return self._display.render()


class DownloadDisplay:
    """Thread-safe Rich Live display keeping every progress bar strictly on one line."""

    def __init__(
        self,
        console: Console | None = None,
        *,
        total_items: int = 1,
        collection_title: str = "Downloading",
        quiet: bool = False,
        verbose: bool = False,
        max_active_rows: int = 12,
    ) -> None:
        self.console = console or Console()
        self.total_items = max(1, total_items)
        self.collection_title = collection_title
        self.quiet = quiet
        self.verbose = verbose
        self.max_active_rows = max(1, max_active_rows)
        self.is_single = total_items <= 1
        self._use_live = self.console.is_terminal and not quiet

        self._lock = threading.Lock()
        self._tasks: dict[str, TaskState] = {}
        self._succeeded = 0
        self._skipped = 0
        self._failed = 0
        self._recovered = 0
        self._done_ids: set[str] = set()
        self._skipped_ids: set[str] = set()
        self._failed_ids: set[str] = set()
        self._is_recovery_pass = False
        self._frame = 0
        self._live: Live | None = None
        self._started_at = time.monotonic()

        # Overhauled non-rename playlist progress state
        self._playlist_view_active = False
        self._preparing_playlist = False
        self._playlist_rendered_kitty = False
        self._playlist_artwork_url: str | None = None
        self._failed_titles: list[str] = []
        self._kitty_img_cols = 12
        self._kitty_img_rows = 6
        self._kitty_top_row = 1
        self._kitty_cursor_row = 1
        self._kitty_title_text = ""
        self._kitty_last_title_col_0: int | None = None

    @property
    def playlist_view_active(self) -> bool:
        return self._playlist_view_active

    @property
    def playlist_rendered_kitty(self) -> bool:
        return self._playlist_rendered_kitty

    def __enter__(self) -> DownloadDisplay:
        if self._use_live:
            self._live = Live(
                _LiveViewRenderable(self),
                console=self.console,
                refresh_per_second=12,
                transient=True,
                vertical_overflow="crop",
            )
            self._live.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._playlist_rendered_kitty:
            with self._lock:
                self._update_kitty_ratio_locked()
                try:
                    sys.stdout.write("\x1b[0m")
                    sys.stdout.flush()
                except OSError:
                    pass
            return

        if self._live is not None:
            try:
                self._live.stop()
            finally:
                self._live = None

        if self._playlist_view_active and not self.quiet:
            with self._lock:
                downloaded, left, total = self._playlist_counts_locked()
                failed_titles = list(self._failed_titles)
                title = self.collection_title
            self.console.print(
                render_playlist_progress_group(
                    title,
                    downloaded,
                    left,
                    total,
                    failed_titles,
                    width=self.console.width or 80,
                )
            )

    @property
    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._started_at)

    def _playlist_counts_locked(self) -> tuple[int, int, int]:
        downloaded = self._succeeded + self._skipped
        total = max(self.total_items, downloaded + self._failed)
        left = max(0, total - downloaded - self._failed)
        return downloaded, left, total

    def _draw_kitty_header_locked(self, *, force_title: bool = True) -> None:
        term_w = (self.console.width or shutil.get_terminal_size((80, 24)).columns) or 80
        downloaded, left, total = self._playlist_counts_locked()
        fmt_title, _ratio_plain, title_col_0, ratio_col_0, title_row_off, ratio_row_off = compute_playlist_block_layout(
            self._kitty_title_text or self.collection_title,
            downloaded,
            left,
            img_cols=self._kitty_img_cols,
            img_rows=self._kitty_img_rows,
            term_width=term_w,
        )
        self._kitty_title_text = fmt_title
        title_row = self._kitty_top_row + title_row_off
        ratio_row = self._kitty_top_row + ratio_row_off
        text_col_1 = self._kitty_img_cols + 4

        out: list[str] = []
        if title_row >= 1 and (force_title or title_col_0 != self._kitty_last_title_col_0):
            out.append(f"\x1b[{title_row};{text_col_1}H\x1b[K\x1b[{title_row};{title_col_0 + 1}H\x1b[1;97m{fmt_title}\x1b[0m")
            self._kitty_last_title_col_0 = title_col_0
        if ratio_row >= 1:
            dl_sgr = _hex_to_ansi_fg(downloaded_ratio_color(downloaded, total), bold=True)
            left_sgr = _hex_to_ansi_fg(_DONE_COLOR, bold=True)
            out.append(
                f"\x1b[{ratio_row};{text_col_1}H\x1b[K\x1b[{ratio_row};{ratio_col_0 + 1}H"
                f"{dl_sgr}{downloaded}\x1b[2;37m / \x1b[0m{left_sgr}{left}\x1b[0m"
            )
        out.append(f"\x1b[{self._kitty_cursor_row};1H")
        try:
            sys.stdout.write("".join(out))
            sys.stdout.flush()
        except OSError:
            pass

    def _update_kitty_ratio_locked(self) -> None:
        if not self._playlist_rendered_kitty:
            return
        self._draw_kitty_header_locked(force_title=False)

    def _print_kitty_line_below_locked(self, content: str) -> None:
        term_h = (self.console.height or shutil.get_terminal_size((80, 24)).lines) or 24
        row = min(term_h, self._kitty_cursor_row)
        try:
            sys.stdout.write(f"\x1b[{row};1H\x1b[K{content}\r\n")
            sys.stdout.flush()
        except OSError:
            return
        if row >= term_h:
            self._kitty_top_row -= 1
            self._kitty_cursor_row = term_h
            self._kitty_last_title_col_0 = None  # scrolled up -> redraw title at new row
        else:
            self._kitty_cursor_row = row + 1

    def start_playlist_view(
        self,
        title: str,
        total: int,
        *,
        artwork_url: str | None = None,
        kitty_artwork: bool = True,
    ) -> bool:
        """Activate the minimal playlist download view (artwork + bold title + lerped ratio).

        Uses direct zero-flicker ``kitten icat`` placement + in-place ANSI updates
        when running in Kitty with artwork available; otherwise renders cleanly
        inside ``Rich Live`` without cover art.
        """
        with self._lock:
            self.collection_title = title
            self.total_items = max(1, total)
            self.is_single = False
            self._playlist_artwork_url = artwork_url
            self._failed_titles = []
            self._kitty_title_text = ""
            self._kitty_last_title_col_0 = None
            if self.quiet:
                return False

        if not kitty_artwork or not self.console.is_terminal or not artwork_url:
            with self._lock:
                self._playlist_view_active = True
            return False

        with self._lock:
            self._preparing_playlist = True

        try:
            from fscdl.artwork import (
                DEFAULT_ARTWORK_COLS,
                DEFAULT_ARTWORK_ROWS,
                _query_cursor_position,
                download_artwork_temp,
                find_icat_command,
                is_kitty_terminal,
            )

            if not is_kitty_terminal():
                return False
            icat_cmd = find_icat_command()
            if not icat_cmd:
                return False

            # Download cover art BEFORE tearing down Live so startup looks crisp & instant.
            with tempfile.TemporaryDirectory(prefix="fscdl-pl-art-") as tmpdir:
                img_file = download_artwork_temp(artwork_url, Path(tmpdir))
                if img_file is None or not img_file.exists():
                    return False

                # Stop Live cleanly so it never overwrites the Kitty image region.
                if self._live is not None:
                    try:
                        self._live.stop()
                    finally:
                        self._live = None

                img_cols = DEFAULT_ARTWORK_COLS
                img_rows = DEFAULT_ARTWORK_ROWS
                sys.stdout.write("\n" * img_rows + f"\x1b[{img_rows}A\r")
                sys.stdout.flush()

                cursor = _query_cursor_position()
                if cursor is None:
                    # Without DSR cursor position, restart Live so updates still work cleanly.
                    with self._lock:
                        self._preparing_playlist = False
                        self._playlist_view_active = True
                    if self._use_live:
                        self._live = Live(
                            _LiveViewRenderable(self),
                            console=self.console,
                            refresh_per_second=12,
                            transient=True,
                            vertical_overflow="crop",
                        )
                        self._live.start()
                    return False

                cur_row_1based, _ = cursor
                term_h = (self.console.height or shutil.get_terminal_size((80, 24)).lines) or 24
                if cur_row_1based + img_rows > term_h:
                    overflow = (cur_row_1based + img_rows) - term_h
                    sys.stdout.write(f"\x1b[{term_h};1H" + ("\n" * overflow))
                    sys.stdout.flush()
                    cur_row_1based = max(1, cur_row_1based - overflow)
                top_row_0based = max(0, cur_row_1based - 1)
                cmd = [
                    *icat_cmd,
                    "--transfer-mode=stream",
                    "--stdin=no",
                    "--align=left",
                    "--scale-up",
                    f"--place={img_cols}x{img_rows}@0x{top_row_0based}",
                    str(img_file),
                ]
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=6,
                )
                if proc.returncode != 0:
                    with self._lock:
                        self._preparing_playlist = False
                        self._playlist_view_active = True
                    if self._use_live:
                        self._live = Live(
                            _LiveViewRenderable(self),
                            console=self.console,
                            refresh_per_second=12,
                            transient=True,
                            vertical_overflow="crop",
                        )
                        self._live.start()
                    return False

                with self._lock:
                    self._preparing_playlist = False
                    self._playlist_view_active = True
                    self._playlist_rendered_kitty = True
                    self._kitty_img_cols = img_cols
                    self._kitty_img_rows = img_rows
                    self._kitty_top_row = cur_row_1based
                    self._kitty_cursor_row = min(term_h, cur_row_1based + img_rows)
                    self._draw_kitty_header_locked(force_title=True)
                return True
        except Exception:
            return False
        finally:
            with self._lock:
                self._preparing_playlist = False
                self._playlist_view_active = True

    def set_total(self, total: int, title: str | None = None) -> None:
        with self._lock:
            self.total_items = max(1, total)
            self.is_single = self.total_items <= 1
            if title:
                self.collection_title = title
            if self._playlist_rendered_kitty:
                self._update_kitty_ratio_locked()

    def set_recovery_pass(self, active: bool) -> None:
        with self._lock:
            self._is_recovery_pass = active
            pl_active = self._playlist_view_active
        if active and not self.quiet and not pl_active:
            self.print_event("cyan", "↻", "Starting recovery pass for failed tracks…")

    def register_task(self, task_id: str, title: str, *, is_recovery: bool = False) -> None:
        with self._lock:
            self._tasks[task_id] = TaskState(
                task_id=task_id,
                title=title,
                phase="recovering" if is_recovery else "extracting",
                is_recovery=is_recovery,
            )

    def clear_task(self, task_id: str) -> None:
        """Remove a temporary task (like initial URL probing) without touching counters."""
        with self._lock:
            self._tasks.pop(task_id, None)

    def update_task(
        self,
        task_id: str,
        *,
        title: str | None = None,
        phase: TaskPhase | None = None,
        downloaded: int | None = None,
        total: int | None = None,
        speed: float | None = None,
        eta: float | None = None,
        attempt: int | None = None,
        strategy: str | None = None,
        status_note: str | None = None,
    ) -> None:
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None:
                state = TaskState(task_id=task_id, title=title or task_id)
                self._tasks[task_id] = state
            if title is not None:
                state.title = title
            if phase is not None:
                state.phase = phase
            if downloaded is not None:
                state.downloaded = downloaded
            if total is not None and total > 0:
                state.total = total
            if speed is not None:
                state.speed = speed
            if eta is not None:
                state.eta = eta
            if attempt is not None:
                state.attempt = attempt
            if strategy is not None:
                state.strategy = strategy
            if status_note is not None:
                state.status_note = status_note
            state.updated_at = time.monotonic()

    def finish_task(
        self,
        task_id: str,
        status: Literal["done", "skipped", "failed", "deferred"],
        *,
        title: str | None = None,
        detail: str = "",
        recovered: bool = False,
    ) -> None:
        with self._lock:
            state = self._tasks.pop(task_id, None)
            display_title = title or (state.title if state else task_id)
            already_counted = (
                task_id in self._done_ids
                or task_id in self._skipped_ids
                or task_id in self._failed_ids
            )
            if status == "done":
                if not already_counted:
                    self._done_ids.add(task_id)
                    self._succeeded += 1
                    if recovered:
                        self._recovered += 1
            elif status == "skipped":
                if not already_counted:
                    self._skipped_ids.add(task_id)
                    self._skipped += 1
            elif status == "failed":
                if not already_counted:
                    self._failed_ids.add(task_id)
                    self._failed += 1
                    if self._playlist_view_active:
                        clean_song = strip_bracketed_numbers(display_title).strip() or display_title
                        self._failed_titles.append(clean_song)
                        if self._playlist_rendered_kitty:
                            term_w = (self.console.width or shutil.get_terminal_size((80, 24)).columns) or 80
                            fitted_song = _fit_text(clean_song, max(6, term_w - 4))
                            fail_ansi = f"{_hex_to_ansi_fg(_FAIL_COLOR, bold=True)}{_ICON_XMARK}\x1b[0m \x1b[1;97m{fitted_song}\x1b[0m"
                            self._print_kitty_line_below_locked(fail_ansi)
                            self._update_kitty_ratio_locked()
            if self._playlist_rendered_kitty and status in ("done", "skipped") and not already_counted:
                self._update_kitty_ratio_locked()
            pl_active = self._playlist_view_active

        if self.quiet or pl_active or (already_counted and status in ("done", "skipped", "failed")):
            return

        if not self.is_single:
            target = self._live.console if self._live is not None else self.console
            if status == "done":
                extra = " [dim](recovered)[/dim]" if recovered else (f" [dim]({detail})[/dim]" if detail else "")
                target.print(
                    f"{display_title}{extra} [bold {_DONE_COLOR}]{_ICON_CHECK}[/]",
                    no_wrap=True,
                    overflow="ellipsis",
                )
            elif status == "skipped":
                if self.verbose:
                    self.print_event(_SKIP_COLOR, "↷", f"{display_title} [dim](already exists)[/dim]")
            elif status == "failed":
                msg = f" [dim]— {detail}[/dim]" if detail else ""
                target.print(
                    f"{display_title}{msg} [bold {_FAIL_COLOR}]{_ICON_XMARK}[/]",
                    no_wrap=True,
                    overflow="ellipsis",
                )
            elif status == "deferred" and self.verbose:
                msg = f" [dim]— {detail}[/dim]" if detail else ""
                self.print_event(_RETRY_COLOR, "↻", f"{display_title} [dim](queued for recovery)[/dim]{msg}")

    def print_event(self, color: str, icon: str, message: str) -> None:
        """Print a single status line cleanly above the Live region (or normally if non-TTY)."""
        with self._lock:
            if self._playlist_rendered_kitty:
                plain_msg = re.sub(r"\[/?[^\]]+\]", "", message)
                self._print_kitty_line_below_locked(f"\x1b[1m{icon}\x1b[0m {plain_msg}")
                self._update_kitty_ratio_locked()
                return
        line = f"[bold {color}]{icon}[/] {message}"
        target = self._live.console if self._live is not None else self.console
        target.print(line, no_wrap=True, overflow="ellipsis")

    def warn(self, message: str) -> None:
        if not self.quiet and not self._playlist_view_active:
            self.print_event(_RETRY_COLOR, "!", message)

    def render(self) -> RenderableType:
        """Render the current Live frame (strictly single-line rows)."""
        width = self.console.width or 80
        with self._lock:
            self._frame += 1
            frame = self._frame
            active = list(self._tasks.values())
            succeeded = self._succeeded
            skipped = self._skipped
            failed = self._failed
            total = self.total_items
            is_single = self.is_single
            is_recovery = self._is_recovery_pass
            collection_title = self.collection_title
            pl_active = self._playlist_view_active
            preparing_pl = self._preparing_playlist
            failed_titles = list(self._failed_titles)

        if preparing_pl:
            spinner = _SPINNER_FRAMES[frame % len(_SPINNER_FRAMES)]
            return Text(f"{spinner} Loading playlist…", style="bold #ff7722", no_wrap=True, overflow="crop")

        if pl_active:
            downloaded = succeeded + skipped
            eff_total = max(total, downloaded + failed)
            left = max(0, eff_total - downloaded - failed)
            return render_playlist_progress_group(
                collection_title,
                downloaded,
                left,
                eff_total,
                failed_titles,
                width=width,
            )

        if is_single:
            if active:
                return render_single_line_task(active[0], width, frame)
            placeholder = TaskState(
                task_id="single",
                title=collection_title,
                phase="done" if succeeded else ("skipped" if skipped else "extracting"),
            )
            return render_single_line_task(placeholder, width, frame)

        # Multi-track / playlist mode: 1 overall bar + compact single-line worker rows
        completed = succeeded + skipped + failed
        agg_speed = sum(t.speed for t in active if t.speed and t.phase in ("downloading", "recovering"))
        lines: list[RenderableType] = [
            render_overall_line(
                collection_title,
                completed=completed,
                total=total,
                succeeded=succeeded,
                skipped=skipped,
                failed=failed,
                aggregate_speed=agg_speed,
                width=width,
                frame_idx=frame,
                is_recovery_pass=is_recovery,
            )
        ]

        # Prioritize actively downloading/postprocessing rows first
        active.sort(key=lambda t: (t.phase == "queued", t.updated_at))
        term_h = self.console.height or 24
        visible_rows = max(2, min(self.max_active_rows, term_h - 4))
        for state in active[:visible_rows]:
            lines.append(render_single_line_task(state, width, frame))
        hidden = len(active) - visible_rows
        if hidden > 0:
            lines.append(Text(f"  … +{hidden} more downloading in parallel", style="dim", no_wrap=True, overflow="crop"))

        return Group(*lines)


def print_summary(
    console: Console,
    *,
    succeeded: int,
    skipped: int,
    failed: int,
    recovered: int,
    elapsed: float,
    output_dir: str,
    failed_items: list[tuple[str, str]] | None = None,
    quiet: bool = False,
) -> None:
    """Print a crisp final summary line (plus failure details if any)."""
    if quiet and failed == 0:
        return

    parts: list[str] = []
    if succeeded:
        extra = f" ({recovered} recovered)" if recovered else ""
        parts.append(f"[bold {_DONE_COLOR}]{succeeded} downloaded{extra}[/]")
    if skipped:
        parts.append(f"[bold {_SKIP_COLOR}]{skipped} skipped[/]")
    if failed:
        parts.append(f"[bold {_FAIL_COLOR}]{failed} failed[/]")
    if not parts:
        parts.append("[dim]nothing to download[/dim]")

    timing = format_duration(elapsed)
    icon = f"[bold {_DONE_COLOR}]{_ICON_CHECK}[/]" if failed == 0 else f"[bold {_RETRY_COLOR}]![/]"
    summary = f"{icon} " + " · ".join(parts) + f" [dim]in {timing} → {output_dir}[/dim]"
    console.print(summary)

    if failed_items:
        table = Table(
            title="Failed Tracks",
            title_style=f"bold {_FAIL_COLOR}",
            border_style="red",
            expand=False,
            show_header=True,
            header_style="bold white",
        )
        table.add_column("Track", style="white", overflow="ellipsis", max_width=45)
        table.add_column("Reason", style="dim", overflow="ellipsis", max_width=65)
        for name, reason in failed_items[:25]:
            table.add_row(name, reason)
        if len(failed_items) > 25:
            table.add_row(f"… and {len(failed_items) - 25} more", "re-run with --failed-file to capture all")
        console.print(table)


def print_config_table(console: Console, cfg_dict: dict, cfg_path: str) -> None:
    """Display fscdl configuration in a clean Rich table."""
    table = Table(
        title=f"[bold #ff7722]fscdl config[/] [dim]({cfg_path})[/dim]",
        border_style="#ff7722",
        show_header=True,
        header_style="bold #ffd54f",
        expand=False,
    )
    table.add_column("Setting", style="cyan", no_wrap=True)
    table.add_column("Value", style="white")

    for key, value in cfg_dict.items():
        if key == "auth_token":
            from fscdl.utils import mask_secret

            rendered = f"[dim]{mask_secret(value)}[/dim]" if not value else f"[bold #ffd54f]{mask_secret(value)}[/]"
        elif key == "concurrency" and value == 0:
            rendered = "[bold #00e676]all[/] [dim](up to 64 parallel)[/dim]"
        elif value is None:
            rendered = "[dim]not set[/dim]"
        elif isinstance(value, bool):
            rendered = f"[bold {_DONE_COLOR}]true[/]" if value else "[dim]false[/dim]"
        else:
            rendered = str(value)
        table.add_row(key, rendered)

    console.print(table)


def print_info_panel(console: Console, info: dict) -> None:
    """Display extracted track/playlist metadata cleanly."""
    is_playlist = info.get("_type") in ("playlist", "multi_video") or "entries" in info
    title = info.get("title") or "Unknown"
    uploader = info.get("uploader") or info.get("channel") or "Unknown"
    lines = [
        f"[bold #ff9e2c]Title:[/]    {title}",
        f"[bold #ff9e2c]Uploader:[/] {uploader}",
    ]
    if is_playlist:
        entries = list(info.get("entries") or [])
        count = info.get("playlist_count") or len(entries)
        lines.append(f"[bold #ff9e2c]Type:[/]     Playlist / Collection ({count} tracks)")
    else:
        lines.append("[bold #ff9e2c]Type:[/]     Single Track")
        if info.get("duration"):
            lines.append(f"[bold #ff9e2c]Duration:[/] {format_duration(info.get('duration'))}")
        if info.get("ext"):
            lines.append(f"[bold #ff9e2c]Format:[/]   {info.get('ext')}")
    if info.get("webpage_url"):
        lines.append(f"[bold #ff9e2c]URL:[/]      [dim]{info.get('webpage_url')}[/dim]")

    panel = Panel(
        "\n".join(lines),
        title="[bold #ff7722]fscdl info[/]",
        border_style="#ff7722",
        expand=False,
    )
    console.print(panel)
