"""Tests for fscdl.utils."""

from __future__ import annotations

from pathlib import Path

import pytest

from fscdl.utils import (
    classify_error,
    clean_error_message,
    format_bytes,
    format_duration,
    format_eta,
    format_speed,
    looks_like_url,
    normalize_url,
    parse_rate_limit,
    resolve_output_target,
    sanitize_filename,
    strip_bracketed_numbers,
)


def test_normalize_url_strips_tracking_and_upgrades_scheme() -> None:
    url = "http://m.soundcloud.com/artist/track/?si=abc123&utm_source=clipboard#t=1:12"
    assert normalize_url(url) == "https://soundcloud.com/artist/track"


def test_normalize_url_preserves_secret_token() -> None:
    url = "https://soundcloud.com/artist/private-track/s-XYZ999?in=artist/sets/foo&si=123"
    assert normalize_url(url) == "https://soundcloud.com/artist/private-track/s-XYZ999?in=artist%2Fsets%2Ffoo"


def test_looks_like_url() -> None:
    assert looks_like_url("https://soundcloud.com/a/b")
    assert looks_like_url("on.soundcloud.com/xyz")
    assert not looks_like_url("config")
    assert not looks_like_url("get")


def test_sanitize_filename_removes_bad_chars_and_truncates() -> None:
    assert sanitize_filename('My: "Best"/Track*?.mp3') == "My_ _Best__Track__.mp3"
    assert sanitize_filename("CON") == "_CON"
    long_name = "🎵" * 100
    result = sanitize_filename(long_name, max_bytes=80)
    assert len(result.encode("utf-8")) <= 80
    assert sanitize_filename("Flume - Test [1849203847]") == "Flume - Test"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Artist - Track [1234567890].m4a", "Artist - Track.m4a"),
        ("Artist - Track [987654].mp3", "Artist - Track.mp3"),
        ("Song [ 12345678 ] - Live.mp3", "Song - Live.mp3"),
        ("Artist - Track [2024].m4a", "Artist - Track [2024].m4a"),
        ("Artist - Track [VIP Remix] [123456789].m4a", "Artist - Track [VIP Remix].m4a"),
        ("Artist - Part [12].mp3", "Artist - Part [12].mp3"),
        ("[1234567890].mp3", "[1234567890].mp3"),
    ],
)
def test_strip_bracketed_numbers(raw: str, expected: str) -> None:
    assert strip_bracketed_numbers(raw) == expected


def test_resolve_output_target_directory_vs_file(tmp_path: Path) -> None:
    dir_path = tmp_path / "Music"
    d, stem, fmt = resolve_output_target(dir_path)
    assert d == dir_path.resolve()
    assert stem is None
    assert fmt is None

    file_path = tmp_path / "Music" / "my song.mp3"
    d, stem, fmt = resolve_output_target(file_path)
    assert d == (tmp_path / "Music").resolve()
    assert stem == "my song"
    assert fmt == "mp3"

    m4a_path = tmp_path / "Music" / "my song.M4A"
    d, stem, fmt = resolve_output_target(m4a_path)
    assert d == (tmp_path / "Music").resolve()
    assert stem == "my song"
    assert fmt == "m4a"

    # Non-existent path ending with slash is treated as a directory even if named with .m4a
    trailing_dir = f"{tmp_path / 'folder.m4a'}/"
    d, stem, fmt = resolve_output_target(trailing_dir)
    assert d == (tmp_path / "folder.m4a").resolve()
    assert stem is None
    assert fmt is None

    # Existing directory named with .mp3 should still be treated as directory
    weird_dir = tmp_path / "folder.mp3"
    weird_dir.mkdir()
    d, stem, fmt = resolve_output_target(weird_dir)
    assert d == weird_dir.resolve()
    assert stem is None
    assert fmt is None


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        ("HTTP Error 429: Too Many Requests", "rate_limit"),
        ("HTTP Error 403: Forbidden", "stale_url"),
        ("Postprocessing: ffmpeg failed while converting", "postprocess"),
        ("ERROR: EmbedThumbnail failed", "postprocess"),
        ("Requested format is not available", "format"),
        ("This track is no longer available", "permanent"),
        ("Private track. Sign in required", "permanent"),
        ("Connection reset by peer", "transient"),
        ("HTTP Error 503: Service Unavailable", "transient"),
        ("Read timed out.", "transient"),
        ("Totally weird error message", "unknown"),
    ],
)
def test_classify_error(msg: str, expected: str) -> None:
    assert classify_error(msg, has_cookies=False) == expected


def test_classify_error_with_cookies_does_not_treat_private_as_permanent() -> None:
    assert classify_error("Private track. Sign in required", has_cookies=True) != "permanent"


def test_formatters_and_rate_limit() -> None:
    assert format_bytes(512) == "512B"
    assert format_bytes(2048) == "2.0K"
    assert format_bytes(5 * 1024 * 1024) == "5.0M"
    assert format_speed(1024 * 1024) == "1.0M/s"
    assert format_eta(75) == "01:15"
    assert format_duration(3665) == "1:01:05"
    assert parse_rate_limit("2M") == 2 * 1024 * 1024
    assert parse_rate_limit("500K") == 500 * 1024
    assert parse_rate_limit("bad") is None
    assert clean_error_message("ERROR: [soundcloud] 123: boom\n") == "boom"


def test_auth_token_helpers() -> None:
    from fscdl.utils import mask_secret, normalize_auth_token

    assert normalize_auth_token("OAuth 2-123456-7890-abcdef") == "2-123456-7890-abcdef"
    assert normalize_auth_token("  'Bearer tok_xyz'  ") == "tok_xyz"
    assert normalize_auth_token("none") is None
    assert normalize_auth_token("") is None
    assert normalize_auth_token(None) is None

    assert mask_secret(None) == "not set"
    assert mask_secret("short") == "••••"
    assert mask_secret("2-123456-7890-abcdef") == "2-12…cdef"

