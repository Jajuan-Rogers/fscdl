# fscdl

**Fast SoundCloud Downloader** — a modern, faster, and dramatically more resilient alternative to `scdl`, built on [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) and [`rich`](https://github.com/Textualize/rich) with colorful **single-line `Live` progress bars**.

## Features

- **Single-line Rich `Live` progress bars** — crisp thin gradient bars (`━`/`╸`/`─`) placed right next to each track or playlist name and kept strictly on one line using terminal cell-width clamping (even with long, emoji, or CJK track titles and narrow terminals).
- **Blazing fast** — flat playlist extraction starts downloading immediately, **all playlist songs download in parallel** by default (`concurrency: 0`, auto-capped safely at 64 workers on huge collections with shared HTTP 429 cooldown + recovery pass), concurrent HLS fragment downloads (`--fragments 8`), and 10 MB chunked transfers.
- **Built to never drop a download**:
  - Smart error classification (`rate_limit`, `stale_url`, `transient`, `postprocess`, `format`, `permanent`)
  - Exponential backoff + jitter retries with shared HTTP 429 cooldown across workers
  - Automatic fallback cascade: preferred format → drop thumbnail → raw audio (no ffmpeg failure) → progressive/HLS MP3 → any available stream
  - Audio file salvaging if postprocessing/tagging fails after downloading
  - Automatic sequential **Recovery Pass** for stubborn playlist tracks after the fast parallel pass
  - `.part` resuming & clean `Ctrl+C` terminal restoration
- **Persistent JSON config** with automatic first-use OS & Linux distro detection:
  - Linux: `$XDG_CONFIG_HOME/fscdl/fscdl.json` (defaults to `~/.config/fscdl/fscdl.json`)
  - macOS: `~/.config/fscdl/fscdl.json`
  - Windows: `%APPDATA%\fscdl\fscdl.json`
- **Clean filenames automatically** — strips random bracketed numeric IDs (like `[1234567890]`) left by `scdl`/`yt-dlp`, while preserving years (`[2024]`) and text tags (`[Remix]`).
- **Kitty terminal artwork preview** — displays compact album artwork with `kitten icat` and cleanly aligned **Title**, **Artist**, and format/duration right beside it after a download completes (disable with `--no-artwork` or `fscdl config set kitty_artwork false`).
- **Simple CLI** — `fscdl get <LINK> -o <OUTPUT_FP>` (or omit `-o` after setting a default).

## Install

```bash
# With uv (recommended)
uv tool install .

# Or with pip
pip install -e .
```

Optional: install `ffmpeg` for format transcoding (`-f mp3`, `-f flac`, etc.), metadata tagging, and cover artwork embedding. Without `ffmpeg`, `fscdl` automatically saves the native highest-quality audio stream cleanly.

## Usage

### Download a track or playlist

```bash
# Explicit output directory
fscdl get https://soundcloud.com/artist/track -o ~/Music

# Explicit output file path (infers format from extension, e.g. .mp3 or .m4a)
fscdl get https://soundcloud.com/artist/track -o ~/Music/song.mp3
fscdl get https://soundcloud.com/artist/track -o ~/Music/song.m4a

# Download a full playlist or artist page concurrently
fscdl get https://soundcloud.com/artist/sets/album -o ~/Music/albums -j 6

# Shorthand (auto-detects URL)
fscdl https://soundcloud.com/artist/track -o ~/Music
```

### Set a default output filepath (`~/.config/fscdl/fscdl.json`)

```bash
fscdl config output ~/Music/SoundCloud

# Now you can omit -o anytime:
fscdl get https://soundcloud.com/artist/track
```

### Manage config

```bash
fscdl config show                  # View all settings
fscdl config path                  # Print ~/.config/fscdl/fscdl.json
fscdl config set format mp3        # Set default audio format
fscdl config set jobs 6            # Set default concurrency
fscdl config set archive true      # Enable download archive for instant skips
fscdl config get output            # Print a single setting
fscdl config reset                 # Restore defaults
```

### Download liked music with an OAuth auth token

Grab your `oauth_token` cookie value from `soundcloud.com` in your browser DevTools, then either save it once or pass it inline:

```bash
# Save once (stored with owner-only 0600 permissions and masked in `config show`)
fscdl config set token <YOUR_OAUTH_TOKEN>
fscdl likes -o ~/Music/Likes

# Or pass per-run via flag or environment variable
fscdl likes --token <YOUR_OAUTH_TOKEN> -o ~/Music/Likes
FSCDL_AUTH_TOKEN=<YOUR_OAUTH_TOKEN> fscdl likes --limit 25

# Also works with `get` and `soundcloud.com/you/likes`
fscdl get https://soundcloud.com/you/likes --token <YOUR_OAUTH_TOKEN>
```

### Download only the difference of a playlist (fast sync)

Every playlist download automatically saves a tiny `.fscdl-playlist.json` manifest (playlist URL, ID, title, and each track's ID/URL/filename) inside the playlist folder. Running `diff` checks your saved directory in parallel in milliseconds, skips tracks verified on disk (even if you renamed them with `--rename` or reordered the playlist!), and downloads only new or deleted tracks in parallel:

```bash
# Sync a playlist against your configured default_output
fscdl diff https://soundcloud.com/artist/sets/album

# Preview what's missing without downloading
fscdl diff https://soundcloud.com/artist/sets/album --dry-run

# Also works as a flag on `get` and `likes`
fscdl likes --diff
fscdl get https://soundcloud.com/artist/sets/album --diff -o ~/Music
```

### Inspect metadata without downloading

```bash
fscdl info https://soundcloud.com/artist/sets/album
```

## Configuration (`~/.config/fscdl/fscdl.json`)

```json
{
  "default_output": "/home/you/Music/SoundCloud",
  "filename_template": "%(uploader)s - %(title)s.%(ext)s",
  "playlist_subfolder": true,
  "audio_format": "best",
  "audio_quality": "0",
  "concurrency": 0,
  "fragment_concurrency": 8,
  "retries": 5,
  "recovery_pass": true,
  "embed_metadata": true,
  "embed_thumbnail": true,
  "kitty_artwork": true,
  "use_archive": false,
  "archive_file": "~/.config/fscdl/archive.txt",
  "auth_token": null,
  "cookies_file": null,
  "cookies_from_browser": null,
  "rate_limit": null,
  "socket_timeout": 20,
  "skip_existing": true,
  "overwrite": false,
  "os": "linux",
  "distro": "ubuntu"
}
```

Override the config path at any time via `FSCDL_CONFIG=/path/to/custom.json`.

## Useful Options

| Flag | Description |
|------|-------------|
| `-o, --output PATH` | Output directory or exact audio file path |
| `-f, --format FMT` | `best`, `mp3`, `m4a`, `opus`, `flac`, `wav`, `ogg`, `aac` |
| `-j, --jobs N\|all` | Parallel track workers for playlists (`0` or `all` = all tracks in parallel) |
| `--fragments N` | Concurrent HLS fragments per track |
| `--retries N` | Retries per fallback strategy |
| `--archive / --no-archive` | Skip already-downloaded track IDs instantly |
| `--metadata / --no-metadata` | Embed audio metadata tags |
| `--thumbnail / --no-thumbnail` | Embed cover artwork |
| `--artwork / --no-artwork` | Display compact artwork + artist/title in Kitty terminal |
| `--recovery / --no-recovery` | Sequential second pass for failed playlist tracks |
| `--token TOKEN` | SoundCloud OAuth token (or `FSCDL_AUTH_TOKEN` / `config set token`) |
| `--limit N` | (`likes`) Download only the first N liked tracks |
| `--cookies FILE` | Netscape cookies file for Go+/private tracks |
| `--cookies-from-browser NAME` | Extract cookies from `chrome`, `firefox`, `brave`, etc. |
| `--failed-file FILE` | Write failed tracks/reasons to a TSV file |
| `--rename` | Downloads track 1 first, downloads tracks 2..N in the background while you rename, and lets you edit both **Title** and **Artist** (filename + metadata tags + manifest). `curses` floating pane with artwork in Kitty; `Live` fallback elsewhere. `Enter` save, `Tab` switch field, `Shift+Enter` skip, `Esc` stop |
| `--overwrite` | Re-download existing files |
| `--dry-run` | Probe URL without downloading |
| `-v, --verbose` | Print skipped tracks and recovery queue updates |
| `--quiet` | Suppress live progress bars |

## Development

```bash
pip install -e ".[dev]"
pytest
```
