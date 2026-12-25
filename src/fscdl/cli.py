"""Command-line interface for fscdl."""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path
from typing import Sequence

from rich.console import Console

from fscdl import __version__
from fscdl.artwork import display_kitty_artwork
from fscdl.config import (
    VALID_AUDIO_FORMATS,
    Config,
    ensure_platform_config,
    get_config_path,
    reset_config,
    set_config_value,
)
from fscdl.engine import DownloadEngine
from fscdl.ui import (
    DownloadDisplay,
    print_config_table,
    print_info_panel,
    print_summary,
)
from fscdl.utils import looks_like_url, resolve_output_target


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fscdl",
        description=(
            "Fast, ultra-robust SoundCloud downloader powered by yt-dlp "
            "with single-line Rich Live progress bars."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  fscdl get https://soundcloud.com/artist/track -o ~/Music\n"
            "  fscdl get https://soundcloud.com/artist/sets/album -o ~/Music/albums\n"
            "  fscdl get https://soundcloud.com/artist/track -o ~/Music/song.mp3\n"
            "  fscdl get https://soundcloud.com/artist/track -o ~/Music/song.m4a\n"
            "  fscdl config output ~/Music/SoundCloud\n"
            "  fscdl get https://soundcloud.com/artist/track\n"
            "  fscdl config set concurrency 6\n"
            "  fscdl config show\n"
        ),
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"fscdl {__version__}",
    )

    sub = parser.add_subparsers(dest="command", metavar="command")

    # ---- get ----
    p_get = sub.add_parser(
        "get",
        help="Download a track, playlist, likes, or artist page.",
        description="Download audio from a URL using fscdl's fast resilient yt-dlp engine.",
    )
    p_get.add_argument("link", help="SoundCloud (or yt-dlp supported) URL to download.")
    p_get.add_argument(
        "-o", "--output",
        default=None,
        help="Output directory or file path (overrides default_output in config).",
    )
    p_get.add_argument(
        "-f", "--format",
        dest="audio_format",
        default=None,
        choices=VALID_AUDIO_FORMATS,
        help="Audio format (default: config value, usually 'best' for lossless speed).",
    )
    p_get.add_argument(
        "-q", "--quality",
        dest="audio_quality",
        default=None,
        help="Conversion quality passed to ffmpeg (0 = best VBR, or e.g. 320K).",
    )
    def _parse_jobs(raw: str) -> int:
        low = raw.strip().lower()
        if low in ("all", "max", "auto", "unlimited"):
            return 0
        try:
            val = int(low)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Expected integer or 'all', got {raw!r}") from exc
        if val < 0:
            raise argparse.ArgumentTypeError("Jobs must be >= 0 (use 0 or 'all' for all tracks in parallel).")
        return val

    p_get.add_argument(
        "-j", "--jobs",
        dest="concurrency",
        type=_parse_jobs,
        default=None,
        help="Concurrent playlist downloads (0 or 'all' = all tracks in parallel, default: all).",
    )
    p_get.add_argument(
        "--fragments",
        dest="fragment_concurrency",
        type=int,
        default=None,
        help="Concurrent HLS fragment downloads per track (default: 8).",
    )
    p_get.add_argument(
        "--retries",
        type=int,
        default=None,
        help="Max retries per strategy before fallback (default: 5).",
    )
    p_get.add_argument(
        "--template",
        dest="filename_template",
        default=None,
        help="yt-dlp filename template (e.g. '%%(uploader)s - %%(title)s.%%(ext)s').",
    )
    p_get.add_argument(
        "--subfolder",
        dest="playlist_subfolder",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Place playlists inside a named subfolder.",
    )
    p_get.add_argument(
        "--metadata",
        dest="embed_metadata",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed ID3/audio metadata tags (requires ffmpeg).",
    )
    p_get.add_argument(
        "--thumbnail",
        dest="embed_thumbnail",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed cover artwork thumbnail (requires ffmpeg).",
    )
    p_get.add_argument(
        "--artwork",
        dest="kitty_artwork",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Display track artwork with artist/title in Kitty terminal after download.",
    )
    p_get.add_argument(
        "--archive",
        dest="use_archive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Track completed IDs in archive file to skip re-downloads instantly.",
    )
    p_get.add_argument(
        "--archive-file",
        default=None,
        help="Custom path to the download archive file.",
    )
    p_get.add_argument(
        "--recovery",
        dest="recovery_pass",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run a second sequential recovery pass for failed playlist tracks.",
    )
    p_get.add_argument(
        "--cookies",
        dest="cookies_file",
        default=None,
        help="Path to a Netscape-format cookies.txt file.",
    )
    p_get.add_argument(
        "--cookies-from-browser",
        dest="cookies_from_browser",
        default=None,
        help="Load cookies from browser (e.g. chrome, firefox, edge, brave).",
    )
    p_get.add_argument(
        "--rate-limit",
        default=None,
        help="Limit download speed (e.g. 5M, 800K).",
    )
    p_get.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Re-download and overwrite existing files.",
    )
    p_get.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Resolve track(s) without downloading anything.",
    )
    p_get.add_argument(
        "--failed-file",
        default=None,
        help="Write any failed track URLs/reasons to this file.",
    )
    p_get.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress live progress and non-error output.",
    )
    p_get.add_argument(
        "-v", "--verbose",
        action="store_true",
        default=False,
        help="Show skipped tracks and extra recovery details.",
    )

    # ---- config ----
    p_cfg = sub.add_parser(
        "config",
        help="View or update persistent fscdl settings.",
        description=(
            "Manage persistent fscdl settings "
            "(Linux/macOS: ~/.config/fscdl/fscdl.json, Windows: %APPDATA%\\fscdl\\fscdl.json)."
        ),
    )
    cfg_sub = p_cfg.add_subparsers(dest="config_command", metavar="action")

    cfg_sub.add_parser("show", help="Show all current settings (default action).")
    cfg_sub.add_parser("path", help="Print the path to the config file.")
    cfg_sub.add_parser("reset", help="Reset config file to default values.")

    p_cfg_out = cfg_sub.add_parser(
        "output",
        help="Set the default output filepath/directory.",
    )
    p_cfg_out.add_argument("value", help="Default directory (or 'none' to unset).")

    p_cfg_set = cfg_sub.add_parser("set", help="Set a config key to a value.")
    p_cfg_set.add_argument("key", help="Setting name (e.g. output, format, jobs, retries).")
    p_cfg_set.add_argument("value", help="New value for the setting.")

    p_cfg_get = cfg_sub.add_parser("get", help="Print the value of a single config key.")
    p_cfg_get.add_argument("key", help="Setting name (e.g. output, format, jobs).")

    # ---- info ----
    p_info = sub.add_parser(
        "info",
        help="Inspect track or playlist metadata without downloading.",
    )
    p_info.add_argument("link", help="URL to inspect.")

    return parser


