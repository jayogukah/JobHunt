"""Shared fixtures. Tests never read the real (private) profile."""

from __future__ import annotations

from pathlib import Path

import pytest

EXAMPLE_PROFILE = Path(__file__).resolve().parent.parent / "config" / "profile.example.yaml"


@pytest.fixture(autouse=True)
def _example_profile(monkeypatch):
    monkeypatch.setenv("PROFILE_YAML", EXAMPLE_PROFILE.read_text(encoding="utf-8"))
