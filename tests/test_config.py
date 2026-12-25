"""Tests for fscdl.config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fscdl.config import (
    Config,
    get_config_path,
    load_config,
    reset_config,
    resolve_key,
    save_config,
    set_config_value,
)


def test_default_config_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FSCDL_CONFIG", raising=False)
    assert get_config_path() == Path.home() / ".config" / "fscdl" / "fscdl.json"


def test_env_override_config_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "custom.json"
    monkeypatch.setenv("FSCDL_CONFIG", str(custom))
    assert get_config_path() == custom


def test_load_missing_returns_defaults(tmp_path: Path) -> None:
    cfg, warning = load_config(tmp_path / "missing.json")
    assert warning is None
    assert cfg.default_output is None
    assert cfg.audio_format == "best"
    assert cfg.concurrency == 0
    assert cfg.recovery_pass is True


def test_save_and_reload_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "nested" / "fscdl.json"
    cfg = Config(default_output=str(tmp_path / "Music"), concurrency=6, audio_format="mp3")
    saved = save_config(cfg, cfg_path)
    assert saved == cfg_path
    assert cfg_path.exists()

    reloaded, warning = load_config(cfg_path)
    assert warning is None
    assert reloaded.default_output == str(tmp_path / "Music")
    assert reloaded.concurrency == 6
    assert reloaded.audio_format == "mp3"


def test_set_config_value_aliases_and_coercion(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fscdl.json"
    out_dir = tmp_path / "sc"

    key, val, _ = set_config_value("output", str(out_dir), cfg_path)
    assert key == "default_output"
    assert val == str(out_dir.resolve())

    key, val, _ = set_config_value("jobs", "8", cfg_path)
    assert key == "concurrency"
    assert val == 8

    key, val, _ = set_config_value("jobs", "all", cfg_path)
    assert key == "concurrency"
    assert val == 0

    key, val, _ = set_config_value("archive", "true", cfg_path)
    assert key == "use_archive"
    assert val is True

    key, val, _ = set_config_value("format", "original", cfg_path)
    assert key == "audio_format"
    assert val == "best"

    key, val, _ = set_config_value("output", "none", cfg_path)
    assert key == "default_output"
    assert val is None


def test_corrupted_config_recovers_safely(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fscdl.json"
    cfg_path.write_text("{not valid json!!!", encoding="utf-8")
    cfg, warning = load_config(cfg_path)
    assert warning is not None
    assert cfg.concurrency == 0


def test_partial_invalid_config_preserves_valid_keys(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fscdl.json"
    cfg_path.write_text(
        json.dumps({"concurrency": 7, "audio_format": "bogus_ext", "retries": 9}),
        encoding="utf-8",
    )
    cfg, warning = load_config(cfg_path)
    assert warning is not None
    assert cfg.concurrency == 7
    assert cfg.retries == 9
    assert cfg.audio_format == "best"  # fell back safely


def test_reset_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fscdl.json"
    set_config_value("jobs", "12", cfg_path)
    cfg, _ = reset_config(cfg_path)
    assert cfg.concurrency == 0


def test_unknown_key_raises() -> None:
    with pytest.raises(ValueError):
        resolve_key("totally_unknown_key")


def test_auth_token_normalization_and_permissions(tmp_path: Path) -> None:
    import os
    import stat

    cfg_path = tmp_path / "fscdl.json"
    key, val, saved = set_config_value("token", "OAuth 2-123456-secret-xyz9", cfg_path)
    assert key == "auth_token"
    assert val == "2-123456-secret-xyz9"
    if os.name == "posix":
        mode = stat.S_IMODE(saved.stat().st_mode)
        assert mode == 0o600
    reloaded, warning = load_config(cfg_path)
    assert warning is None
    assert reloaded.auth_token == "2-123456-secret-xyz9"