def _apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    """Overlay explicit CLI flags onto loaded config without mutating disk."""
    data = cfg.to_dict()
    for field_name in (
        "audio_format",
        "audio_quality",
        "concurrency",
        "fragment_concurrency",
        "retries",
        "filename_template",
        "playlist_subfolder",
        "embed_metadata",
        "embed_thumbnail",
        "kitty_artwork",
        "use_archive",
        "archive_file",
        "recovery_pass",
        "cookies_file",
        "cookies_from_browser",
        "rate_limit",
    ):
        val = getattr(args, field_name, None)
        if val is not None:
            data[field_name] = val

    if getattr(args, "overwrite", False):
        data["overwrite"] = True
        data["skip_existing"] = False

    return Config(**data)


def _ensure_directory(target_dir: Path, console: Console, *, quiet: bool = False) -> bool:
    """Create ``target_dir`` (and parents) if missing, printing a yellow notice when created."""
    from rich.markup import escape

    existed = target_dir.exists()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        console.print(f"[bold #ff5252]✗[/] Could not create directory {escape(str(target_dir))}: {exc}")
        return False
    if not existed and not quiet:
        console.print(
            f"[bold yellow]![/] [yellow]Directory {escape(str(target_dir))} did not exist — created it.[/yellow]"
        )
    return True


