"""Version parity validation tests for all 5 manifest files.

Ensures pyproject.toml, backend/config.py, frontend/package.json,
frontend/src-tauri/tauri.conf.json, and frontend/src-tauri/Cargo.toml
all report the exact same version string.
"""

import json
import sys
import tomllib
from pathlib import Path


def get_project_root() -> Path:
    """Return the project root directory."""
    return Path(__file__).resolve().parents[2]


def test_version_parity_all_manifests():
    """All 5 version manifests must report the exact same version."""
    root = get_project_root()

    # Read all 5 version sources
    pyproject_version = tomllib.load(open(root / "pyproject.toml", "rb"))["project"]["version"]

    # backend/config.py version
    sys.path.insert(0, str(root / "backend"))
    from config import APP_VERSION as config_version

    package_version = json.load(open(root / "frontend/package.json"))["version"]

    tauri_version = json.load(open(root / "frontend/src-tauri/tauri.conf.json"))["version"]

    cargo_version = tomllib.load(open(root / "frontend/src-tauri/Cargo.toml", "rb"))["package"]["version"]

    versions = {
        "pyproject.toml": pyproject_version,
        "backend/config.py": config_version,
        "frontend/package.json": package_version,
        "frontend/src-tauri/tauri.conf.json": tauri_version,
        "frontend/src-tauri/Cargo.toml": cargo_version,
    }

    # All must be exactly "1.2.3"
    expected = "1.2.3"
    for source, version in versions.items():
        assert version == expected, f"{source} has version {version!r}, expected {expected!r}"

    # Additionally verify they're all identical to each other
    unique_versions = set(versions.values())
    assert len(unique_versions) == 1, f"Version mismatch across manifests: {versions}"

    print("[OK] All 5 manifests have version parity:", versions)
    return versions


def test_version_format_is_semver():
    """Version string must follow semantic versioning (major.minor.patch)."""
    root = get_project_root()
    pyproject_version = tomllib.load(open(root / "pyproject.toml", "rb"))["project"]["version"]

    parts = pyproject_version.split(".")
    assert len(parts) == 3, f"Version {pyproject_version!r} must be major.minor.patch"
    assert all(p.isdigit() for p in parts), f"Version {pyproject_version!r} must contain only digits and dots"
    assert all(int(p) >= 0 for p in parts), f"Version {pyproject_version!r} must have non-negative integers"

    print(f"[OK] Version format is valid semver: {pyproject_version}")


if __name__ == "__main__":
    test_version_parity_all_manifests()
    test_version_format_is_semver()
    print("\n[OK] All version parity tests passed!")
