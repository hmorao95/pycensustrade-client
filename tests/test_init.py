"""Tests for the :mod:`census_trade` package surface and its version metadata."""

from __future__ import annotations

from pathlib import Path

import census_trade


def test_version_matches_citation() -> None:
    """The pyproject, CITATION.cff and ``__version__`` versions agree."""
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text("utf-8")
    citation = (root / "CITATION.cff").read_text("utf-8")
    version = next(
        line.split('"')[1]
        for line in pyproject.splitlines()
        if line.startswith("version = ")
    )
    assert f'version: "{version}"' in citation
    assert census_trade.__version__ == version
