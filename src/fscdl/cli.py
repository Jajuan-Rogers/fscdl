"""Command-line interface for fscdl."""

from __future__ import annotations

import argparse
import os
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
from fscdl.engine import DownloadEngine, resolve_authenticated_likes_url
from fscdl.renamer import rename_targets_interactive, rename_targets_with_downloads
from fscdl.ui import (
    DownloadDisplay,
    print_config_table,
    print_info_panel,
    print_summary,
)
from fscdl.utils import (
    looks_like_url,
    mask_secret,
    normalize_auth_token,
    normalize_url,
    resolve_output_target,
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


def _add_download_options(parser: argparse.ArgumentParser) -> None:
    """Attach shared download flags to both ``get`` and ``likes`` subcommands."""
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="Output directory or file path (overrides default_output in config).",
    )
    parser.add_argument(
        "-f", "--format",
        dest="audio_format",
        default=None,
        choices=VALID_AUDIO_FORMATS,
        help="Audio format (default: config value, usually 'best' for lossless speed).",
    )
    parser.add_argument(
        "-q", "--quality",
        dest="audio_quality",
        default=None,
        help="Conversion quality passed to ffmpeg (0 = best VBR, or e.g. 320K).",
    )
    parser.add_argument(
        "-j", "--jobs",
        dest="concurrency",
        type=_parse_jobs,
        default=None,
        help="Concurrent playlist downloads (0 or 'all' = all tracks in parallel, default: all).",
    )
    parser.add_argument(
        "--fragments",
        dest="fragment_concurrency",
        type=int,
        default=None,
        help="Concurrent HLS fragment downloads per track (default: 8).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=None,
        help="Max retries per strategy before fallback (default: 5).",
    )
    parser.add_argument(
        "--template",
        dest="filename_template",
        default=None,
        help="yt-dlp filename template (e.g. '%%(uploader)s - %%(title)s.%%(ext)s').",
    )
    parser.add_argument(
        "--subfolder",
        dest="playlist_subfolder",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Place playlists inside a named subfolder.",
    )
    parser.add_argument(
        "--metadata",
        dest="embed_metadata",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed ID3/audio metadata tags (requires ffmpeg).",
    )
    parser.add_argument(
        "--thumbnail",
        dest="embed_thumbnail",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed cover artwork thumbnail (requires ffmpeg).",
    )
    parser.add_argument(
        "--artwork",
        dest="kitty_artwork",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Display track artwork with artist/title in Kitty terminal after download.",
    )
    parser.add_argument(
        "--archive",
        dest="use_archive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Track completed IDs in archive file to skip re-downloads instantly.",
    )
    parser.add_argument(
        "--archive-file",
        default=None,
        help="Custom path to the download archive file.",
    )
    parser.add_argument(
        "--recovery",
        dest="recovery_pass",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run a second sequential recovery pass for failed playlist tracks.",
    )
    parser.add_argument(
        "--token",
        dest="auth_token",
        default=None,
        help="SoundCloud OAuth auth token (or set FSCDL_AUTH_TOKEN / `fscdl config set token`).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Download only the first N tracks from a playlist or likes collection.",
    )
    parser.add_argument(
        "--cookies",
        dest="cookies_file",
        default=None,
        help="Path to a Netscape-format cookies.txt file.",
    )
    parser.add_argument(
        "--cookies-from-browser",
        dest="cookies_from_browser",
        default=None,
        help="Load cookies from browser (e.g. chrome, firefox, edge, brave).",
    )
    parser.add_argument(
        "--rate-limit",
        default=None,
        help="Limit download speed (e.g. 5M, 800K).",
    )
    parser.add_argument(
        "--diff",
        dest="diff_mode",
        action="store_true",
        default=False,
        help="Check saved dir and download only missing/new tracks from a playlist or likes.",
    )
    parser.add_argument(
        "--rename",
        action="store_true",
        default=False,
        help="Download track 1 first, download the rest in the background, and interactively edit title & artist.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Re-download and overwrite existing files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Resolve track(s) without downloading anything.",
    )
    parser.add_argument(
        "--failed-file",
        default=None,
        help="Write any failed track URLs/reasons to this file.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress live progress and non-error output.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        default=False,
        help="Show skipped tracks and extra recovery details.",
    )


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
            "  fscdl get https://soundcloud.com/artist/track -o ~/Music/song.m4a\n"
            "  fscdl diff https://soundcloud.com/artist/sets/album\n"
            "  fscdl config set token <YOUR_OAUTH_TOKEN>\n"
            "  fscdl likes -o ~/Music/Likes\n"
            "  fscdl likes --diff\n"
            "  fscdl config output ~/Music/SoundCloud\n"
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
    _add_download_options(p_get)

    # ---- diff ----
    p_diff = sub.add_parser(
        "diff",
        help="Download only new/missing tracks from a playlist compared to your saved dir.",
        description=(
            "Check the configured output directory (or -o) for an existing playlist using "
            "fast .fscdl-playlist.json manifests and download only the missing tracks in parallel."
        ),
    )
    p_diff.add_argument("link", help="Playlist, set, or likes URL to sync.")
    _add_download_options(p_diff)

    # ---- likes ----
    p_likes = sub.add_parser(
        "likes",
        help="Download your liked SoundCloud tracks using an OAuth auth token.",
        description=(
            "Resolve the authenticated user's SoundCloud likes via /me and download them. "
            "Provide an OAuth token with --token, FSCDL_AUTH_TOKEN, or `fscdl config set token <TOKEN>`."
        ),
    )
    _add_download_options(p_likes)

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
    p_cfg_set.add_argument("key", help="Setting name (e.g. output, token, format, jobs, retries).")
    p_cfg_set.add_argument("value", help="New value for the setting.")

    p_cfg_get = cfg_sub.add_parser("get", help="Print the value of a single config key.")
    p_cfg_get.add_argument("key", help="Setting name (e.g. output, token, format, jobs).")

    # ---- info ----
    p_info = sub.add_parser(
        "info",
        help="Inspect track or playlist metadata without downloading.",
    )
    p_info.add_argument("link", help="URL to inspect.")

    return parser


