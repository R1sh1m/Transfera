"""
Version parity check for t1-bump-backend-version ticket.
Ensures pyproject.toml and backend/config.py versions are in sync at 1.2.3.
"""
from __future__ import annotations

import tomllib
from pathlib import Path


def test_version_parity():
    """Both version sources must report 1.2.3 and be in parity."""
    root = Path(__file__).resolve().parents[2]

    # Read pyproject.toml version
    pyproject_version = tomllib.load(open(root / "pyproject.toml", "rb"))["project"]["version"]

    # Read backend/config.py APP_VERSION
    import sys
    sys.path.insert(0, str(root / "backend"))
    from config import APP_VERSION

    # Both must be 1.2.3
    assert pyproject_version == "1.2.3", (
        f"pyproject.toml version is {pyproject_version!r}, expected '1.2.3'"
    )
    assert APP_VERSION == "1.2.3", (
        f"backend/config.py APP_VERSION is {APP_VERSION!r}, expected '1.2.3'"
    )