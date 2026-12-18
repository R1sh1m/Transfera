"""
Tests for the deterministic synthetic nasty corpus generator.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def test_corpus_generator_deterministic() -> None:
    """Same seed produces identical manifest."""
    from scripts.corpus_gen import generate_corpus

    with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
        manifest1 = Path(tmp1) / "manifest.json"
        manifest2 = Path(tmp2) / "manifest.json"

        # Generate twice with same seed
        generate_corpus(Path(tmp1), seed=42, manifest_path=manifest1, sparse_4gb=False)
        generate_corpus(Path(tmp2), seed=42, manifest_path=manifest2, sparse_4gb=False)

        # Read both manifests
        with open(manifest1, encoding="utf-8") as f:
            data1 = json.load(f)
        with open(manifest2, encoding="utf-8") as f:
            data2 = json.load(f)

        # Manifests should be identical (same files, same hashes, same metadata)
        assert data1 == data2, "Manifests differ with same seed"

        # Verify actual files are byte-identical by checking hashes match
        for entry1, entry2 in zip(data1["files"], data2["files"]):
            assert entry1["hash"] == entry2["hash"], f"Hash mismatch for {entry1['path']}"
            assert entry1["size"] == entry2["size"], f"Size mismatch for {entry1['path']}"
            assert entry1["mtime"] == entry2["mtime"], f"Mtime mismatch for {entry1['path']}"


def test_corpus_generator_edge_cases() -> None:
    """Verifies all edge-case file types exist in the generated corpus."""
    from scripts.corpus_gen import generate_corpus

    with tempfile.TemporaryDirectory() as tmp:
        corpus_root = Path(tmp) / "corpus"
        manifest_path = Path(tmp) / "manifest.json"

        generate_corpus(corpus_root, seed=123, manifest_path=manifest_path, sparse_4gb=False)

        # Read manifest
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)

        files = manifest["files"]
        paths = [f["path"] for f in files]
        sizes = {f["path"]: f["size"] for f in files}
        mtimes = {f["path"]: f["mtime"] for f in files}
        hashes = {f["path"]: f["hash"] for f in files}

        # 1. Check 0-byte files exist
        zero_byte = [p for p in paths if sizes[p] == 0]
        assert len(zero_byte) >= 1, f"Expected at least one 0-byte file, found: {zero_byte}"

        # 2. Check 1-byte files exist
        one_byte = [p for p in paths if sizes[p] == 1]
        assert len(one_byte) >= 1, f"Expected at least one 1-byte file, found: {one_byte}"

        # 3. Check many small files (<1KB) exist
        small_files = [p for p in paths if 0 < sizes[p] < 1024]
        assert len(small_files) >= 10, f"Expected at least 10 small files (<1KB), found: {len(small_files)}"

        # 4. Check deep nesting >260 chars (MAX_PATH)
        deep_paths = [p for p in paths if len(str(corpus_root / p)) > 260]
        assert len(deep_paths) >= 1, f"Expected at least one path >260 chars, found: {deep_paths}"

        # 5. Check Unicode/emoji filenames
        unicode_paths = [p for p in paths if any(ord(c) > 127 for c in p)]
        assert len(unicode_paths) >= 1, f"Expected Unicode/emoji filenames, found: {unicode_paths}"

        # 6. Check leading/trailing spaces in names
        space_paths = [p for p in paths if any(part.startswith(" ") or part.endswith(" ") for part in p.split(os.sep))]
        assert len(space_paths) >= 1, f"Expected leading/trailing spaces in names, found: {space_paths}"

        # 7. Check duplicate filenames across folders
        basenames = {}
        for p in paths:
            base = os.path.basename(p)
            if base not in basenames:
                basenames[base] = []
            basenames[base].append(p)
        duplicates = {k: v for k, v in basenames.items() if len(v) > 1}
        assert len(duplicates) >= 1, f"Expected duplicate filenames across folders, found: {duplicates}"

        # 8. Check read-only/hidden attributes (on Windows, check file attributes)
        # We'll check the manifest has the attribute flags
        for entry in files:
            # Manifest should include attribute info
            assert "attrs" in entry, f"Missing attrs in manifest entry for {entry['path']}"

        # 9. Check fixed past/future mtimes
        past_mtime = [p for p in paths if mtimes[p] < 946684800]  # Before year 2000
        future_mtime = [p for p in paths if mtimes[p] > 1893456000]  # After year 2030
        assert len(past_mtime) >= 1, f"Expected past mtime (<2000), found: {past_mtime}"
        assert len(future_mtime) >= 1, f"Expected future mtime (>2030), found: {future_mtime}"

        # 10. Verify all files actually exist on disk and hashes match
        for entry in files:
            file_path = corpus_root / entry["path"]
            assert file_path.exists(), f"File not found: {file_path}"
            # Verify hash
            import hashlib
            hasher = hashlib.blake3() if hasattr(hashlib, "blake3") else hashlib.sha256()
            with open(file_path, "rb") as f:
                hasher.update(f.read())
            assert hasher.hexdigest() == entry["hash"], f"Hash mismatch for {entry['path']}"
            # Verify size
            assert file_path.stat().st_size == entry["size"], f"Size mismatch for {entry['path']}"

        # 11. Verify manifest has required top-level fields
        assert "seed" in manifest
        assert "generated_at" in manifest
        assert "total_files" in manifest
        assert "total_size" in manifest
        assert manifest["seed"] == 123


def test_corpus_generator_sparse_4gb() -> None:
    """Optional --sparse-4gb flag creates a sparse file >4GB without consuming disk."""
    from scripts.corpus_gen import generate_corpus

    with tempfile.TemporaryDirectory() as tmp:
        corpus_root = Path(tmp) / "corpus"
        manifest_path = Path(tmp) / "manifest.json"

        generate_corpus(corpus_root, seed=999, manifest_path=manifest_path, sparse_4gb=True)

        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)

        files = manifest["files"]
        sparse_files = [f for f in files if f.get("sparse", False)]
        assert len(sparse_files) >= 1, "Expected at least one sparse file when --sparse-4gb is set"

        for sf in sparse_files:
            assert sf["size"] > 4 * 1024 * 1024 * 1024, f"Sparse file not >4GB: {sf['size']}"
            # Verify it's actually sparse (allocated size << logical size)
            file_path = corpus_root / sf["path"]
            assert file_path.exists()
            # On Windows, sparse files have FILE_ATTRIBUTE_SPARSE_FILE
            # We can't easily check allocated size cross-platform, but we verify logical size


if __name__ == "__main__":
    test_corpus_generator_deterministic()
    print("✓ test_corpus_generator_deterministic passed")
    test_corpus_generator_edge_cases()
    print("✓ test_corpus_generator_edge_cases passed")
    test_corpus_generator_sparse_4gb()
    print("✓ test_corpus_generator_sparse_4gb passed")
    print("\nAll tests passed!")
