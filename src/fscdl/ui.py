"""Rich Live single-line colorful progress UI for fscdl."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Literal

from rich.bar import Bar
from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from fscdl.utils import format_bytes, format_duration, format_eta, format_speed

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

# Smooth braille spinner frames
_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Signature fscdl palette for Rich's full-height block Bar ('█' + 1/8-cell edges on solid grey23 track)
_DOWNLOAD_COLOR = "rgb(249,38,114)"
_OVERALL_COLOR = "#00d7ff"
_POST_COLOR = "#d580ff"
_RECOVERY_COLOR = "#00e5ff"
_RETRY_COLOR = "#ffb300"
_DONE_COLOR = "#00e676"
_SKIP_COLOR = "#4fc3f7"
_FAIL_COLOR = "#ff5252"
_TRACK_EMPTY_COLOR = "grey23"

_BAR_CONSOLE = Console(force_terminal=True, color_system="truecolor", width=120)


def _build_bar(
    ratio: float,
    width: int,
    *,
    complete_style: str,
    finished_style: str | None = None,
    pulse: bool = False,
    pulse_style: str | None = None,
    finished: bool = False,
    animation_time: float | None = None,
) -> Text:
    """Render Rich's full-height thick ``rich.bar.Bar`` onto a single Text line."""
    width = max(4, width)
    ratio = max(0.0, min(1.0, ratio))

    if pulse:
        # Smooth sliding full-height block window for indeterminate states
        t = (animation_time if animation_time is not None else time.monotonic()) * 0.9
        phase = abs((t % 2.0) - 1.0)  # triangle wave 0 -> 1 -> 0
        span = 28.0
        begin = phase * (100.0 - span)
        end = begin + span
        bar_color = pulse_style or complete_style
    elif finished:
        begin, end = 0.0, 100.0
        bar_color = finished_style or _DONE_COLOR
    else:
        begin, end = 0.0, ratio * 100.0
        bar_color = complete_style

    rich_bar = Bar(
        size=100.0,
        begin=begin,
        end=end,
        width=width,
        color=bar_color,
        bgcolor=_TRACK_EMPTY_COLOR,
    )
    bar = Text(no_wrap=True, overflow="ignore")
    opts = _BAR_CONSOLE.options.update_width(width)
    for seg in rich_bar.__rich_console__(_BAR_CONSOLE, opts):
        if seg.text and seg.text != "\n":
            bar.append(seg.text, style=seg.style)
    if cell_len(bar.plain) > width:
        bar = Text(set_cell_size(bar.plain, width), style=bar_color, no_wrap=True, overflow="ignore")
    return bar