def _handle_config(args: argparse.Namespace, console: Console) -> int:
    action = args.config_command or "show"
    cfg_path = get_config_path()

    if action == "path":
        print(cfg_path)
        return 0

    if action == "show":
        cfg, warning = ensure_platform_config(cfg_path)
        if warning:
            console.print(f"[bold yellow]![/] {warning}")
        print_config_table(console, cfg.to_dict(), str(cfg_path))
        return 0

    if action == "reset":
        cfg, saved = reset_config(cfg_path)
        console.print(f"[bold #00e676]✓[/] Reset config to defaults at [dim]{saved}[/dim]")
        return 0

    if action == "output":
        try:
            key, val, saved = set_config_value("default_output", args.value, cfg_path)
        except ValueError as exc:
            console.print(f"[bold #ff5252]✗[/] {exc}")
            return 2
        if val is None:
            console.print(f"[bold #00e676]✓[/] Cleared [cyan]{key}[/] in [dim]{saved}[/dim]")
        else:
            target_dir, _, _ = resolve_output_target(val)
            if not _ensure_directory(target_dir, console):
                return 1
            console.print(f"[bold #00e676]✓[/] Default output set to [bold white]{val}[/] [dim]({saved})[/dim]")
        return 0

    if action == "set":
        try:
            key, val, saved = set_config_value(args.key, args.value, cfg_path)
        except ValueError as exc:
            console.print(f"[bold #ff5252]✗[/] {exc}")
            return 2
        if key == "default_output" and val is not None:
            target_dir, _, _ = resolve_output_target(val)
            if not _ensure_directory(target_dir, console):
                return 1
        shown = "not set" if val is None else val
        console.print(f"[bold #00e676]✓[/] Set [cyan]{key}[/] = [bold white]{shown}[/] [dim]({saved})[/dim]")
        return 0

    if action == "get":
        from fscdl.config import resolve_key

        try:
            canonical = resolve_key(args.key)
        except ValueError as exc:
            console.print(f"[bold #ff5252]✗[/] {exc}")
            return 2
        cfg, _ = ensure_platform_config(cfg_path)
        value = getattr(cfg, canonical)
        if value is None:
            return 1
        print(value)
        return 0

    return 2


def _handle_info(args: argparse.Namespace, console: Console) -> int:
    cfg, warning = ensure_platform_config()
    if warning:
        console.print(f"[bold yellow]![/] {warning}")

    engine = DownloadEngine(cfg, output_dir=Path.cwd())
    try:
        with console.status("[bold #ff7722]Fetching metadata…[/]", spinner="dots"):
            info = engine.probe(args.link)
    except Exception as exc:
        console.print(f"[bold #ff5252]✗[/] Could not fetch info: {exc}")
        return 1

    print_info_panel(console, info)
    return 0


def _show_finished_artwork(summary, console: Console) -> None:
    """Display compact Kitty artwork beside artist/title for the completed download."""
    done_results = [r for r in summary.results if r.status in ("done", "skipped")]
    if not done_results:
        return

    if summary.is_playlist and len(done_results) > 1:
        art_url = summary.collection_artwork_url or next(
            (r.artwork_url for r in done_results if r.artwork_url), None
        )
        if art_url:
            display_kitty_artwork(
                title=summary.collection_title or "Playlist",
                artist=f"{summary.succeeded} downloaded"
                + (f" · {summary.skipped} skipped" if summary.skipped else ""),
                artwork_url=art_url,
                extra_label="playlist",
                console=console,
            )
        return

    res = done_results[0]
    if not res.artwork_url:
        return
    ext = Path(res.filepath).suffix.lstrip(".") if res.filepath else None
    display_kitty_artwork(
        title=res.target.title or res.target.display_title,
        artist=res.target.uploader or "",
        artwork_url=res.artwork_url,
        duration=res.duration,
        fmt=ext,
        console=console,
    )