def _apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    """Overlay explicit CLI flags (and FSCDL_AUTH_TOKEN env var) onto loaded config without mutating disk."""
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

    cli_token = getattr(args, "auth_token", None)
    env_token = os.environ.get("FSCDL_AUTH_TOKEN")
    if cli_token is not None:
        data["auth_token"] = normalize_auth_token(cli_token)
    elif env_token:
        data["auth_token"] = normalize_auth_token(env_token)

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
        shown = "not set" if val is None else (mask_secret(val) if key == "auth_token" else val)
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
    raw_output = (args.output or "").strip() or (cfg.default_output or "").strip()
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

    # Resolve `soundcloud.com/you/likes` automatically when an auth token is available
    norm_link = normalize_url(args.link)
    if norm_link.lower().rstrip("/") == "https://soundcloud.com/you/likes":
        if not cfg.auth_token:
            console.print(
                "[bold #ff5252]✗[/] An auth token is required for [cyan]soundcloud.com/you/likes[/].\n"
                "  Save one with [bold white]fscdl config set token <YOUR_OAUTH_TOKEN>[/] "
                "or pass [cyan]--token <TOKEN>[/]."
            )
            return 2
        try:
            with console.status("[bold #ff7722]Resolving liked tracks…[/]", spinner="dots"):
                resolved_url, username = resolve_authenticated_likes_url(cfg.auth_token)
            if username and not args.quiet:
                console.print(f"[bold #00e676]✓[/] Found likes for [bold white]{username}[/]")
            args.link = resolved_url
        except Exception as exc:
            console.print(f"[bold #ff5252]✗[/] {exc}")
            return 1

    # If --rename, --limit, or --diff is requested, probe before starting Rich Live
    pre_resolved = None
    diff_mode = bool(getattr(args, "diff_mode", False))
    limit = getattr(args, "limit", None)
    if diff_mode or getattr(args, "rename", False) or (limit is not None and limit > 0):
        from rich.markup import escape

        from fscdl.artwork import extract_artwork_url
        from fscdl.manifest import diff_playlist_targets, find_existing_playlist_folder

        try:
            with console.status("[bold #ff7722]Fetching track info…[/]", spinner="dots"):
                info = engine.probe(args.link)
        except Exception as exc:
            console.print(f"[bold #ff5252]✗[/] Could not fetch track info: {exc}")
            return 1

        collection_title, targets, is_playlist = engine._build_targets(args.link, info)
        pl_id = str(info["id"]) if is_playlist and info.get("id") is not None else None
        pl_url = normalize_url(info.get("webpage_url") or args.link) if is_playlist else None

        if limit is not None and limit > 0:
            targets = targets[:limit]
            total_limited = len(targets)
            for idx, t in enumerate(targets, start=1):
                t.playlist_count = total_limited
                if t.playlist_index is None:
                    t.playlist_index = idx
        if not targets:
            console.print("[bold yellow]![/] No downloadable tracks found.")
            return 0

        existing_folder: Path | None = None
        if diff_mode and is_playlist:
            existing_folder, manifest = find_existing_playlist_folder(
                output_dir,
                playlist_url=pl_url or "",
                playlist_id=pl_id,
                playlist_title=collection_title,
            )
            missing, present = diff_playlist_targets(targets, existing_folder, manifest)
            if existing_folder is not None and not missing:
                if not args.quiet:
                    console.print(
                        f"[bold #00e676]\U000f0e1e[/] [bold white]{escape(collection_title)}[/] "
                        f"is up to date [dim]({len(present)}/{len(targets)} tracks in {escape(str(existing_folder))})[/dim]"
                    )
                return 0
            if not args.quiet:
                if existing_folder is not None:
                    console.print(
                        f"[bold #00d7ff]↻[/] [bold white]{escape(collection_title)}[/]: "
                        f"{len(present)} already present, [bold #ffd54f]{len(missing)} missing[/] "
                        f"[dim]→ {escape(str(existing_folder))}[/dim]"
                    )
                else:
                    console.print(
                        f"[bold yellow]![/] [yellow]{escape(collection_title)} not found in "
                        f"{escape(str(output_dir))} — downloading all {len(missing)} tracks.[/yellow]"
                    )
            if args.dry_run:
                for t in missing:
                    console.print(f"  [dim]missing:[/dim] {escape(t.display_title)}")
                return 0
            targets = missing

        if getattr(args, "rename", False):
            if args.dry_run:
                if not rename_targets_interactive(
                    targets,
                    is_playlist=is_playlist,
                    collection_title=collection_title,
                    collection_artwork_url=extract_artwork_url(info),
                    console=console,
                ):
                    return 130
                pre_resolved = (
                    collection_title,
                    targets,
                    is_playlist,
                    extract_artwork_url(info),
                    pl_url,
                    pl_id,
                    existing_folder,
                )
            else:
                summary, interrupted = rename_targets_with_downloads(
                    engine,
                    targets,
                    is_playlist=is_playlist,
                    collection_title=collection_title,
                    console=console,
                    display=display,
                    collection_artwork_url=extract_artwork_url(info),
                    playlist_url=pl_url,
                    playlist_id=pl_id,
                    target_folder_override=existing_folder,
                )
                if interrupted:
                    console.print("[bold yellow]![/] Download interrupted — partial files kept for resume.")
                    return 130
                if args.failed_file and summary.failed_items:
                    fail_path = Path(args.failed_file).expanduser()
                    fail_path.parent.mkdir(parents=True, exist_ok=True)
                    fail_lines = [f"{name}\t{reason}" for name, reason in summary.failed_items]
                    fail_path.write_text("\n".join(fail_lines) + "\n", encoding="utf-8")
                if cfg.kitty_artwork and not args.quiet:
                    _show_finished_artwork(summary, console)
                print_summary(
                    console,
                    succeeded=summary.succeeded,
                    skipped=summary.skipped,
                    failed=summary.failed,
                    recovered=summary.recovered,
                    elapsed=summary.elapsed,
                    output_dir=str(summary.output_dir),
                    failed_items=summary.failed_items,
                    quiet=args.quiet,
                )
                return summary.exit_code
        else:
            pre_resolved = (
                collection_title,
                targets,
                is_playlist,
                extract_artwork_url(info),
                pl_url,
                pl_id,
                existing_folder,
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
            if pre_resolved is not None:
                c_title, targets, is_pl, c_art, pl_url, pl_id, folder_override = pre_resolved
                summary = engine.download_targets(
                    c_title,
                    targets,
                    is_playlist=is_pl,
                    collection_artwork_url=c_art,
                    playlist_url=pl_url,
                    playlist_id=pl_id,
                    target_folder_override=folder_override,
                )
            else:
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

    if cfg.kitty_artwork and not args.quiet and not args.dry_run and not display.playlist_rendered_kitty and not display.playlist_view_active:
        _show_finished_artwork(summary, console)

    if not display.playlist_view_active:
        print_summary(
            console,
            succeeded=summary.succeeded,
            skipped=summary.skipped,
            failed=summary.failed,
            recovered=summary.recovered,
            elapsed=summary.elapsed,
            output_dir=str(summary.output_dir),
            failed_items=summary.failed_items,
            quiet=args.quiet,
        )
    return summary.exit_code


def _handle_likes(args: argparse.Namespace, console: Console) -> int:
    cfg, warning = ensure_platform_config()
    if warning and not args.quiet:
        console.print(f"[bold yellow]![/] {warning}")

    cfg = _apply_cli_overrides(cfg, args)
    if not cfg.auth_token:
        console.print(
            "[bold #ff5252]✗[/] No SoundCloud auth token configured.\n"
            "  Grab your [cyan]oauth_token[/] cookie value from soundcloud.com in your browser DevTools, then either:\n"
            "  [bold white]fscdl config set token <YOUR_OAUTH_TOKEN>[/]\n"
            "  [dim]or pass[/dim] [bold white]fscdl likes --token <YOUR_OAUTH_TOKEN>[/]"
        )
        return 2

    try:
        with console.status("[bold #ff7722]Resolving liked tracks…[/]", spinner="dots"):
            likes_url, username = resolve_authenticated_likes_url(cfg.auth_token)
    except Exception as exc:
        console.print(f"[bold #ff5252]✗[/] {exc}")
        return 1

    if username and not args.quiet:
        console.print(f"[bold #00e676]✓[/] Found likes for [bold white]{username}[/]")

    args.link = likes_url
    return _handle_get(args, console)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``fscdl`` command."""
    args_list = list(sys.argv[1:] if argv is None else argv)

    # Convenience: allow `fscdl <URL> [-o ...]` as shorthand for `fscdl get <URL> [-o ...]`
    if args_list and not args_list[0].startswith("-") and args_list[0] not in {"get", "diff", "likes", "config", "info"}:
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
    if args.command == "diff":
        args.diff_mode = True
        return _handle_get(args, console)
    if args.command == "likes":
        return _handle_likes(args, console)
    if args.command == "config":
        return _handle_config(args, console)
    if args.command == "info":
        return _handle_info(args, console)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
