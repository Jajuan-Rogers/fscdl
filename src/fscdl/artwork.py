"""Kitty terminal artwork display with cleanly aligned Artist & Title text."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from rich.cells import set_cell_size
from rich.console import Console

from fscdl.utils import format_duration, strip_bracketed_numbers

# Compact square album art in terminal cells (~1:2 cell aspect ratio -> 12x6 is square)
DEFAULT_ARTWORK_COLS = 12
DEFAULT_ARTWORK_ROWS = 6

_CPR_RE = re.compile(r"\x1b\[(\d+);(\d+)R")


def is_kitty_terminal() -> bool:
    """Return True if the current stdout appears to be a Kitty terminal."""
    if not sys.stdout.isatty():
        return False
    if os.environ.get("KITTY_WINDOW_ID"):
        return True
    term = os.environ.get("TERM", "").lower()
    term_prog = os.environ.get("TERM_PROGRAM", "").lower()
    return "kitty" in term or term_prog == "kitty"


def find_icat_command() -> list[str] | None:
    """Locate the ``kitten icat`` command (or ``kitty +kitten icat`` fallback)."""
    if shutil.which("kitten"):
        return ["kitten", "icat"]
    if shutil.which("kitty"):
        return ["kitty", "+kitten", "icat"]
    return None


def extract_artwork_url(info: dict[str, Any] | None) -> str | None:
    """Extract the best thumbnail URL from a yt-dlp info dictionary."""
    if not info:
        return None
    direct = info.get("thumbnail")
    if isinstance(direct, str) and direct.startswith(("http://", "https://")):
        return direct
    thumbnails = info.get("thumbnails")
    if isinstance(thumbnails, list):
        best_url: str | None = None
        best_score = -1
        for thumb in thumbnails:
            if not isinstance(thumb, dict):
                continue
            url = thumb.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            w = int(thumb.get("width") or 0)
            h = int(thumb.get("height") or 0)
            pref = int(thumb.get("preference") or 0)
            # Prefer moderate/crisp artwork (>= 300px) without pulling gigantic raw images unnecessarily
            score = (pref * 10_000) + min(w * h, 1000 * 1000)
            if score >= best_score:
                best_score = score
                best_url = url
        return best_url
    return None


def _guess_image_ext(url: str, content_type: str = "") -> str:
    low_ct = content_type.lower()
    if "png" in low_ct:
        return ".png"
    if "webp" in low_ct:
        return ".webp"
    if "gif" in low_ct:
        return ".gif"
    low_url = url.lower().split("?", 1)[0]
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        if low_url.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def download_artwork_temp(url: str, dest_dir: Path, timeout: float = 4.0) -> Path | None:
    """Download artwork into a temporary directory (never raising on failure)."""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (fscdl)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = resp.read(5 * 1024 * 1024)  # cap at 5 MB
            if not data:
                return None
            ext = _guess_image_ext(url, resp.headers.get("Content-Type", ""))
            out_path = dest_dir / f"artwork{ext}"
            out_path.write_bytes(data)
            return out_path
    except Exception:
        return None


def _query_cursor_position(timeout: float = 0.15) -> tuple[int, int] | None:
    """Query the terminal cursor's 1-indexed ``(row, col)`` via DSR ``\\x1b[6n``.

    Returns ``None`` on Windows or if the terminal does not respond cleanly.
    """
    if sys.platform == "win32" or not sys.stdin.isatty() or not sys.stdout.isatty():
        return None
    try:
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            sys.stdout.write("\x1b[6n")
            sys.stdout.flush()

            buf = ""
            while len(buf) < 32:
                ready, _, _ = select.select([fd], [], [], timeout)
                if not ready:
                    return None
                chunk = os.read(fd, 16).decode("ascii", errors="ignore")
                if not chunk:
                    return None
                buf += chunk
                match = _CPR_RE.search(buf)
                if match:
                    return int(match.group(1)), int(match.group(2))
            return None
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    except Exception:
        return None


def _build_side_lines(
    title: str,
    artist: str,
    subtitle: str,
    max_text_cols: int,
) -> list[tuple[str, str]]:
    """Build styled ``(text, ansi_sgr)`` lines to place beside the artwork."""
    clean_title = strip_bracketed_numbers(title or "Unknown Title").strip()
    clean_artist = (artist or "").strip()
    clean_sub = (subtitle or "").strip()

    def _fit(s: str) -> str:
        if max_text_cols <= 4:
            return s[:max_text_cols]
        return set_cell_size(s, max_text_cols).rstrip()

    lines: list[tuple[str, str]] = [
        (_fit(clean_title), "\x1b[1;97m"),  # bold bright white
    ]
    if clean_artist:
        # SoundCloud warm amber (#ff9e2c)
        lines.append((_fit(clean_artist), "\x1b[1;38;2;255;158;44m"))
    if clean_sub:
        lines.append((_fit(clean_sub), "\x1b[2;37m"))
    return lines


def display_kitty_artwork(
    *,
    title: str,
    artist: str,
    artwork_url: str | None = None,
    artwork_path: Path | None = None,
    duration: float | int | None = None,
    fmt: str | None = None,
    extra_label: str | None = None,
    console: Console | None = None,
    img_cols: int = DEFAULT_ARTWORK_COLS,
    img_rows: int = DEFAULT_ARTWORK_ROWS,
) -> bool:
    """Display compact track artwork via ``kitten icat`` with Artist & Title beside it.

    Returns ``True`` if rendered successfully in Kitty, ``False`` otherwise.
    Never raises so a display issue can never affect a completed download.
    """
    try:
        if not is_kitty_terminal():
            return False
        icat_cmd = find_icat_command()
        if not icat_cmd:
            return False
        if artwork_path is None and not artwork_url:
            return False

        sub_parts: list[str] = []
        if fmt:
            sub_parts.append(fmt.upper().lstrip("."))
        if duration:
            sub_parts.append(format_duration(duration))
        if extra_label:
            sub_parts.append(extra_label)
        subtitle = " · ".join(sub_parts)

        with tempfile.TemporaryDirectory(prefix="fscdl-art-") as tmpdir:
            img_file = artwork_path
            if img_file is None and artwork_url:
                img_file = download_artwork_temp(artwork_url, Path(tmpdir))
            if img_file is None or not img_file.exists():
                return False

            term_w = (console.width if console else shutil.get_terminal_size((80, 24)).columns) or 80
            text_col_1based = img_cols + 3
            max_text_cols = max(12, term_w - text_col_1based - 1)
            side_lines = _build_side_lines(title, artist, subtitle, max_text_cols)

            # Reserve vertical space so Kitty scrolls naturally at the bottom of the screen.
            sys.stdout.write("\n" * img_rows)
            sys.stdout.write(f"\x1b[{img_rows}A\r")
            sys.stdout.flush()

            cursor = _query_cursor_position()
            if cursor is not None:
                cur_row_1based, _ = cursor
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
                    # Cleanly restore cursor below reserved space and bail out.
                    sys.stdout.write(f"\x1b[{cur_row_1based + img_rows};1H")
                    sys.stdout.flush()
                    return False

                # Vertically center the Title / Artist / metadata right beside the artwork.
                start_offset = max(0, (img_rows - len(side_lines)) // 2)
                for idx, (text, sgr) in enumerate(side_lines):
                    row = cur_row_1based + start_offset + idx
                    sys.stdout.write(f"\x1b[{row};{text_col_1based}H{sgr}{text}\x1b[0m")

                # Move cursor cleanly below the artwork block.
                end_row = cur_row_1based + img_rows
                sys.stdout.write(f"\x1b[{end_row};1H\n")
                sys.stdout.flush()
                return True

            # Fallback if DSR cursor query is unavailable: print small image, then Rich text below.
            cmd = [
                *icat_cmd,
                "--transfer-mode=stream",
                "--stdin=no",
                "--align=left",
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
                return False
            out_console = console or Console()
            out_console.print(f"[bold white]{strip_bracketed_numbers(title)}[/]")
            if artist:
                out_console.print(f"[bold #ff9e2c]{artist}[/]")
            if subtitle:
                out_console.print(f"[dim]{subtitle}[/]")
            return True
    except Exception:
        return False
