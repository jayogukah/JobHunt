"""Profile loading: secret first, then the local gitignored file."""

from __future__ import annotations

from pathlib import Path

import pytest

from src import config


def test_profile_from_env_secret(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setenv("PROFILE_YAML", "identity:\n  name: Test Person\n")
    assert config.load_profile()["identity"]["name"] == "Test Person"


def test_profile_from_local_file(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.delenv("PROFILE_YAML", raising=False)
    (tmp_path / "profile.yaml").write_text("identity:\n  name: Local\n", encoding="utf-8")
    assert config.load_profile()["identity"]["name"] == "Local"


def test_missing_profile_explains_fix(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.delenv("PROFILE_YAML", raising=False)
    with pytest.raises(FileNotFoundError, match="PROFILE_YAML"):
        config.load_profile()


def test_example_profile_is_valid():
    import yaml

    example = Path(config.__file__).resolve().parent.parent / "config" / "profile.example.yaml"
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert {"identity", "summary", "experience", "context"} <= set(data)
