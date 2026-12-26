"""Interactive song renamer: Kitty curses floating pane with artwork + Rich Live fallback."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from rich.align import Align
from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.text import Text

from fscdl.artwork import _guess_image_ext, find_icat_command, is_kitty_terminal
from fscdl.utils import AUDIO_EXTENSIONS, clean_error_message, sanitize_filename, strip_bracketed_numbers

if TYPE_CHECKING:
    from fscdl.engine import DownloadEngine, RunSummary, TrackResult

KeyKind = Literal[
    "CHAR",
    "ENTER",
    "SHIFT_ENTER",
    "ESCAPE",
    "TAB",
    "SHIFT_TAB",
    "UP",
    "DOWN",
    "BACKSPACE",
    "DELETE",
    "LEFT",
    "RIGHT",
    "HOME",
    "END",
    "CTRL_U",
    "CTRL_K",
    "CTRL_W",
    "CTRL_C",
    "RESIZE",
    "NOOP",
]

# Kitty Keyboard Protocol (mode 1 = disambiguate escape codes)
_KITTY_KBD_PUSH = "\x1b[>1u"
_KITTY_KBD_POP = "\x1b[<u"
# Kitty Graphics Protocol: delete all visible placements (does not wipe scrollback images)
_KITTY_IMG_CLEAR_VISIBLE = "\x1b_Ga=d,d=a\x1b\\"

_CSI_U_RE = re.compile(r"^\x1b\[(\d+)(?:;(\d+))?(?::\d+)?u")
_CSI_TILDE_RE = re.compile(r"^\x1b\[(\d+)(?:;(\d+))?(?:;(\d+))?~")
_CSI_GENERIC_RE = re.compile(r"^\x1b\[[0-?]*[ -/]*[@-~]")
_SS3_RE = re.compile(r"^\x1bO.")


@dataclass(frozen=True)
class KeyEvent:
    """Decoded terminal key event."""

    kind: KeyKind
    char: str = ""


class TextInputBuffer:
    """Single-line editable Unicode text buffer with cell-aware horizontal scrolling."""

    def __init__(self, initial: str = "") -> None:
        self.text = initial
        self.cursor = len(initial)

    def insert(self, value: str) -> None:
        if not value:
            return
        self.text = self.text[: self.cursor] + value + self.text[self.cursor :]
        self.cursor += len(value)

    def backspace(self) -> None:
        if self.cursor <= 0:
            return
        self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
        self.cursor -= 1

    def delete(self) -> None:
        if self.cursor >= len(self.text):
            return
        self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]

    def move_left(self) -> None:
        if self.cursor > 0:
            self.cursor -= 1

    def move_right(self) -> None:
        if self.cursor < len(self.text):
            self.cursor += 1

    def move_home(self) -> None:
        self.cursor = 0

    def move_end(self) -> None:
        self.cursor = len(self.text)

    def kill_to_start(self) -> None:
        self.text = self.text[self.cursor :]
        self.cursor = 0

    def kill_to_end(self) -> None:
        self.text = self.text[: self.cursor]

    def delete_word_back(self) -> None:
        if self.cursor <= 0:
            return
        idx = self.cursor
        while idx > 0 and self.text[idx - 1].isspace():
            idx -= 1
        while idx > 0 and not self.text[idx - 1].isspace():
            idx -= 1
        self.text = self.text[:idx] + self.text[self.cursor :]
        self.cursor = idx

    def apply(self, event: KeyEvent) -> None:
        """Apply an editing/navigation KeyEvent to the buffer."""
        k = event.kind
        if k == "CHAR":
            self.insert(event.char)
        elif k == "BACKSPACE":
            self.backspace()
        elif k == "DELETE":
            self.delete()
        elif k == "LEFT":
            self.move_left()
        elif k == "RIGHT":
            self.move_right()
        elif k == "HOME":
            self.move_home()
        elif k == "END":
            self.move_end()
        elif k == "CTRL_U":
            self.kill_to_start()
        elif k == "CTRL_K":
            self.kill_to_end()
        elif k == "CTRL_W":
            self.delete_word_back()

    def visible_slice(self, viewport_width: int) -> tuple[str, int]:
        """Return ``(visible_text, cursor_cell_offset)`` fitting cleanly inside ``viewport_width``."""
        vw = max(1, viewport_width)
        # Keep at least 1 cell for cursor at end of text.
        usable = max(1, vw - 1)

        if cell_len(self.text) <= usable:
            return self.text, cell_len(self.text[: self.cursor])

        # Expand window around cursor using terminal cell widths.
        start = self.cursor
        end = self.cursor
        used = 0

        # Prefer showing text before cursor so typing feels natural.
        while start > 0:
            w = max(0, cell_len(self.text[start - 1]))
            if used + w > usable:
                break
            start -= 1
            used += w

        # Fill remaining space after cursor if cursor isn't at end.
        while end < len(self.text):
            w = max(0, cell_len(self.text[end]))
            if used + w > usable:
                break
            end += 1
            used += w

        # If cursor is very near the start, we already expanded right.
        # If cursor is strictly past usable cells from left, shift start right.
        if start == 0 and end == self.cursor and self.cursor < len(self.text):
            while end < len(self.text):
                w = max(0, cell_len(self.text[end]))
                if used + w > usable:
                    break
                end += 1
                used += w

        visible = self.text[start:end]
        cursor_col = cell_len(self.text[start : self.cursor])
        return visible, min(cursor_col, vw - 1)


def parse_key_sequence(data: bytes) -> tuple[KeyEvent, int]:
    """Decode one key event from the front of ``data``.

    Returns ``(KeyEvent, bytes_consumed)``.
    """
    if not data:
        return KeyEvent("NOOP"), 0

    b0 = data[0]

    if b0 == 0x03:  # Ctrl+C
        return KeyEvent("CTRL_C"), 1
    if b0 in (0x0D, 0x0A):  # Enter / Return
        return KeyEvent("ENTER"), 1
    if b0 in (0x7F, 0x08):  # Backspace
        return KeyEvent("BACKSPACE"), 1
    if b0 == 0x09:  # Tab
        return KeyEvent("TAB"), 1
    if b0 == 0x01:  # Ctrl+A
        return KeyEvent("HOME"), 1
    if b0 == 0x05:  # Ctrl+E
        return KeyEvent("END"), 1
    if b0 == 0x15:  # Ctrl+U
        return KeyEvent("CTRL_U"), 1
    if b0 == 0x0B:  # Ctrl+K
        return KeyEvent("CTRL_K"), 1
    if b0 == 0x17:  # Ctrl+W
        return KeyEvent("CTRL_W"), 1

    if b0 == 0x1B:  # ESC or escape sequence
        if len(data) == 1:
            return KeyEvent("ESCAPE"), 1

        text = data.decode("latin-1")

        # Kitty keyboard protocol CSI u: ESC [ <codepoint> [; <modifier>] u
        m_u = _CSI_U_RE.match(text)
        if m_u:
            code = int(m_u.group(1))
            mod = int(m_u.group(2) or "1")
            consumed = m_u.end()
            if code == 13:
                if mod == 2:  # Shift+Enter
                    return KeyEvent("SHIFT_ENTER"), consumed
                if mod == 1:
                    return KeyEvent("ENTER"), consumed
                return KeyEvent("NOOP"), consumed
            if code == 9:
                if mod == 2:  # Shift+Tab
                    return KeyEvent("SHIFT_TAB"), consumed
                if mod == 1:
                    return KeyEvent("TAB"), consumed
                return KeyEvent("NOOP"), consumed
            if code == 27:
                return KeyEvent("ESCAPE"), consumed
            if code == 127:
                return KeyEvent("BACKSPACE"), consumed
            if code == 97 and mod == 5:  # Ctrl+A
                return KeyEvent("HOME"), consumed
            if code == 101 and mod == 5:  # Ctrl+E
                return KeyEvent("END"), consumed
            if code == 99 and mod == 5:  # Ctrl+C
                return KeyEvent("CTRL_C"), consumed
            if code == 117 and mod == 5:  # Ctrl+U
                return KeyEvent("CTRL_U"), consumed
            if code == 107 and mod == 5:  # Ctrl+K
                return KeyEvent("CTRL_K"), consumed
            if code == 119 and mod == 5:  # Ctrl+W
                return KeyEvent("CTRL_W"), consumed
            if mod in (1, 2) and 32 <= code <= 0x10FFFF:
                return KeyEvent("CHAR", chr(code)), consumed
            return KeyEvent("NOOP"), consumed

        # xterm modifyOtherKeys / tilde keys: ESC [ 27 ; 2 ; 13 ~ or ESC [ 3 ~
        m_t = _CSI_TILDE_RE.match(text)
        if m_t:
            num = int(m_t.group(1))
            mod = int(m_t.group(2) or "1")
            key = int(m_t.group(3) or "0")
            consumed = m_t.end()
            if num == 27 and mod == 2 and key == 13:
                return KeyEvent("SHIFT_ENTER"), consumed
            if num == 3:
                return KeyEvent("DELETE"), consumed
            if num in (1, 7):
                return KeyEvent("HOME"), consumed
            if num in (4, 8):
                return KeyEvent("END"), consumed
            return KeyEvent("NOOP"), consumed

        # SS3 sequences (application cursor mode): ESC O A/B/D/C/H/F/M
        m_o = _SS3_RE.match(text)
        if m_o:
            ch = m_o.group(0)[-1]
            consumed = m_o.end()
            if ch == "A":
                return KeyEvent("UP"), consumed
            if ch == "B":
                return KeyEvent("DOWN"), consumed
            if ch == "D":
                return KeyEvent("LEFT"), consumed
            if ch == "C":
                return KeyEvent("RIGHT"), consumed
            if ch == "H":
                return KeyEvent("HOME"), consumed
            if ch == "F":
                return KeyEvent("END"), consumed
            if ch == "M":
                return KeyEvent("ENTER"), consumed
            return KeyEvent("NOOP"), consumed

        # Standard CSI sequences (arrows, Shift+Tab, Home, End, etc.)
        m_c = _CSI_GENERIC_RE.match(text)
        if m_c:
            seq = m_c.group(0)
            final = seq[-1]
            consumed = m_c.end()
            if seq == "\x1b[Z":
                return KeyEvent("SHIFT_TAB"), consumed
            if final == "A":
                return KeyEvent("UP"), consumed
            if final == "B":
                return KeyEvent("DOWN"), consumed
            if final == "D":
                return KeyEvent("LEFT"), consumed
            if final == "C":
                return KeyEvent("RIGHT"), consumed
            if final == "H":
                return KeyEvent("HOME"), consumed
            if final == "F":
                return KeyEvent("END"), consumed
            return KeyEvent("NOOP"), consumed

        # Unknown single ESC prefix (treat as Escape)
        return KeyEvent("ESCAPE"), 1

    # Ignore other ASCII control characters
    if b0 < 0x20:
        return KeyEvent("NOOP"), 1

    # Decode single UTF-8 character safely
    if b0 < 0x80:
        return KeyEvent("CHAR", chr(b0)), 1
    expected_len = 2 if (b0 & 0xE0) == 0xC0 else (3 if (b0 & 0xF0) == 0xE0 else 4)
    if len(data) >= expected_len:
        try:
            ch = data[:expected_len].decode("utf-8")
            return KeyEvent("CHAR", ch), expected_len
        except UnicodeDecodeError:
            return KeyEvent("NOOP"), 1
    return KeyEvent("NOOP"), 1


def _clean_initial_stem(target: Any) -> str:
    """Return the clean initial editable name for a TrackTarget."""
    raw = getattr(target, "custom_stem", None) or getattr(target, "title", None) or ""
    cleaned = strip_bracketed_numbers(raw)
    if not cleaned:
        return strip_bracketed_numbers(getattr(target, "display_title", "") or "track")
    return cleaned


def _clean_initial_artist(target: Any) -> str:
    """Return the initial editable artist name for a TrackTarget."""
    return (getattr(target, "uploader", "") or "").strip()


def _apply_renamed_value(target: Any, new_value: str, original_clean: str) -> bool:
    """Apply a confirmed rename value to ``target``. Returns True if renamed."""
    raw = new_value.strip()
    if not raw or raw == original_clean:
        return False
    dot = raw.rfind(".")
    if dot > 0 and raw[dot:].lower() in AUDIO_EXTENSIONS:
        raw = raw[:dot].strip()
    if not raw or raw == original_clean:
        return False
    safe = sanitize_filename(raw, fallback="track")
    target.custom_stem = safe
    target.title = safe
    return True


def _apply_title_artist_to_target(
    target: Any,
    new_title: str,
    new_artist: str,
    original_title: str,
    original_artist: str,
) -> bool:
    """Apply edited title and/or artist to a pre-download ``TrackTarget``.

    Returns True if either field changed.
    """
    raw_title = new_title.strip()
    dot = raw_title.rfind(".")
    if dot > 0 and raw_title[dot:].lower() in AUDIO_EXTENSIONS:
        raw_title = raw_title[:dot].strip()
    raw_title = strip_bracketed_numbers(raw_title).strip()
    raw_artist = new_artist.strip()

    title_changed = bool(raw_title) and raw_title != original_title
    artist_changed = raw_artist != original_artist
    if not title_changed and not artist_changed:
        return False

    final_title = raw_title if title_changed else original_title
    final_artist = raw_artist if artist_changed else original_artist

    target.title = final_title
    target.uploader = final_artist
    if final_artist and not final_title.lower().startswith(f"{final_artist.lower()} - "):
        target.custom_stem = sanitize_filename(f"{final_artist} - {final_title}", fallback="track")
    else:
        target.custom_stem = sanitize_filename(final_title, fallback="track")
    return True


def _download_single_art(url: str, dest: Path, timeout: float = 3.5) -> Path | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (fscdl)"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = resp.read(5 * 1024 * 1024)
            if not data:
                return None
            ext = _guess_image_ext(url, resp.headers.get("Content-Type", ""))
            out = dest.with_suffix(ext)
            out.write_bytes(data)
            return out
    except Exception:
        return None


def prefetch_artwork_map(
    targets: list[Any],
    tmpdir: Path,
    collection_artwork_url: str | None = None,
) -> dict[str, Path]:
    """Download unique cover art URLs concurrently into ``tmpdir``."""
    unique_urls: list[str] = []
    seen: set[str] = set()
    for t in targets:
        url = getattr(t, "artwork_url", None) or collection_artwork_url
        if url and url.startswith(("http://", "https://")) and url not in seen:
            seen.add(url)
            unique_urls.append(url)

    if not unique_urls:
        return {}

    art_map: dict[str, Path] = {}
    workers = max(1, min(8, len(unique_urls)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(_download_single_art, url, tmpdir / f"art_{idx}"): url
            for idx, url in enumerate(unique_urls)
        }
        for fut, url in futs.items():
            try:
                path = fut.result()
                if path is not None:
                    art_map[url] = path
            except Exception:
                continue
    return art_map


def _kitty_clear_images() -> None:
    try:
        sys.stdout.write(_KITTY_IMG_CLEAR_VISIBLE)
        sys.stdout.flush()
    except OSError:
        pass


def _kitty_place_image(
    icat_cmd: list[str],
    image_path: Path,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
) -> bool:
    if width < 2 or height < 1 or not image_path.exists():
        return False
    cmd = [
        *icat_cmd,
        "--transfer-mode=stream",
        "--stdin=no",
        "--align=center",
        "--scale-up",
        f"--place={width}x{height}@{x}x{y}",
        str(image_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _sync_terminal_cursor(row_0: int, col_0: int, *, visible: bool = True) -> None:
    """Explicitly position (and show/hide) the physical terminal cursor (1-based ANSI).

    ``curses`` tracks its own internal cursor position and does not know that
    ``kitten icat`` moves the real terminal cursor while writing directly to stdout.
    """
    vis_seq = "\x1b[?25h" if visible else "\x1b[?25l"
    try:
        sys.stdout.write(f"\x1b[{max(0, row_0) + 1};{max(0, col_0) + 1}H{vis_seq}")
        sys.stdout.flush()
    except OSError:
        pass


def _read_key_posix(
    fd: int,
    resize_flag: list[bool] | None = None,
    *,
    timeout: float = 0.1,
    return_none_on_timeout: bool = False,
) -> KeyEvent | None:
    """Read a single KeyEvent from raw/cbreak POSIX stdin fd."""
    import select

    while True:
        if resize_flag and resize_flag[0]:
            resize_flag[0] = False
            return KeyEvent("RESIZE")
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
        except InterruptedError:
            if resize_flag and resize_flag[0]:
                resize_flag[0] = False
                return KeyEvent("RESIZE")
            if return_none_on_timeout:
                return None
            continue
        if not ready:
            if return_none_on_timeout:
                return None
            continue
        try:
            chunk = os.read(fd, 64)
        except InterruptedError:
            if return_none_on_timeout:
                return None
            continue
        if not chunk:
            return KeyEvent("ESCAPE")

        # If a lone ESC arrived, wait briefly to see if it's the start of a CSI sequence.
        if chunk == b"\x1b":
            try:
                more, _, _ = select.select([fd], [], [], 0.03)
                if more:
                    chunk += os.read(fd, 64)
            except (InterruptedError, OSError):
                pass
        event, _ = parse_key_sequence(chunk)
        return event


def _read_key_windows(
    *,
    timeout: float = 0.0,
    return_none_on_timeout: bool = False,
) -> KeyEvent | None:
    """Read a single KeyEvent on Windows using msvcrt."""
    import msvcrt

    if return_none_on_timeout and timeout > 0:
        deadline = time.monotonic() + timeout
        while not msvcrt.kbhit():
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)

    ch = msvcrt.getwch()
    if ch == "\x03":
        return KeyEvent("CTRL_C")
    if ch in ("\r", "\n"):
        return KeyEvent("ENTER")
    if ch == "\t":
        return KeyEvent("TAB")
    if ch == "\x1b":
        return KeyEvent("ESCAPE")
    if ch == "\x08":
        return KeyEvent("BACKSPACE")
    if ch == "\x01":
        return KeyEvent("HOME")
    if ch == "\x05":
        return KeyEvent("END")
    if ch == "\x15":
        return KeyEvent("CTRL_U")
    if ch == "\x0b":
        return KeyEvent("CTRL_K")
    if ch == "\x17":
        return KeyEvent("CTRL_W")
    if ch in ("\x00", "\xe0"):
        ext = msvcrt.getwch()
        if ext == "H":
            return KeyEvent("UP")
        if ext == "P":
            return KeyEvent("DOWN")
        if ext == "K":
            return KeyEvent("LEFT")
        if ext == "M":
            return KeyEvent("RIGHT")
        if ext == "G":
            return KeyEvent("HOME")
        if ext == "O":
            return KeyEvent("END")
        if ext == "S":
            return KeyEvent("DELETE")
        return KeyEvent("NOOP")
    if ord(ch) < 32:
        return KeyEvent("NOOP")
    return KeyEvent("CHAR", ch)


def _draw_rounded_box(
    win: Any,
    y: int,
    x: int,
    height: int,
    width: int,
    attr: int,
    *,
    title: str = "",
    counter: str = "",
    title_attr: int = 0,
    counter_attr: int = 0,
) -> None:
    """Draw a clean rounded Unicode border box inside curses ``win``."""
    import curses

    if height < 2 or width < 4:
        return
    inner_w = width - 2
    try:
        win.addstr(y, x, "╭" + "─" * inner_w + "╮", attr)
        for row in range(y + 1, y + height - 1):
            win.addstr(row, x, "│", attr)
            win.addstr(row, x + width - 1, "│", attr)
        win.addstr(y + height - 1, x, "╰" + "─" * inner_w + "╯", attr)
        if title and len(title) + 4 <= inner_w:
            win.addstr(y, x + 2, f" {title} ", title_attr or attr)
        if counter and len(counter) + 4 <= inner_w - (len(title) + 4 if title else 0):
            cx = x + width - len(counter) - 4
            win.addstr(y, cx, f" {counter} ", counter_attr or attr)
    except curses.error:
        pass


_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

TrackPollFn = Callable[[int], tuple[Literal["ready", "pending", "skip_failed"], Any]]
ArtLookupFn = Callable[[int, Any], Path | None]
ConfirmFn = Callable[[int, Any, str, str, str, str], bool]


def _rename_with_curses_kitty(
    targets: list[Any],
    *,
    is_playlist: bool,
    collection_title: str,
    collection_artwork_url: str | None,
    icat_cmd: list[str],
    console: Console,
    art_map_override: dict[str, Path] | None = None,
    poll_track: TrackPollFn | None = None,
    get_art_path: ArtLookupFn | None = None,
    on_confirm: ConfirmFn | None = None,
    prefetch_static_art: bool = True,
) -> tuple[bool, int, int]:
    """Full floating-pane curses renamer with Kitty cover art and Title/Artist fields.

    Returns ``(proceed, renamed_count, skipped_count)``.
    """
    import curses

    os.environ.setdefault("ESCDELAY", "25")
    renamed_count = 0
    skipped_count = 0
    proceed = True

    def _execute(art_map: dict[str, Path]) -> None:
        nonlocal renamed_count, skipped_count, proceed

        resized = [False]
        prev_sigwinch = signal.getsignal(signal.SIGWINCH)

        def _on_winch(signum, frame) -> None:  # noqa: ARG001
            resized[0] = True

        def _run_curses(stdscr: Any) -> None:
            nonlocal renamed_count, skipped_count, proceed

            curses.use_default_colors()
            curses.start_color()
            curses.cbreak()
            curses.noecho()
            curses.curs_set(1)
            stdscr.keypad(False)

            if curses.COLORS >= 256:
                curses.init_pair(1, 208, -1)   # border: SoundCloud orange
                curses.init_pair(2, 231, -1)   # title: crisp bright white
                curses.init_pair(3, 215, -1)   # artist: warm amber
                curses.init_pair(4, 244, -1)   # dim hints / inactive borders
                curses.init_pair(5, 231, 236)  # input field: bright text on dark pill
                curses.init_pair(6, 48, -1)    # key hint green
                curses.init_pair(7, 81, -1)    # key hint cyan (active Title)
                curses.init_pair(8, 221, -1)   # key hint gold
                input_sgr = "\x1b[38;5;231;48;5;236m"
            else:
                curses.init_pair(1, curses.COLOR_YELLOW, -1)
                curses.init_pair(2, curses.COLOR_WHITE, -1)
                curses.init_pair(3, curses.COLOR_YELLOW, -1)
                curses.init_pair(4, curses.COLOR_WHITE, -1)
                curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLACK)
                curses.init_pair(6, curses.COLOR_GREEN, -1)
                curses.init_pair(7, curses.COLOR_CYAN, -1)
                curses.init_pair(8, curses.COLOR_YELLOW, -1)
                input_sgr = "\x1b[37;40m"

            c_border = curses.color_pair(1)
            c_artist = curses.color_pair(3) | curses.A_BOLD
            c_dim = curses.color_pair(4)
            c_input = curses.color_pair(5)
            c_green = curses.color_pair(6) | curses.A_BOLD
            c_cyan = curses.color_pair(7) | curses.A_BOLD
            c_gold = curses.color_pair(8) | curses.A_BOLD

            fd = sys.stdin.fileno()
            total = len(targets)

            sys.stdout.write(_KITTY_KBD_PUSH)
            sys.stdout.flush()
            signal.signal(signal.SIGWINCH, _on_winch)

            def _render_waiting_pane(idx: int, counter_str: str, spin_idx: int) -> None:
                curses.update_lines_cols()
                scr_h, scr_w = stdscr.getmaxyx()
                _kitty_clear_images()
                stdscr.erase()
                try:
                    curses.curs_set(0)
                except curses.error:
                    pass
                pane_w = min(max(36, min(60, scr_w - 4)), max(24, scr_w - 1))
                pane_h = min(7, max(5, scr_h - 1))
                top = max(0, (scr_h - pane_h) // 2)
                left = max(0, (scr_w - pane_w) // 2)
                _draw_rounded_box(
                    stdscr,
                    top,
                    left,
                    pane_h,
                    pane_w,
                    c_border,
                    title="fscdl rename",
                    counter=counter_str,
                    title_attr=c_artist,
                    counter_attr=c_cyan,
                )
                spinner = _SPINNER_FRAMES[spin_idx % len(_SPINNER_FRAMES)]
                msg = f"{spinner} Waiting for track {idx}/{total} to finish…"
                shown = msg[: max(1, pane_w - 4)]
                mx = left + max(2, (pane_w - len(shown)) // 2)
                my = top + pane_h // 2
                try:
                    stdscr.addstr(my, mx, shown, c_gold)
                    hint = "Esc stop"
                    hx = left + max(2, (pane_w - len(hint)) // 2)
                    stdscr.addstr(top + pane_h - 2, hx, hint, c_dim)
                except curses.error:
                    pass
                stdscr.refresh()

            try:
                for zero_idx, fallback_target in enumerate(targets):
                    idx = zero_idx + 1
                    counter_str = f"{idx}/{total}" if (is_playlist or total > 1) else ""

                    # Resolve track (immediately ready in static mode, or poll background download)
                    item: Any = fallback_target
                    if poll_track is not None:
                        spin_idx = 0
                        while True:
                            state, payload = poll_track(zero_idx)
                            if state == "ready":
                                item = payload
                                break
                            if state == "skip_failed":
                                item = None
                                break
                            _render_waiting_pane(idx, counter_str, spin_idx)
                            spin_idx += 1
                            ev = _read_key_posix(fd, resize_flag=resized, timeout=0.08, return_none_on_timeout=True)
                            if ev is None or ev.kind == "RESIZE":
                                continue
                            if ev.kind == "CTRL_C":
                                proceed = False
                                return
                            if ev.kind == "ESCAPE":
                                return
                        if item is None:
                            continue

                    target = getattr(item, "target", item)
                    try:
                        curses.curs_set(1)
                    except curses.error:
                        pass

                    original_title = _clean_initial_stem(target)
                    original_artist = _clean_initial_artist(target)
                    title_buf = TextInputBuffer(original_title)
                    artist_buf = TextInputBuffer(original_artist)
                    active_field = 0  # 0 = Title, 1 = Artist

                    if get_art_path is not None:
                        art_path = get_art_path(zero_idx, item)
                    else:
                        art_url = getattr(target, "artwork_url", None) or collection_artwork_url
                        art_path = art_map.get(art_url) if art_url else None

                    title_label_y = 0
                    title_box_y = 0
                    artist_label_y = 0
                    artist_box_y = 0
                    box_x = 0
                    box_w = 20
                    input_x = 0
                    input_w = 10
                    pane_left = 0
                    pane_width = 40

                    def _render_active_input() -> None:
                        buf = title_buf if active_field == 0 else artist_buf
                        iy = (title_box_y if active_field == 0 else artist_box_y) + 1
                        vis, cursor_col = buf.visible_slice(input_w)
                        padded = set_cell_size(vis, input_w)
                        cx = min(input_x + cursor_col, input_x + input_w - 1)
                        try:
                            stdscr.addstr(iy, input_x, padded, c_input)
                            stdscr.move(iy, cx)
                            stdscr.refresh()
                        except curses.error:
                            pass
                        # Explicitly repaint the active input row and place the physical
                        # cursor using 1-based ANSI coordinates so kitten icat cursor drift
                        # or ncurses relative \b / ECH diffs can never leave stale letters
                        # or strand the cursor behind the artwork.
                        try:
                            sys.stdout.write(
                                f"\x1b[{iy + 1};{input_x + 1}H{input_sgr}{padded}\x1b[0m"
                                f"\x1b[{iy + 1};{cx + 1}H\x1b[?25h"
                            )
                            sys.stdout.flush()
                        except OSError:
                            pass

                    def _render_fields(refresh: bool = True) -> None:
                        t_attr = c_cyan if active_field == 0 else c_dim
                        a_attr = c_artist if active_field == 1 else c_dim

                        t_label = "Title"
                        a_label = "Artist"
                        try:
                            stdscr.addstr(
                                title_label_y,
                                pane_left + max(2, (pane_width - len(t_label)) // 2),
                                t_label,
                                t_attr,
                            )
                            stdscr.addstr(
                                artist_label_y,
                                pane_left + max(2, (pane_width - len(a_label)) // 2),
                                a_label,
                                a_attr,
                            )
                        except curses.error:
                            pass

                        _draw_rounded_box(stdscr, title_box_y, box_x, 3, box_w, t_attr)
                        _draw_rounded_box(stdscr, artist_box_y, box_x, 3, box_w, a_attr)

                        for buf, by in ((title_buf, title_box_y), (artist_buf, artist_box_y)):
                            vis, _ = buf.visible_slice(input_w)
                            padded = set_cell_size(vis, input_w)
                            try:
                                stdscr.addstr(by + 1, input_x, padded, c_input)
                            except curses.error:
                                pass

                        active_buf = title_buf if active_field == 0 else artist_buf
                        active_by = title_box_y if active_field == 0 else artist_box_y
                        _, cursor_col = active_buf.visible_slice(input_w)
                        active_cx = min(input_x + cursor_col, input_x + input_w - 1)
                        try:
                            stdscr.move(active_by + 1, active_cx)
                        except curses.error:
                            pass
                        if refresh:
                            stdscr.refresh()
                            _sync_terminal_cursor(active_by + 1, active_cx, visible=True)

                    def _render_full_pane() -> None:
                        nonlocal title_label_y, title_box_y, artist_label_y, artist_box_y
                        nonlocal box_x, box_w, input_x, input_w, pane_left, pane_width
                        curses.update_lines_cols()
                        scr_h, scr_w = stdscr.getmaxyx()

                        _kitty_clear_images()
                        stdscr.erase()

                        pane_w = max(36, min(70, scr_w - 4))
                        show_art = art_path is not None and scr_h >= 22 and pane_w >= 40
                        art_h = min(10, max(6, scr_h - 16)) if show_art else 0
                        art_w = art_h * 2
                        if show_art and art_w > pane_w - 8:
                            art_w = pane_w - 8
                            art_h = max(4, art_w // 2)

                        pane_h = (
                            1  # top border
                            + 1  # spacer
                            + (art_h + 1 if show_art else 0)  # artwork + gap
                            + 4  # Title label + 3-row box
                            + 4  # Artist label + 3-row box
                            + 1  # spacer
                            + 1  # keybind bar
                            + 1  # bottom border
                        )
                        pane_h = min(pane_h, max(12, scr_h - 1))
                        pane_w = min(pane_w, max(26, scr_w - 1))

                        top = max(0, (scr_h - pane_h) // 2)
                        left = max(0, (scr_w - pane_w) // 2)
                        pane_left = left
                        pane_width = pane_w

                        _draw_rounded_box(
                            stdscr,
                            top,
                            left,
                            pane_h,
                            pane_w,
                            c_border,
                            title="fscdl rename",
                            counter=counter_str,
                            title_attr=c_artist,
                            counter_attr=c_cyan,
                        )

                        y = top + 2
                        inner_w = pane_w - 4

                        art_rect: tuple[int, int, int, int] | None = None
                        if show_art and y + art_h + 10 < top + pane_h:
                            art_x = left + (pane_w - art_w) // 2
                            art_y = y
                            art_rect = (art_x, art_y, art_w, art_h)
                            y += art_h + 1

                        box_w = min(inner_w - 2, max(20, pane_w - 8))
                        box_x = left + (pane_w - box_w) // 2
                        input_x = box_x + 2
                        input_w = max(8, box_w - 4)

                        title_label_y = y
                        title_box_y = y + 1
                        artist_label_y = y + 4
                        artist_box_y = y + 5

                        hint_y = top + pane_h - 2
                        hints = [
                            ("Enter", c_green),
                            (" save  •  ", c_dim),
                            ("Tab", c_gold),
                            (" field  •  ", c_dim),
                            ("Shift+Enter", c_cyan),
                            (" skip  •  ", c_dim),
                            ("Esc", c_gold),
                            (" stop", c_dim),
                        ]
                        total_hint_w = sum(len(s) for s, _ in hints)
                        hx = left + max(2, (pane_w - total_hint_w) // 2)
                        if total_hint_w <= pane_w - 4:
                            for seg_text, attr in hints:
                                try:
                                    stdscr.addstr(hint_y, hx, seg_text, attr)
                                except curses.error:
                                    pass
                                hx += len(seg_text)
                        else:
                            compact = "Enter save • Tab field • S-Enter skip • Esc stop"
                            cx = left + max(2, (pane_w - len(compact)) // 2)
                            try:
                                stdscr.addstr(hint_y, cx, compact[: pane_w - 4], c_dim)
                            except curses.error:
                                pass

                        _render_fields(refresh=False)

                        # Flush curses frame FIRST so kitten icat draws cleanly on top!
                        stdscr.noutrefresh()
                        curses.doupdate()

                        if art_rect is not None and art_path is not None:
                            ax, ay, aw, ah = art_rect
                            try:
                                sys.stdout.write("\x1b[?25l\x1b7")
                                sys.stdout.flush()
                            except OSError:
                                pass
                            _kitty_place_image(icat_cmd, art_path, x=ax, y=ay, width=aw, height=ah)
                            try:
                                sys.stdout.write("\x1b8")
                                sys.stdout.flush()
                            except OSError:
                                pass

                        _render_active_input()

                    _render_full_pane()

                    while True:
                        ev = _read_key_posix(fd, resize_flag=resized)
                        if ev is None:
                            continue
                        if ev.kind == "RESIZE":
                            _render_full_pane()
                            continue
                        if ev.kind == "CTRL_C":
                            proceed = False
                            return
                        if ev.kind == "ESCAPE":
                            return
                        if ev.kind in ("TAB", "SHIFT_TAB", "UP", "DOWN"):
                            active_field = 1 - active_field
                            _render_fields(refresh=True)
                            continue
                        if ev.kind == "SHIFT_ENTER":
                            skipped_count += 1
                            break
                        if ev.kind == "ENTER":
                            if on_confirm is not None:
                                changed = on_confirm(
                                    zero_idx,
                                    item,
                                    title_buf.text,
                                    artist_buf.text,
                                    original_title,
                                    original_artist,
                                )
                            else:
                                changed = _apply_title_artist_to_target(
                                    target,
                                    title_buf.text,
                                    artist_buf.text,
                                    original_title,
                                    original_artist,
                                )
                            if changed:
                                renamed_count += 1
                            else:
                                skipped_count += 1
                            break
                        if active_field == 0:
                            title_buf.apply(ev)
                        else:
                            artist_buf.apply(ev)
                        _render_active_input()
            finally:
                _kitty_clear_images()
                sys.stdout.write(_KITTY_KBD_POP + "\x1b[?25h")
                sys.stdout.flush()
                signal.signal(signal.SIGWINCH, prev_sigwinch)

        try:
            curses.wrapper(_run_curses)
        except KeyboardInterrupt:
            proceed = False
        finally:
            _kitty_clear_images()
            signal.signal(signal.SIGWINCH, prev_sigwinch)

    if art_map_override is not None:
        _execute(art_map_override)
    else:
        with tempfile.TemporaryDirectory(prefix="fscdl-rename-art-") as tmpdir:
            if prefetch_static_art:
                with console.status("[bold #ff7722]Loading artwork…[/]", spinner="dots"):
                    art_map = prefetch_artwork_map(targets, Path(tmpdir), collection_artwork_url)
            else:
                art_map = {}
            _execute(art_map)

    return proceed, renamed_count, skipped_count


def _build_live_input_line(label: str, buf: TextInputBuffer, *, focused: bool, focus_color: str, box_w: int) -> Text:
    vis, cursor_col = buf.visible_slice(box_w)
    line = Text(no_wrap=True, overflow="crop")
    label_padded = f"{label:>6} "
    line.append(label_padded, style=f"bold {focus_color}" if focused else "dim")
    line.append("› " if focused else "  ", style=f"bold {focus_color}" if focused else "dim")
    if focused:
        cidx = _cursor_char_index(vis, cursor_col)
        before = vis[:cidx]
        after = vis[cidx:]
        line.append(before, style="bold white on grey23")
        if after:
            line.append(after[0], style=f"black on {focus_color}")
            line.append(after[1:], style="bold white on grey23")
        else:
            line.append(" ", style=f"black on {focus_color}")
    else:
        line.append(vis, style="white on grey15")
    return line


def _build_live_rename_view(
    *,
    idx: int,
    total: int,
    is_playlist: bool,
    original_clean: str,
    artist: str,
    buf: TextInputBuffer,
    width: int,
    artist_buf: TextInputBuffer | None = None,
    active_field: int = 0,
) -> Any:
    """Render the clean, simple non-Kitty Rich Live rename view (no cover art)."""
    box_w = max(20, min(60, width - 16))

    counter = f"[{idx}/{total}] " if (is_playlist or total > 1) else ""
    header = Text(no_wrap=True, overflow="ellipsis")
    if counter:
        header.append(counter, style="bold #00d7ff")
    if artist and artist.lower() not in original_clean.lower():
        header.append(f"{artist} - ", style="bold #ff9e2c")
    header.append(original_clean, style="bold white")

    effective_artist_buf = artist_buf if artist_buf is not None else TextInputBuffer(artist)
    title_line = _build_live_input_line(
        "Title", buf, focused=(active_field == 0), focus_color="#00d7ff", box_w=box_w
    )
    artist_line = _build_live_input_line(
        "Artist", effective_artist_buf, focused=(active_field == 1), focus_color="#ff9e2c", box_w=box_w
    )

    hints = Text(no_wrap=True, overflow="ellipsis")
    hints.append("Enter", style="bold #00e676")
    hints.append(" save  •  ", style="dim")
    hints.append("Tab", style="bold #ffd54f")
    hints.append(" field  •  ", style="dim")
    hints.append("Shift+Enter", style="bold #00d7ff")
    hints.append(" skip  •  ", style="dim")
    hints.append("Esc", style="bold #ffd54f")
    hints.append(" stop", style="dim")

    return Group(
        Align.center(header),
        Align.center(title_line),
        Align.center(artist_line),
        Align.center(hints),
    )


def _cursor_char_index(text: str, target_cell_col: int) -> int:
    cols = 0
    for i, ch in enumerate(text):
        if cols >= target_cell_col:
            return i
        cols += max(0, cell_len(ch))
    return len(text)


def _rename_with_live_fallback(
    targets: list[Any],
    *,
    is_playlist: bool,
    collection_title: str,
    console: Console,
    input_fn: Callable[[str], str] | None = None,
    artist_input_fn: Callable[[str], str] | None = None,
    poll_track: TrackPollFn | None = None,
    on_confirm: ConfirmFn | None = None,
) -> tuple[bool, int, int]:
    """Simple Rich Live rename fallback for non-Kitty terminals (no cover art)."""
    renamed_count = 0
    skipped_count = 0
    total = len(targets)

    # Test / injected line-input mode
    if input_fn is not None:
        try:
            for zero_idx, fallback_target in enumerate(targets):
                idx = zero_idx + 1
                item: Any = fallback_target
                if poll_track is not None:
                    while True:
                        state, payload = poll_track(zero_idx)
                        if state == "ready":
                            item = payload
                            break
                        if state == "skip_failed":
                            item = None
                            break
                        time.sleep(0.01)
                    if item is None:
                        continue

                target = getattr(item, "target", item)
                original_title = _clean_initial_stem(target)
                original_artist = _clean_initial_artist(target)
                label = f"[{idx}/{total}] " if is_playlist and total > 1 else ""
                shown_artist = (
                    f"{original_artist} - "
                    if (original_artist and original_artist.lower() not in original_title.lower())
                    else ""
                )
                console.print(f"  [dim]{label}[/dim][bold white]{escape(shown_artist + original_title)}[/]")
                raw_title = input_fn("    New title: ").strip()
                if is_playlist and total > 1 and raw_title.lower() == "q":
                    break
                if artist_input_fn is not None:
                    raw_artist = artist_input_fn("    New artist: ").strip()
                    if not raw_title and not raw_artist:
                        skipped_count += 1
                        continue
                    new_t = raw_title if raw_title else original_title
                    new_a = raw_artist if raw_artist else original_artist
                    if on_confirm is not None:
                        changed = on_confirm(zero_idx, item, new_t, new_a, original_title, original_artist)
                    else:
                        changed = _apply_title_artist_to_target(
                            target, new_t, new_a, original_title, original_artist
                        )
                    if changed:
                        renamed_count += 1
                        console.print(f"    [dim]→ will save as[/dim] [bold #00e676]{escape(target.display_title)}[/]")
                    else:
                        skipped_count += 1
                    continue

                if not raw_title:
                    skipped_count += 1
                    continue
                if on_confirm is not None:
                    changed = on_confirm(zero_idx, item, raw_title, original_artist, original_title, original_artist)
                else:
                    changed = _apply_renamed_value(target, raw_title, original_title)
                if changed:
                    renamed_count += 1
                    console.print(f"    [dim]→ will save as[/dim] [bold #00e676]{escape(target.custom_stem or target.display_title)}[/]")
                else:
                    skipped_count += 1
            return True, renamed_count, skipped_count
        except (EOFError, KeyboardInterrupt):
            return False, renamed_count, skipped_count

    use_posix = sys.platform != "win32"
    old_attrs = None
    fd = sys.stdin.fileno() if use_posix else -1

    try:
        if use_posix:
            import termios
            import tty

            old_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)

        with Live(console=console, refresh_per_second=20, transient=True) as live:
            for zero_idx, fallback_target in enumerate(targets):
                idx = zero_idx + 1
                item = fallback_target
                if poll_track is not None:
                    spin_idx = 0
                    while True:
                        state, payload = poll_track(zero_idx)
                        if state == "ready":
                            item = payload
                            break
                        if state == "skip_failed":
                            item = None
                            break
                        spinner = _SPINNER_FRAMES[spin_idx % len(_SPINNER_FRAMES)]
                        spin_idx += 1
                        live.update(
                            Align.center(
                                Text(
                                    f"{spinner} Waiting for track {idx}/{total} to finish downloading…",
                                    style="bold #ffd54f",
                                )
                            )
                        )
                        ev = (
                            _read_key_posix(fd, timeout=0.08, return_none_on_timeout=True)
                            if use_posix
                            else _read_key_windows(timeout=0.08, return_none_on_timeout=True)
                        )
                        if ev is None:
                            continue
                        if ev.kind == "CTRL_C":
                            return False, renamed_count, skipped_count
                        if ev.kind == "ESCAPE":
                            return True, renamed_count, skipped_count
                    if item is None:
                        continue

                target = getattr(item, "target", item)
                original_title = _clean_initial_stem(target)
                original_artist = _clean_initial_artist(target)
                title_buf = TextInputBuffer(original_title)
                artist_buf = TextInputBuffer(original_artist)
                active_field = 0

                while True:
                    live.update(
                        _build_live_rename_view(
                            idx=idx,
                            total=total,
                            is_playlist=is_playlist,
                            original_clean=original_title,
                            artist=original_artist,
                            buf=title_buf,
                            artist_buf=artist_buf,
                            active_field=active_field,
                            width=console.width or 80,
                        )
                    )
                    ev = _read_key_posix(fd) if use_posix else _read_key_windows()
                    if ev is None:
                        continue
                    if ev.kind == "CTRL_C":
                        return False, renamed_count, skipped_count
                    if ev.kind == "ESCAPE":
                        return True, renamed_count, skipped_count
                    if ev.kind in ("TAB", "SHIFT_TAB", "UP", "DOWN"):
                        active_field = 1 - active_field
                        continue
                    if ev.kind == "SHIFT_ENTER":
                        skipped_count += 1
                        break
                    if ev.kind == "ENTER":
                        if on_confirm is not None:
                            changed = on_confirm(
                                zero_idx,
                                item,
                                title_buf.text,
                                artist_buf.text,
                                original_title,
                                original_artist,
                            )
                        else:
                            changed = _apply_title_artist_to_target(
                                target,
                                title_buf.text,
                                artist_buf.text,
                                original_title,
                                original_artist,
                            )
                        if changed:
                            renamed_count += 1
                        else:
                            skipped_count += 1
                        break
                    if active_field == 0:
                        title_buf.apply(ev)
                    else:
                        artist_buf.apply(ev)
    except (EOFError, KeyboardInterrupt):
        return False, renamed_count, skipped_count
    finally:
        if use_posix and old_attrs is not None:
            try:
                import termios

                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            except Exception:
                pass

    return True, renamed_count, skipped_count


def rename_targets_interactive(
    targets: list[Any],
    *,
    is_playlist: bool,
    collection_title: str,
    console: Console,
    collection_artwork_url: str | None = None,
    input_fn: Callable[[str], str] | None = None,
    artist_input_fn: Callable[[str], str] | None = None,
) -> bool:
    """Interactively rename tracks before downloading (e.g. ``--dry-run --rename``).

    - In **Kitty terminal** (with ``kitten icat`` available on POSIX): opens a
      centered ``curses`` floating pane showing cover art and editable ``Title``
      and ``Artist`` fields. Clears and restores the terminal cleanly on exit.
    - In **any other terminal**: uses a simple, lightweight ``rich.live.Live``
      renamer session with no cover art.

    Returns ``False`` if the user cancelled via Ctrl+C, ``True`` otherwise.
    """
    if not targets:
        return True

    if input_fn is None and not sys.stdin.isatty():
        console.print("[bold yellow]![/] [yellow]--rename requires an interactive terminal; keeping original titles.[/yellow]")
        return True

    icat_cmd = find_icat_command() if (input_fn is None and sys.platform != "win32" and is_kitty_terminal()) else None
    if icat_cmd is not None:
        proceed, renamed_count, _skipped = _rename_with_curses_kitty(
            targets,
            is_playlist=is_playlist,
            collection_title=collection_title,
            collection_artwork_url=collection_artwork_url,
            icat_cmd=icat_cmd,
            console=console,
        )
    else:
        proceed, renamed_count, _skipped = _rename_with_live_fallback(
            targets,
            is_playlist=is_playlist,
            collection_title=collection_title,
            console=console,
            input_fn=input_fn,
            artist_input_fn=artist_input_fn,
        )

    if not proceed:
        console.print("[bold yellow]![/] Rename cancelled.")
        return False

    if renamed_count:
        label = "track" if renamed_count == 1 else "tracks"
        console.print(f"[bold #00e676]\U000f0e1e[/] Renamed {renamed_count} {label}.")
    return True


def rename_targets_with_downloads(
    engine: DownloadEngine,
    targets: list[Any],
    *,
    is_playlist: bool,
    collection_title: str,
    console: Console,
    display: Any | None = None,
    collection_artwork_url: str | None = None,
    playlist_url: str | None = None,
    playlist_id: str | None = None,
    target_folder_override: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    artist_input_fn: Callable[[str], str] | None = None,
) -> tuple[RunSummary, bool]:
    """Download track 1 first, download tracks 2..N in the background while renaming.

    - Track 1 downloads first with full bandwidth so its **real** title, artist,
      and artwork appear immediately instead of a flat ``"Track #"`` placeholder.
    - Once track 1 completes, tracks ``2..N`` download concurrently in the
      background while the user interactively edits each track's **Title** and
      **Artist**.
    - Confirmed edits rename files on disk atomically and update embedded audio
      metadata tags (``ffmpeg -c copy``) asynchronously on a finalize pool so
      stepping between tracks feels instant.
    - Pressing ``Esc`` stops renaming cleanly while letting remaining background
      downloads finish and recording everything in ``.fscdl-playlist.json``.

    Returns ``(summary, interrupted)``.
    """
    from fscdl.engine import RunSummary, TrackResult
    from fscdl.manifest import PlaylistManifest, open_or_create_manifest

    started_at = time.monotonic()
    engine.output_dir.mkdir(parents=True, exist_ok=True)
    summary = RunSummary(
        output_dir=target_folder_override or engine.output_dir,
        is_playlist=is_playlist,
        collection_title=collection_title,
        collection_artwork_url=collection_artwork_url,
    )
    if not targets:
        summary.elapsed = time.monotonic() - started_at
        return summary, False

    total = len(targets)
    prev_display = engine.display
    engine.display = None
    engine._playlist_folder_override = target_folder_override

    manifest: PlaylistManifest | None = None
    if is_playlist and not engine.dry_run:
        pl_folder = engine._target_output_dir(targets[0], is_playlist=True)
        manifest = open_or_create_manifest(
            pl_folder,
            playlist_url=playlist_url or "",
            playlist_title=collection_title,
            playlist_id=playlist_id,
        )

    interrupted = False
    renamed_count = 0
    results_by_idx: dict[int, TrackResult] = {}
    results_lock = threading.Lock()
    deferred_for_recovery: list[TrackResult] = []
    finalize_futures: list[Future[TrackResult]] = []

    icat_cmd = find_icat_command() if (input_fn is None and sys.stdin.isatty() and sys.platform != "win32" and is_kitty_terminal()) else None
    use_interactive_ui = input_fn is not None or sys.stdin.isatty()

    prev_sigint = signal.getsignal(signal.SIGINT)

    def _on_sigint(signum, frame) -> None:  # noqa: ARG001
        nonlocal interrupted
        interrupted = True
        engine.cancel()

    signal.signal(signal.SIGINT, _on_sigint)

    prev_frag_conc = engine.config.fragment_concurrency
    workers = engine._effective_workers(max(1, total - 1)) if total > 1 else 1
    if workers > 12 and prev_frag_conc > 4:
        engine.config.fragment_concurrency = 4

    with tempfile.TemporaryDirectory(prefix="fscdl-rename-art-") as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        art_cache: dict[str, Path] = {}
        art_futures: dict[str, Future[Path | None]] = {}
        art_lock = threading.Lock()
        art_pool = ThreadPoolExecutor(max_workers=4) if icat_cmd is not None else None
        finalize_pool = ThreadPoolExecutor(max_workers=2)
        dl_pool = ThreadPoolExecutor(max_workers=workers) if total > 1 else None
        dl_futures: dict[int, Future[TrackResult]] = {}

        def _schedule_art(url: str | None) -> None:
            if art_pool is None or not url or not url.startswith(("http://", "https://")):
                return
            with art_lock:
                if url in art_cache or url in art_futures:
                    return
                idx_num = len(art_futures)
                fut = art_pool.submit(_download_single_art, url, tmpdir / f"art_{idx_num}")
                art_futures[url] = fut

        def _get_art_path(zero_idx: int, item: Any) -> Path | None:  # noqa: ARG001
            if art_pool is None:
                return None
            target = getattr(item, "target", item)
            url = getattr(item, "artwork_url", None) or getattr(target, "artwork_url", None) or collection_artwork_url
            if not url:
                return None
            _schedule_art(url)
            with art_lock:
                cached = art_cache.get(url)
                if cached is not None:
                    return cached
                fut = art_futures.get(url)
            if fut is not None:
                try:
                    path = fut.result(timeout=0.6)
                except Exception:
                    return None
                if path is not None:
                    with art_lock:
                        art_cache[url] = path
                return path
            return None

        def _store_result(zero_idx: int, res: TrackResult) -> TrackResult:
            with results_lock:
                results_by_idx[zero_idx] = res
            if res.status in ("done", "skipped"):
                _schedule_art(res.artwork_url or res.target.artwork_url or collection_artwork_url)
            return res

        try:
            # 1) Download track 1 FIRST with full bandwidth so real metadata is ready immediately.
            spinner_label = (
                f"[bold #ff7722]Downloading track 1/{total}…[/]"
                if total > 1
                else "[bold #ff7722]Downloading track…[/]"
            )
            with console.status(spinner_label, spinner="dots"):
                try:
                    first_res = engine._download_single(targets[0], is_playlist=is_playlist, is_recovery=False)
                except Exception as exc:
                    first_res = TrackResult(
                        target=targets[0],
                        status="failed",
                        error=clean_error_message(str(exc)),
                        error_kind="unknown",
                    )
            _store_result(0, first_res)

            # 2) Immediately launch tracks 2..N in parallel in the background!
            if dl_pool is not None and not interrupted and not engine._cancel.is_set():
                for zidx in range(1, total):
                    t = targets[zidx]
                    fut = dl_pool.submit(engine._download_single, t, is_playlist=is_playlist, is_recovery=False)

                    def _make_cb(i: int) -> Callable[[Future[TrackResult]], None]:
                        def _cb(f: Future[TrackResult]) -> None:
                            try:
                                r = f.result()
                            except Exception as exc:
                                r = TrackResult(
                                    target=targets[i],
                                    status="failed",
                                    error=clean_error_message(str(exc)),
                                    error_kind="unknown",
                                )
                            _store_result(i, r)

                        return _cb

                    fut.add_done_callback(_make_cb(zidx))
                    dl_futures[zidx] = fut

            # Pre-fetch track 1 artwork while initializing curses/terminal
            if first_res.status in ("done", "skipped"):
                _schedule_art(first_res.artwork_url or first_res.target.artwork_url or collection_artwork_url)

            def _poll_track(zero_idx: int) -> tuple[Literal["ready", "pending", "skip_failed"], Any]:
                with results_lock:
                    res = results_by_idx.get(zero_idx)
                if res is not None:
                    return ("ready", res) if res.status in ("done", "skipped") else ("skip_failed", None)
                fut = dl_futures.get(zero_idx)
                if fut is None:
                    return ("skip_failed", None)
                if not fut.done():
                    return ("pending", None)
                try:
                    res = fut.result()
                except Exception as exc:
                    res = TrackResult(
                        target=targets[zero_idx],
                        status="failed",
                        error=clean_error_message(str(exc)),
                        error_kind="unknown",
                    )
                _store_result(zero_idx, res)
                return ("ready", res) if res.status in ("done", "skipped") else ("skip_failed", None)

            def _on_confirm(
                zero_idx: int,  # noqa: ARG001
                item: Any,
                new_title: str,
                new_artist: str,
                original_title: str,
                original_artist: str,
            ) -> bool:
                raw_t = new_title.strip()
                dot = raw_t.rfind(".")
                if dot > 0 and raw_t[dot:].lower() in AUDIO_EXTENSIONS:
                    raw_t = raw_t[:dot].strip()
                raw_t = strip_bracketed_numbers(raw_t).strip()
                raw_a = new_artist.strip()

                title_changed = bool(raw_t) and raw_t != original_title
                artist_changed = raw_a != original_artist
                if not title_changed and not artist_changed:
                    return False

                final_t = raw_t if title_changed else original_title
                final_a = raw_a if artist_changed else original_artist
                fut = finalize_pool.submit(
                    engine.apply_track_rename,
                    item,
                    new_title=final_t,
                    new_artist=final_a,
                    is_playlist=is_playlist,
                )
                finalize_futures.append(fut)
                return True

            # 3) Run interactive rename UI while tracks 2..N download in the background
            if not interrupted and use_interactive_ui:
                if icat_cmd is not None:
                    proceed, renamed_count, _skipped = _rename_with_curses_kitty(
                        targets,
                        is_playlist=is_playlist,
                        collection_title=collection_title,
                        collection_artwork_url=collection_artwork_url,
                        icat_cmd=icat_cmd,
                        console=console,
                        poll_track=_poll_track,
                        get_art_path=_get_art_path,
                        on_confirm=_on_confirm,
                        prefetch_static_art=False,
                    )
                else:
                    proceed, renamed_count, _skipped = _rename_with_live_fallback(
                        targets,
                        is_playlist=is_playlist,
                        collection_title=collection_title,
                        console=console,
                        input_fn=input_fn,
                        artist_input_fn=artist_input_fn,
                        poll_track=_poll_track,
                        on_confirm=_on_confirm,
                    )
                if not proceed:
                    interrupted = True
                    engine.cancel()
            elif not use_interactive_ui:
                console.print(
                    "[bold yellow]![/] [yellow]--rename requires an interactive terminal; keeping original titles.[/yellow]"
                )

            # 4) Wait cleanly for any still-running background downloads
            pending = {zidx: fut for zidx, fut in dl_futures.items() if not fut.done()}
            if pending and not interrupted:
                if display is not None:
                    display.set_total(len(pending), collection_title)
                    with display:
                        for zidx in pending:
                            display.register_task(targets[zidx].task_id, targets[zidx].display_title)
                        rev = {fut: zidx for zidx, fut in pending.items()}
                        for fut in as_completed(rev):
                            zidx = rev[fut]
                            try:
                                r = fut.result()
                            except Exception as exc:
                                r = TrackResult(
                                    target=targets[zidx],
                                    status="failed",
                                    error=clean_error_message(str(exc)),
                                    error_kind="unknown",
                                )
                            _store_result(zidx, r)
                            display.finish_task(
                                r.target.task_id,
                                r.status if r.status in ("done", "skipped", "failed") else "failed",
                                title=r.target.display_title,
                                detail=r.error if r.status == "failed" else "",
                            )
                else:
                    with console.status(
                        f"[bold #ff7722]Finishing {len(pending)} background download(s)…[/]",
                        spinner="dots",
                    ):
                        for zidx, fut in pending.items():
                            try:
                                r = fut.result()
                            except Exception as exc:
                                r = TrackResult(
                                    target=targets[zidx],
                                    status="failed",
                                    error=clean_error_message(str(exc)),
                                    error_kind="unknown",
                                )
                            _store_result(zidx, r)
            elif dl_futures and interrupted:
                for fut in dl_futures.values():
                    fut.cancel()
                for zidx, fut in dl_futures.items():
                    if fut.done() and not fut.cancelled():
                        try:
                            _store_result(zidx, fut.result())
                        except Exception:
                            pass

            # 5) Wait for all queued rename + ffmpeg tag updates to finish
            for ffut in finalize_futures:
                try:
                    ffut.result()
                except Exception:
                    pass
        finally:
            if dl_pool is not None:
                dl_pool.shutdown(wait=not interrupted, cancel_futures=interrupted)
            finalize_pool.shutdown(wait=True)
            if art_pool is not None:
                art_pool.shutdown(wait=False, cancel_futures=True)
            engine.config.fragment_concurrency = prev_frag_conc

    # 6) Aggregate results in original track order + optional recovery pass
    def _record_result(res: TrackResult) -> None:
        if manifest is not None and res.status in ("done", "skipped") and res.filepath:
            key = res.target.archive_key or res.target.url
            manifest.record_track(
                key=key,
                entry_id=res.target.entry_id,
                url=res.target.url,
                title=res.target.title,
                uploader=res.target.uploader,
                filepath=res.filepath,
            )

    try:
        for zidx in range(total):
            res = results_by_idx.get(zidx)
            if res is None:
                if interrupted:
                    res = TrackResult(
                        target=targets[zidx],
                        status="failed",
                        error="cancelled",
                        error_kind="cancelled",
                    )
                else:
                    continue
            if res.status == "done":
                summary.succeeded += 1
                summary.results.append(res)
                _record_result(res)
            elif res.status == "skipped":
                summary.skipped += 1
                summary.results.append(res)
                _record_result(res)
            elif (
                is_playlist
                and engine.config.recovery_pass
                and res.error_kind not in ("permanent", "cancelled")
                and not interrupted
                and not engine._cancel.is_set()
            ):
                deferred_for_recovery.append(res)
            else:
                summary.failed += 1
                summary.results.append(res)
                summary.failed_items.append((res.target.display_title, res.error))

        if deferred_for_recovery and not interrupted and not engine._cancel.is_set():
            engine.display = display
            if display is not None:
                display.set_total(len(deferred_for_recovery), collection_title)
                display.set_recovery_pass(True)
                with display:
                    for prev_res in deferred_for_recovery:
                        if engine._cancel.is_set():
                            summary.failed += 1
                            summary.results.append(prev_res)
                            summary.failed_items.append((prev_res.target.display_title, "cancelled"))
                            continue
                        rec_res = engine._download_single(prev_res.target, is_playlist=True, is_recovery=True)
                        summary.results.append(rec_res)
                        if rec_res.status == "done":
                            summary.succeeded += 1
                            summary.recovered += 1
                            _record_result(rec_res)
                        elif rec_res.status == "skipped":
                            summary.skipped += 1
                            _record_result(rec_res)
                        else:
                            summary.failed += 1
                            summary.failed_items.append((rec_res.target.display_title, rec_res.error))
                            display.finish_task(prev_res.target.task_id, "failed", title=prev_res.target.display_title, detail=rec_res.error)
                display.set_recovery_pass(False)
            else:
                for prev_res in deferred_for_recovery:
                    rec_res = engine._download_single(prev_res.target, is_playlist=True, is_recovery=True)
                    summary.results.append(rec_res)
                    if rec_res.status == "done":
                        summary.succeeded += 1
                        summary.recovered += 1
                        _record_result(rec_res)
                    elif rec_res.status == "skipped":
                        summary.skipped += 1
                        _record_result(rec_res)
                    else:
                        summary.failed += 1
                        summary.failed_items.append((rec_res.target.display_title, rec_res.error))
    finally:
        engine.display = prev_display
        engine._playlist_folder_override = None
        signal.signal(signal.SIGINT, prev_sigint)
        if manifest is not None and manifest.tracks:
            try:
                manifest.save()
            except OSError:
                pass

    if renamed_count:
        label = "track" if renamed_count == 1 else "tracks"
        console.print(f"[bold #00e676]\U000f0e1e[/] Renamed {renamed_count} {label}.")

    summary.elapsed = time.monotonic() - started_at
    return summary, interrupted