def _fit_text(value: str, width: int) -> str:
    """Clamp or right-pad a string to an exact terminal cell width with ellipsis."""
    if width <= 0:
        return ""
    cleaned = value.replace("\n", " ").replace("\r", " ").replace("\t", " ").strip()
    if cell_len(cleaned) <= width:
        return set_cell_size(cleaned, width)
    if width == 1:
        return "…"
    truncated = set_cell_size(cleaned, width - 1)
    # Trim trailing space before ellipsis if present
    while truncated and cell_len(truncated) > width - 1:
        truncated = truncated[:-1]
    return set_cell_size(truncated.rstrip() + "…", width)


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
        icon, icon_style = "✓", f"bold {_DONE_COLOR}"
    elif state.phase == "skipped":
        icon, icon_style = "↷", f"bold {_SKIP_COLOR}"
    elif state.phase == "failed":
        icon, icon_style = "✗", f"bold {_FAIL_COLOR}"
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
        bar_w = 40
    elif max_w >= 80:
        bar_w = min(40, max(24, remaining // 2 + 6))
    elif max_w >= 55:
        bar_w = min(28, max(16, remaining // 2))
    else:
        bar_w = min(16, max(8, remaining // 2))

    # Ensure title always keeps at least a readable slice on narrow terminals
    bar_w = min(bar_w, max(6, remaining - 8))
    title_w = max(4, remaining - bar_w)

    title_display = _fit_text(state.title, title_w)

    # 5) Render Rich's built-in ProgressBar
    now = time.monotonic()
    is_pulse = state.phase in ("extracting", "postprocessing", "retrying", "queued") or (
        state.phase in ("downloading", "recovering") and not state.total
    )

    if state.phase == "done":
        bar = _build_bar(1.0, bar_w, complete_style=_DONE_COLOR, finished_style=_DONE_COLOR, finished=True)
        tail_style = f"bold {_DONE_COLOR}"
    elif state.phase == "skipped":
        bar = _build_bar(1.0, bar_w, complete_style=_SKIP_COLOR, finished_style=_SKIP_COLOR, finished=True)
        tail_style = _SKIP_COLOR
    elif state.phase == "failed":
        bar = _build_bar(state.ratio, bar_w, complete_style=_FAIL_COLOR, finished_style=_FAIL_COLOR)
        tail_style = f"bold {_FAIL_COLOR}"
    elif state.phase == "postprocessing":
        bar = _build_bar(1.0, bar_w, complete_style=_POST_COLOR, pulse=True, pulse_style=_POST_COLOR, animation_time=now)
        tail_style = "bold #d580ff"
    elif state.phase == "retrying":
        bar = _build_bar(state.ratio, bar_w, complete_style=_RETRY_COLOR, pulse=True, pulse_style=_RETRY_COLOR, animation_time=now)
        tail_style = f"bold {_RETRY_COLOR}"
    elif state.phase == "recovering" or state.is_recovery:
        bar = _build_bar(state.ratio, bar_w, complete_style=_RECOVERY_COLOR, pulse=is_pulse, pulse_style=_RECOVERY_COLOR, animation_time=now)
        tail_style = "bold #00e5ff"
    else:
        bar = _build_bar(state.ratio, bar_w, complete_style=_DOWNLOAD_COLOR, pulse=is_pulse, pulse_style="#ff9e2c", animation_time=now)
        tail_style = "bold white"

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
        stats_parts.append(f"✓{succeeded}")
        if skipped:
            stats_parts.append(f"↷{skipped}")
        if failed:
            stats_parts.append(f"✗{failed}")
    if max_w >= 80 and aggregate_speed > 0 and not done_all:
        stats_parts.append(format_speed(aggregate_speed))

    tail_str = " ".join(stats_parts)
    prefix_icon = "✓ " if done_all else f"{spinner} "
    prefix_style = f"bold {_DONE_COLOR}" if done_all else ("bold #00e5ff" if is_recovery_pass else "bold #ff7722")
    fixed = cell_len(prefix_icon) + 1 + 1 + cell_len(tail_str)
    remaining = max(8, max_w - fixed)
    if max_w >= 110:
        bar_w = 40
    elif max_w >= 80:
        bar_w = min(40, max(24, remaining // 2 + 4))
    else:
        bar_w = min(24, max(8, remaining // 2))
    bar_w = min(bar_w, max(6, remaining - 6))
    label_w = max(4, remaining - bar_w)

    title = f"[recovery] {label}" if is_recovery_pass else label
    title_display = _fit_text(title, label_w)

    bar_color = _RECOVERY_COLOR if is_recovery_pass else _OVERALL_COLOR
    bar = _build_bar(
        ratio,
        bar_w,
        complete_style=bar_color,
        finished_style=_DONE_COLOR if (done_all and failed == 0) else bar_color,
        finished=done_all,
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
        self._is_recovery_pass = False
        self._frame = 0
        self._live: Live | None = None
        self._started_at = time.monotonic()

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
        if self._live is not None:
            try:
                self._live.stop()
            finally:
                self._live = None

    @property
    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._started_at)

    def set_total(self, total: int, title: str | None = None) -> None:
        with self._lock:
            self.total_items = max(1, total)
            self.is_single = self.total_items <= 1
            if title:
                self.collection_title = title

    def set_recovery_pass(self, active: bool) -> None:
        with self._lock:
            self._is_recovery_pass = active
        if active and not self.quiet:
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
            if status == "done":
                self._succeeded += 1
                if recovered:
                    self._recovered += 1
            elif status == "skipped":
                self._skipped += 1
            elif status == "failed":
                self._failed += 1
            # "deferred" means failed in pass 1, queued for recovery pass — don't increment final counters yet.

        if self.quiet:
            return

        if not self.is_single:
            if status == "done":
                tag = "recovered" if recovered else (detail or "done")
                self.print_event(_DONE_COLOR, "✓", f"{display_title} [dim]({tag})[/dim]")
            elif status == "skipped":
                if self.verbose:
                    self.print_event(_SKIP_COLOR, "↷", f"{display_title} [dim](already exists)[/dim]")
            elif status == "failed":
                msg = f" [dim]— {detail}[/dim]" if detail else ""
                self.print_event(_FAIL_COLOR, "✗", f"{display_title}{msg}")
            elif status == "deferred" and self.verbose:
                msg = f" [dim]— {detail}[/dim]" if detail else ""
                self.print_event(_RETRY_COLOR, "↻", f"{display_title} [dim](queued for recovery)[/dim]{msg}")

    def print_event(self, color: str, icon: str, message: str) -> None:
        """Print a single status line cleanly above the Live region (or normally if non-TTY)."""
        line = f"[bold {color}]{icon}[/] {message}"
        target = self._live.console if self._live is not None else self.console
        target.print(line, no_wrap=True, overflow="ellipsis")

    def warn(self, message: str) -> None:
        if not self.quiet:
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
    icon = f"[bold {_DONE_COLOR}]✓[/]" if failed == 0 else f"[bold {_RETRY_COLOR}]![/]"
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
        if key == "concurrency" and value == 0:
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