def _handle_get(args: argparse.Namespace, console: Console) -> int:
    cfg, warning = ensure_platform_config()
    if warning and not args.quiet:
        console.print(f"[bold yellow]![/] {warning}")

    cfg = _apply_cli_overrides(cfg, args)

    # Determine output path from -o or saved config default_output
    raw_output = args.output if args.output is not None else cfg.default_output
    if not raw_output:
        console.print(
            "[bold #ff5252]✗[/] No output path specified and no default is configured.\n"
            "  Pass [cyan]-o <path>[/] or save a default once with:\n"
            "  [bold white]fscdl config output ~/Music/SoundCloud[/]"
        )
        return 2

    output_dir, custom_stem, inferred_format = resolve_output_target(raw_output)
    if inferred_format and args.audio_format is None and inferred_format in VALID_AUDIO_FORMATS:
        cfg.audio_format = inferred_format

    if not _ensure_directory(output_dir, console, quiet=args.quiet):
        return 1

    display = DownloadDisplay(
        console=console,
        total_items=1,
        collection_title=args.link,
        quiet=args.quiet,
        verbose=args.verbose,
    )
    engine = DownloadEngine(
        cfg,
        output_dir=output_dir,
        custom_stem=custom_stem,
        display=display,
        dry_run=args.dry_run,
    )

    # Clean Ctrl+C handling: signal workers, restore terminal cleanly
    interrupted = False
    prev_handler = signal.getsignal(signal.SIGINT)

    def _on_sigint(signum, frame) -> None:  # noqa: ARG001
        nonlocal interrupted
        interrupted = True
        engine.cancel()

    signal.signal(signal.SIGINT, _on_sigint)
    try:
        with display:
            summary = engine.download_url(args.link)
    finally:
        signal.signal(signal.SIGINT, prev_handler)

    if interrupted:
        console.print("[bold yellow]![/] Download interrupted — partial files kept for resume.")
        return 130

    if args.failed_file and summary.failed_items:
        fail_path = Path(args.failed_file).expanduser()
        fail_path.parent.mkdir(parents=True, exist_ok=True)
        fail_lines = [f"{name}\t{reason}" for name, reason in summary.failed_items]
        fail_path.write_text("\n".join(fail_lines) + "\n", encoding="utf-8")

    if cfg.kitty_artwork and not args.quiet and not args.dry_run:
        _show_finished_artwork(summary, console)

    print_summary(
        console,
        succeeded=summary.succeeded,
        skipped=summary.skipped,
        failed=summary.failed,
        recovered=summary.recovered,
        elapsed=summary.elapsed,
        output_dir=str(output_dir),
        failed_items=summary.failed_items,
        quiet=args.quiet,
    )
    return summary.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``fscdl`` command."""
    args_list = list(sys.argv[1:] if argv is None else argv)

    # Convenience: allow `fscdl <URL> [-o ...]` as shorthand for `fscdl get <URL> [-o ...]`
    if args_list and not args_list[0].startswith("-") and args_list[0] not in {"get", "config", "info"}:
        if looks_like_url(args_list[0]):
            args_list = ["get", *args_list]

    parser = _build_parser()
    if not args_list:
        parser.print_help()
        return 0

    args = parser.parse_args(args_list)
    console = Console()

    if args.command == "get":
        return _handle_get(args, console)
    if args.command == "config":
        return _handle_config(args, console)
    if args.command == "info":
        return _handle_info(args, console)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
