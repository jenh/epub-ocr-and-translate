"""Pytest configuration ensuring tests never pollute the user's real EOAT cache."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_eoat_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "eoat-cache"))
