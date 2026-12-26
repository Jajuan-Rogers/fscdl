"""Interactive song renamer: Kitty curses floating pane with artwork + Rich Live fallback."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from rich.align import Align
from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.text import Text

from fscdl.artwork import _guess_image_ext, find_icat_command, is_kitty_terminal
from fscdl.utils import AUDIO_EXTENSIONS, sanitize_filename, strip_bracketed_numbers

KeyKind = Literal[
    "CHAR",
    "ENTER",
    "SHIFT_ENTER",
    "ESCAPE",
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

        # SS3 sequences (application cursor mode): ESC O D/C/H/F/M
        m_o = _SS3_RE.match(text)
        if m_o:
            ch = m_o.group(0)[-1]
            consumed = m_o.end()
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

        # Standard CSI sequences (arrows, Home, End, etc.)
        m_c = _CSI_GENERIC_RE.match(text)
        if m_c:
            seq = m_c.group(0)
            final = seq[-1]
            consumed = m_c.end()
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


def _read_key_posix(fd: int, resize_flag: list[bool] | None = None) -> KeyEvent:
    """Read a single KeyEvent from raw/cbreak POSIX stdin fd."""
    import select

    while True:
        if resize_flag and resize_flag[0]:
            resize_flag[0] = False
            return KeyEvent("RESIZE")
        try:
            ready, _, _ = select.select([fd], [], [], 0.1)
        except InterruptedError:
            if resize_flag and resize_flag[0]:
                resize_flag[0] = False
                return KeyEvent("RESIZE")
            continue
        if not ready:
            continue
        try:
            chunk = os.read(fd, 64)
        except InterruptedError:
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


def _read_key_windows() -> KeyEvent:
    """Read a single KeyEvent on Windows using msvcrt."""
    import msvcrt

    ch = msvcrt.getwch()
    if ch == "\x03":
        return KeyEvent("CTRL_C")
    if ch in ("\r", "\n"):
        return KeyEvent("ENTER")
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


def _rename_with_curses_kitty(
    targets: list[Any],
    *,
    is_playlist: bool,
    collection_title: str,
    collection_artwork_url: str | None,
    icat_cmd: list[str],
    console: Console,
) -> tuple[bool, int, int]:
    """Full floating-pane curses renamer with Kitty cover art.

    Returns ``(proceed_to_download, renamed_count, skipped_count)``.
    """
    import curses

    os.environ.setdefault("ESCDELAY", "25")
    renamed_count = 0
    skipped_count = 0
    proceed = True

    with tempfile.TemporaryDirectory(prefix="fscdl-rename-art-") as tmpdir:
        with console.status("[bold #ff7722]Loading artwork…[/]", spinner="dots"):
            art_map = prefetch_artwork_map(targets, Path(tmpdir), collection_artwork_url)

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

            # Adaptive palette (rich 256-color in Kitty, clean 16-color fallback)
            if curses.COLORS >= 256:
                curses.init_pair(1, 208, -1)   # border: SoundCloud orange
                curses.init_pair(2, 231, -1)   # title: crisp bright white
                curses.init_pair(3, 215, -1)   # artist: warm amber
                curses.init_pair(4, 244, -1)   # dim hints / meta
                curses.init_pair(5, 231, 236)  # input field: bright text on dark pill
                curses.init_pair(6, 48, -1)    # key hint green
                curses.init_pair(7, 81, -1)    # key hint cyan
                curses.init_pair(8, 221, -1)   # key hint gold
            else:
                curses.init_pair(1, curses.COLOR_YELLOW, -1)
                curses.init_pair(2, curses.COLOR_WHITE, -1)
                curses.init_pair(3, curses.COLOR_YELLOW, -1)
                curses.init_pair(4, curses.COLOR_WHITE, -1)
                curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLACK)
                curses.init_pair(6, curses.COLOR_GREEN, -1)
                curses.init_pair(7, curses.COLOR_CYAN, -1)
                curses.init_pair(8, curses.COLOR_YELLOW, -1)

            c_border = curses.color_pair(1)
            c_title = curses.color_pair(2) | curses.A_BOLD
            c_artist = curses.color_pair(3) | curses.A_BOLD
            c_dim = curses.color_pair(4)
            c_input = curses.color_pair(5)
            c_green = curses.color_pair(6) | curses.A_BOLD
            c_cyan = curses.color_pair(7) | curses.A_BOLD
            c_gold = curses.color_pair(8) | curses.A_BOLD

            fd = sys.stdin.fileno()
            total = len(targets)

            # Enable Kitty keyboard protocol for reliable Shift+Enter / Escape disambiguation
            sys.stdout.write(_KITTY_KBD_PUSH)
            sys.stdout.flush()
            signal.signal(signal.SIGWINCH, _on_winch)

            try:
                for idx, target in enumerate(targets, start=1):
                    original_clean = _clean_initial_stem(target)
                    buf = TextInputBuffer(original_clean)
                    art_url = getattr(target, "artwork_url", None) or collection_artwork_url
                    art_path = art_map.get(art_url) if art_url else None
                    counter_str = f"{idx}/{total}" if (is_playlist or total > 1) else ""
                    artist_str = (getattr(target, "uploader", "") or "").strip()

                    input_y = 0
                    input_x = 0
                    input_w = 10

                    def _render_input_line() -> None:
                        vis, cursor_col = buf.visible_slice(input_w)
                        padded = set_cell_size(vis, input_w)
                        try:
                            stdscr.addstr(input_y, input_x, padded, c_input)
                            stdscr.move(input_y, min(input_x + cursor_col, input_x + input_w - 1))
                            stdscr.refresh()
                        except curses.error:
                            pass

                    def _render_full_pane() -> None:
                        nonlocal input_y, input_x, input_w
                        curses.update_lines_cols()
                        scr_h, scr_w = stdscr.getmaxyx()

                        # Clear previous Kitty placement before redrawing pane
                        _kitty_clear_images()
                        stdscr.erase()

                        # Compute centered floating pane geometry
                        pane_w = max(36, min(68, scr_w - 4))
                        show_art = art_path is not None and scr_h >= 19 and pane_w >= 40
                        art_h = min(10, max(6, (scr_h - 14) // 2 + 4)) if show_art else 0
                        art_w = art_h * 2  # ~1:2 terminal cell aspect ratio -> square cover art
                        if show_art and art_w > pane_w - 8:
                            art_w = pane_w - 8
                            art_h = max(4, art_w // 2)

                        pane_h = (
                            1  # top border
                            + 1  # spacer
                            + (art_h + 2 if show_art else 0)  # artwork frame + spacer
                            + (1 if artist_str else 0)  # artist
                            + 1  # original title
                            + 1  # spacer
                            + 3  # rounded input box
                            + 1  # spacer
                            + 1  # keybind bar
                            + 1  # bottom border
                        )
                        pane_h = min(pane_h, max(9, scr_h - 1))
                        pane_w = min(pane_w, max(24, scr_w - 1))

                        top = max(0, (scr_h - pane_h) // 2)
                        left = max(0, (scr_w - pane_w) // 2)

                        # Outer floating pane border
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
                        inner_x = left + 2
                        inner_w = pane_w - 4

                        # Artwork placeholder area (drawn with kitten icat AFTER curses.doupdate)
                        art_rect: tuple[int, int, int, int] | None = None
                        if show_art and y + art_h + 5 < top + pane_h - 1:
                            art_x = left + (pane_w - art_w) // 2
                            art_y = y
                            art_rect = (art_x, art_y, art_w, art_h)
                            y += art_h + 2

                        # Artist name centered
                        if artist_str and y < top + pane_h - 6:
                            shown_artist = set_cell_size(artist_str, min(cell_len(artist_str), inner_w))
                            ax = left + max(2, (pane_w - cell_len(shown_artist)) // 2)
                            try:
                                stdscr.addstr(y, ax, shown_artist, c_artist)
                            except curses.error:
                                pass
                            y += 1

                        # Original track title centered
                        if y < top + pane_h - 5:
                            shown_orig = set_cell_size(original_clean, min(cell_len(original_clean), inner_w))
                            ox = left + max(2, (pane_w - cell_len(shown_orig)) // 2)
                            try:
                                stdscr.addstr(y, ox, shown_orig, c_title)
                            except curses.error:
                                pass
                            y += 2

                        # Rounded editable input box centered inside floating pane
                        box_w = min(inner_w - 2, max(20, pane_w - 8))
                        box_x = left + (pane_w - box_w) // 2
                        box_y = min(y, top + pane_h - 5)
                        _draw_rounded_box(stdscr, box_y, box_x, 3, box_w, c_cyan)

                        input_y = box_y + 1
                        input_x = box_x + 2
                        input_w = max(8, box_w - 4)

                        # Keybind hint row centered along bottom of pane
                        hint_y = top + pane_h - 2
                        hints = [
                            ("Enter", c_green),
                            (" next  •  ", c_dim),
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
                            compact = "Enter next • S-Enter skip • Esc stop"
                            cx = left + max(2, (pane_w - len(compact)) // 2)
                            try:
                                stdscr.addstr(hint_y, cx, compact[: pane_w - 4], c_dim)
                            except curses.error:
                                pass

                        # Flush curses frame FIRST so kitten icat draws cleanly on top!
                        stdscr.noutrefresh()
                        curses.doupdate()

                        if art_rect is not None and art_path is not None:
                            ax, ay, aw, ah = art_rect
                            _kitty_place_image(icat_cmd, art_path, x=ax, y=ay, width=aw, height=ah)

                        _render_input_line()

                    _render_full_pane()

                    while True:
                        ev = _read_key_posix(fd, resize_flag=resized)
                        if ev.kind == "RESIZE":
                            _render_full_pane()
                            continue
                        if ev.kind == "CTRL_C":
                            proceed = False
                            return
                        if ev.kind == "ESCAPE":
                            return
                        if ev.kind == "SHIFT_ENTER":
                            skipped_count += 1
                            break
                        if ev.kind == "ENTER":
                            if _apply_renamed_value(target, buf.text, original_clean):
                                renamed_count += 1
                            else:
                                skipped_count += 1
                            break
                        buf.apply(ev)
                        _render_input_line()
            finally:
                _kitty_clear_images()
                sys.stdout.write(_KITTY_KBD_POP + "\x1b[?25h")
                sys.stdout.flush()
                signal.signal(signal.SIGWINCH, prev_sigwinch)

        try:
            curses.wrapper(_run_curses)
        except KeyboardInterrupt:
            return False, renamed_count, skipped_count
        finally:
            _kitty_clear_images()
            signal.signal(signal.SIGWINCH, prev_sigwinch)

    return proceed, renamed_count, skipped_count


def _build_live_rename_view(
    *,
    idx: int,
    total: int,
    is_playlist: bool,
    original_clean: str,
    artist: str,
    buf: TextInputBuffer,
    width: int,
) -> Any:
    """Render the clean, simple non-Kitty Rich Live rename view (no cover art)."""
    box_w = max(24, min(64, width - 6))
    vis, cursor_col = buf.visible_slice(box_w)

    counter = f"[{idx}/{total}] " if (is_playlist or total > 1) else ""
    header = Text(no_wrap=True, overflow="ellipsis")
    if counter:
        header.append(counter, style="bold #00d7ff")
    if artist and artist.lower() not in original_clean.lower():
        header.append(f"{artist} - ", style="bold #ff9e2c")
    header.append(original_clean, style="bold white")

    # Editable text line with crisp visible cursor block
    before = vis[: _cursor_char_index(vis, cursor_col)]
    after = vis[_cursor_char_index(vis, cursor_col) :]
    input_line = Text(no_wrap=True, overflow="crop")
    input_line.append("› ", style="bold #00d7ff")
    input_line.append(before, style="bold white on grey23")
    if after:
        input_line.append(after[0], style="black on #00d7ff")
        input_line.append(after[1:], style="bold white on grey23")
    else:
        input_line.append(" ", style="black on #00d7ff")

    hints = Text(no_wrap=True, overflow="ellipsis")
    hints.append("Enter", style="bold #00e676")
    hints.append(" next  •  ", style="dim")
    hints.append("Shift+Enter", style="bold #00d7ff")
    hints.append(" skip  •  ", style="dim")
    hints.append("Esc", style="bold #ffd54f")
    hints.append(" stop", style="dim")

    return Group(
        Align.center(header),
        Align.center(input_line),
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
) -> tuple[bool, int, int]:
    """Simple Rich Live rename fallback for non-Kitty terminals (no cover art)."""
    renamed_count = 0
    skipped_count = 0
    total = len(targets)

    # Test / injected line-input mode
    if input_fn is not None:
        try:
            for idx, target in enumerate(targets, start=1):
                original_clean = _clean_initial_stem(target)
                label = f"[{idx}/{total}] " if is_playlist and total > 1 else ""
                artist = (getattr(target, "uploader", "") or "").strip()
                shown_artist = f"{artist} - " if (artist and artist.lower() not in original_clean.lower()) else ""
                console.print(f"  [dim]{label}[/dim][bold white]{escape(shown_artist + original_clean)}[/]")
                raw = input_fn("    New title: ").strip()
                if not raw:
                    skipped_count += 1
                    continue
                if is_playlist and total > 1 and raw.lower() == "q":
                    break
                if _apply_renamed_value(target, raw, original_clean):
                    renamed_count += 1
                    console.print(f"    [dim]→ will save as[/dim] [bold #00e676]{escape(target.custom_stem)}[/]")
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
            for idx, target in enumerate(targets, start=1):
                original_clean = _clean_initial_stem(target)
                artist = (getattr(target, "uploader", "") or "").strip()
                buf = TextInputBuffer(original_clean)

                while True:
                    live.update(
                        _build_live_rename_view(
                            idx=idx,
                            total=total,
                            is_playlist=is_playlist,
                            original_clean=original_clean,
                            artist=artist,
                            buf=buf,
                            width=console.width or 80,
                        )
                    )
                    ev = _read_key_posix(fd) if use_posix else _read_key_windows()
                    if ev.kind == "CTRL_C":
                        return False, renamed_count, skipped_count
                    if ev.kind == "ESCAPE":
                        return True, renamed_count, skipped_count
                    if ev.kind == "SHIFT_ENTER":
                        skipped_count += 1
                        break
                    if ev.kind == "ENTER":
                        if _apply_renamed_value(target, buf.text, original_clean):
                            renamed_count += 1
                        else:
                            skipped_count += 1
                        break
                    buf.apply(ev)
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
) -> bool:
    """Interactively rename tracks before downloading.

    - In **Kitty terminal** (with ``kitten icat`` available on POSIX): opens a
      centered ``curses`` floating pane showing the song's artwork and an
      editable text field pre-filled with the original filename. Clears and
      restores the terminal cleanly on exit.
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
        )

    if not proceed:
        console.print("[bold yellow]![/] Rename cancelled.")
        return False

    if renamed_count:
        label = "track" if renamed_count == 1 else "tracks"
        console.print(f"[bold #00e676]\U000f0e1e[/] Renamed {renamed_count} {label}.")
    return True
