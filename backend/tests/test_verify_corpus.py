"""
Tests for scripts/verify_corpus.py — independent corpus verifier.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_VERIFIER_SCRIPT = _REPO_ROOT / "scripts" / "verify_corpus.py"


def _run_verifier(manifest_path: Path, dest_root: Path) -> subprocess.CompletedProcess:
    """Run the verifier script and return the completed process."""
    python_exe = sys.executable
    result = subprocess.run(
        [str(python_exe), str(_VERIFIER_SCRIPT), str(manifest_path), str(dest_root)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result


def _write_manifest(manifest_path: Path, entries: list[dict]) -> None:
    """Write a manifest JSON file."""
    manifest = {
        "version": 1,
        "files": entries,
        "total_files": len(entries),
        "total_bytes": sum(e["size"] for e in entries),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2))


class TestVerifierPassesOnExactMatch:
    """Test that a correct corpus passes verification."""

    def test_verifier_passes_on_exact_match(self, tmp_path: Path) -> None:
        """A destination matching the manifest exactly should PASS with exit code 0."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        # Create test files
        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"exact content 1")
        file2 = dest_root / "subdir" / "photo2.png"
        file2.parent.mkdir()
        file2.write_bytes(b"exact content 2")

        # Small delay to ensure mtimes are stable
        time.sleep(0.01)

        # Capture actual mtimes and sizes for the manifest
        stat1 = file1.stat()
        stat2 = file2.stat()

        # Build manifest entries matching exactly
        import hashlib

        def sha256_file(path: Path) -> str:
            h = hashlib.sha256()
            h.update(path.read_bytes())
            return h.hexdigest()

        entries = [
            {
                "path": "photo1.jpg",
                "sha256": sha256_file(file1),
                "size": stat1.st_size,
                "mtime": stat1.st_mtime,
            },
            {
                "path": "subdir/photo2.png",
                "sha256": sha256_file(file2),
                "size": stat2.st_size,
                "mtime": stat2.st_mtime,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        # Run verifier
        result = _run_verifier(manifest_path, dest_root)

        # Should pass
        assert result.returncode == 0, f"Expected exit code 0, got {result.returncode}. stderr: {result.stderr}"
        assert "PASS" in result.stdout.upper()


class TestVerifierCatchesMismatches:
    """Test that the verifier detects various types of mismatches."""

    def test_verifier_catches_hash_mismatch(self, tmp_path: Path) -> None:
        """A file with different content (hash mismatch) should FAIL."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"actual content")

        time.sleep(0.01)
        stat1 = file1.stat()

        import hashlib

        # Manifest has WRONG hash
        entries = [
            {
                "path": "photo1.jpg",
                "sha256": hashlib.sha256(b"wrong content").hexdigest(),
                "size": stat1.st_size,
                "mtime": stat1.st_mtime,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        result = _run_verifier(manifest_path, dest_root)

        assert result.returncode != 0
        assert "FAIL" in result.stdout.upper() or "MISMATCH" in result.stdout.upper()
        assert "sha256" in result.stdout.lower() or "sha-256" in result.stdout.lower() or "hash" in result.stdout.lower()

    def test_verifier_catches_file_count_mismatch(self, tmp_path: Path) -> None:
        """Extra or missing files (count mismatch) should FAIL."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"content 1")
        file2 = dest_root / "photo2.jpg"
        file2.write_bytes(b"content 2")

        time.sleep(0.01)
        stat1 = file1.stat()
        stat2 = file2.stat()

        import hashlib

        # Manifest only lists 1 file, but dest has 2
        entries = [
            {
                "path": "photo1.jpg",
                "sha256": hashlib.sha256(b"content 1").hexdigest(),
                "size": stat1.st_size,
                "mtime": stat1.st_mtime,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        result = _run_verifier(manifest_path, dest_root)

        assert result.returncode != 0
        assert "FAIL" in result.stdout.upper() or "MISMATCH" in result.stdout.upper()
        assert "count" in result.stdout.lower() or "file" in result.stdout.lower()

    def test_verifier_catches_size_mismatch(self, tmp_path: Path) -> None:
        """Wrong file size in manifest should FAIL."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"actual content here")

        time.sleep(0.01)
        stat1 = file1.stat()

        import hashlib

        entries = [
            {
                "path": "photo1.jpg",
                "sha256": hashlib.sha256(b"actual content here").hexdigest(),
                "size": 9999,  # Wrong size
                "mtime": stat1.st_mtime,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        result = _run_verifier(manifest_path, dest_root)

        assert result.returncode != 0
        assert "FAIL" in result.stdout.upper() or "MISMATCH" in result.stdout.upper()
        assert "size" in result.stdout.lower() or "byte" in result.stdout.lower()

    def test_verifier_catches_mtime_mismatch_beyond_tolerance(self, tmp_path: Path) -> None:
        """mtime difference > 2 seconds should FAIL."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"content")

        time.sleep(0.01)
        stat1 = file1.stat()

        import hashlib

        # Manifest has mtime 5 seconds in the future (beyond 2s tolerance)
        entries = [
            {
                "path": "photo1.jpg",
                "sha256": hashlib.sha256(b"content").hexdigest(),
                "size": stat1.st_size,
                "mtime": stat1.st_mtime + 5.0,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        result = _run_verifier(manifest_path, dest_root)

        assert result.returncode != 0
        assert "FAIL" in result.stdout.upper() or "MISMATCH" in result.stdout.upper()
        assert "mtime" in result.stdout.lower() or "time" in result.stdout.lower()

    def test_verifier_allows_mtime_within_tolerance(self, tmp_path: Path) -> None:
        """mtime difference <= 2 seconds should PASS (FAT32/exFAT rounding)."""
        dest_root = tmp_path / "dest"
        dest_root.mkdir()

        file1 = dest_root / "photo1.jpg"
        file1.write_bytes(b"content")

        time.sleep(0.01)
        stat1 = file1.stat()

        import hashlib

        # Manifest has mtime 1 second off (within 2s tolerance)
        entries = [
            {
                "path": "photo1.jpg",
                "sha256": hashlib.sha256(b"content").hexdigest(),
                "size": stat1.st_size,
                "mtime": stat1.st_mtime + 1.0,
            },
        ]

        manifest_path = tmp_path / "manifest.json"
        _write_manifest(manifest_path, entries)

        result = _run_verifier(manifest_path, dest_root)

        assert result.returncode == 0, f"Expected exit code 0 (within tolerance), got {result.returncode}. stderr: {result.stderr}"
        assert "PASS" in result.stdout.upper()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
