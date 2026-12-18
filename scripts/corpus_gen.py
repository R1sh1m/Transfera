#!/usr/bin/env python3
"""
Deterministic synthetic nasty corpus generator.

Generates a reproducible test corpus with various edge-case file types:
- 0-byte files, 1-byte files, many small files (<1KB)
- Deep nesting >260 chars (MAX_PATH)
- Unicode/emoji filenames
- Leading/trailing spaces in names
- Duplicate filenames across folders
- Read-only/hidden attributes
- Fixed past/future mtimes
- Optional sparse >4GB files

Uses a seeded RNG for determinism.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _blake3_hash(data: bytes) -> str:
    """Compute BLAKE3 hash of data, falling back to SHA256 if unavailable."""
    try:
        return hashlib.blake3(data).hexdigest()
    except AttributeError:
        return hashlib.sha256(data).hexdigest()


def _blake3_file(path: Path) -> str:
    """Compute BLAKE3 hash of a file."""
    try:
        hasher = hashlib.blake3()
    except AttributeError:
        hasher = hashlib.sha256()
    with open(path, "rb") as f:
        hasher.update(f.read())
    return hasher.hexdigest()


def _set_file_times(path: Path, mtime: float) -> None:
    """Set file modification time (and access time)."""
    os.utime(path, (mtime, mtime))


def _set_windows_attributes(path: Path, attrs: dict[str, bool]) -> None:
    """Set Windows file attributes (read-only, hidden, system)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        FILE_ATTRIBUTE_READONLY = 0x1
        FILE_ATTRIBUTE_HIDDEN = 0x2
        FILE_ATTRIBUTE_SYSTEM = 0x4

        file_attrs = 0
        if attrs.get("readonly", False):
            file_attrs |= FILE_ATTRIBUTE_READONLY
        if attrs.get("hidden", False):
            file_attrs |= FILE_ATTRIBUTE_HIDDEN
        if attrs.get("system", False):
            file_attrs |= FILE_ATTRIBUTE_SYSTEM

        if file_attrs:
            kernel32.SetFileAttributesW(str(path), file_attrs)
    except Exception:
        pass


def _get_windows_attributes(path: Path) -> dict[str, bool]:
    """Get Windows file attributes."""
    attrs = {"readonly": False, "hidden": False, "system": False}
    if sys.platform != "win32":
        return attrs
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        FILE_ATTRIBUTE_READONLY = 0x1
        FILE_ATTRIBUTE_HIDDEN = 0x2
        FILE_ATTRIBUTE_SYSTEM = 0x4

        file_attrs = kernel32.GetFileAttributesW(str(path))
        if file_attrs == -1:
            return attrs

        attrs["readonly"] = bool(file_attrs & FILE_ATTRIBUTE_READONLY)
        attrs["hidden"] = bool(file_attrs & FILE_ATTRIBUTE_HIDDEN)
        attrs["system"] = bool(file_attrs & FILE_ATTRIBUTE_SYSTEM)
    except Exception:
        pass
    return attrs


def _create_sparse_file(path: Path, size: int) -> None:
    """Create a sparse file of the given logical size."""
    path.parent.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32":
        # On Windows, use fsutil to create a sparse file
        import subprocess

        # First create the file
        result = subprocess.run(
            ["fsutil", "file", "createnew", str(path), str(size)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"fsutil createnew failed: {result.stderr}")

        # Then mark it as sparse
        result = subprocess.run(
            ["fsutil", "sparse", "setflag", str(path)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"fsutil sparse setflag failed: {result.stderr}")
    else:
        # On Unix-like systems, seek and write a single byte at the end
        with open(path, "wb") as f:
            f.seek(size - 1)
            f.write(b"\x00")


def _generate_random_bytes(rng: random.Random, size: int) -> bytes:
    """Generate deterministic random bytes using the seeded RNG."""
    return rng.randbytes(size)


def _make_deep_path(rng: random.Random, base: Path, max_depth: int = 300) -> Path:
    """Create a deeply nested path exceeding MAX_PATH (260 chars on Windows)."""
    parts = []
    current_len = len(str(base))
    while current_len < max_depth:
        name_len = rng.randint(8, 15)
        # Generate a random directory name
        name = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(name_len))
        parts.append(name)
        current_len += len(name) + 1  # +1 for separator
    return base.joinpath(*parts)


def _make_unicode_name(rng: random.Random) -> str:
    """Generate a filename with Unicode characters."""
    # Mix of various Unicode characters (avoiding emoji which can cause issues on Windows)
    unicode_chars = [
        "α", "β", "γ", "δ", "ε", "ζ", "η", "θ",  # Greek
        "あ", "い", "う", "え", "お",  # Japanese hiragana
        "한", "글", "문", "자",  # Korean
        "файл", "документ", "изображение",  # Cyrillic
        "文件", "文档", "图片",  # Chinese
        "café", "naïve", "résumé", "piñata",  # Latin extended
    ]
    num_parts = rng.randint(2, 4)
    parts = [rng.choice(unicode_chars) for _ in range(num_parts)]
    return "".join(parts) + ".txt"


def _make_spaced_name(rng: random.Random) -> str:
    """Generate a filename with leading/trailing spaces."""
    base = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(5, 10)))
    # Randomly add leading and/or trailing spaces
    if rng.random() < 0.5:
        base = " " * rng.randint(1, 3) + base
    if rng.random() < 0.5:
        base = base + " " * rng.randint(1, 3)
    return base + ".txt"


def generate_corpus(
    corpus_root: Path,
    seed: int,
    manifest_path: Path,
    sparse_4gb: bool = False,
) -> dict[str, Any]:
    """
    Generate a deterministic nasty test corpus.

    Args:
        corpus_root: Root directory for the generated corpus
        seed: Random seed for reproducibility
        manifest_path: Path to write the manifest JSON
        sparse_4gb: Whether to create a sparse file >4GB

    Returns:
        The manifest dictionary
    """
    # Use a dedicated Random instance for determinism
    rng = random.Random(seed)

    # Clean and create corpus root
    if corpus_root.exists():
        import shutil

        def _handle_remove_readonly(func, path, excinfo):
            """Error handler for shutil.rmtree to handle read-only files on Windows."""
            import stat
            os.chmod(path, stat.S_IWRITE)
            func(path)

        shutil.rmtree(corpus_root, onexc=_handle_remove_readonly)
    corpus_root.mkdir(parents=True, exist_ok=True)

    files_manifest = []

    # Fixed timestamps for reproducibility
    PAST_MTIME = 946684800 - 86400 * 365 * 5  # 5 years before 2000 = 1995
    FUTURE_MTIME = 1893456000 + 86400 * 365 * 5  # 5 years after 2030 = 2035
    RECENT_MTIME = 1609459200  # 2021-01-01

    # Track basenames for duplicate detection
    basename_counts: dict[str, int] = {}

    def _add_file(
        rel_path: Path,
        content: bytes = b"",
        mtime: float = RECENT_MTIME,
        attrs: dict[str, bool] | None = None,
        sparse: bool = False,
    ) -> None:
        """Add a file to the corpus and manifest."""
        full_path = corpus_root / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)

        # Write content
        if sparse:
            _create_sparse_file(full_path, len(content) if content else 5 * 1024 * 1024 * 1024)
        else:
            full_path.write_bytes(content)

        # Set mtime
        _set_file_times(full_path, mtime)

        # Set attributes
        if attrs:
            _set_windows_attributes(full_path, attrs)
            actual_attrs = _get_windows_attributes(full_path)
        else:
            actual_attrs = _get_windows_attributes(full_path)

        # Compute hash (for sparse files, hash the logical content which is mostly zeros)
        if sparse:
            # For sparse files, we hash a representation since the actual content is mostly zeros
            # The hash should be deterministic based on the logical size
            hasher = hashlib.blake3() if hasattr(hashlib, "blake3") else hashlib.sha256()
            hasher.update(b"SPARSE_FILE_PLACEHOLDER")
            hasher.update(str(len(content) if content else 5 * 1024 * 1024 * 1024).encode())
            file_hash = hasher.hexdigest()
        else:
            file_hash = _blake3_hash(content)

        # Track basename for duplicates
        basename = rel_path.name
        basename_counts[basename] = basename_counts.get(basename, 0) + 1

        files_manifest.append(
            {
                "path": str(rel_path),
                "size": full_path.stat().st_size if not sparse else (5 * 1024 * 1024 * 1024),
                "mtime": int(mtime),
                "hash": file_hash,
                "attrs": actual_attrs,
                "sparse": sparse,
            }
        )

    # ============================================================
    # 1. 0-byte files
    # ============================================================
    for i in range(3):
        _add_file(Path(f"zero_byte_{i}.txt"), content=b"", mtime=RECENT_MTIME)

    # ============================================================
    # 2. 1-byte files
    # ============================================================
    for i in range(3):
        _add_file(Path(f"one_byte_{i}.bin"), content=rng.randbytes(1), mtime=RECENT_MTIME)

    # ============================================================
    # 3. Many small files (<1KB) - at least 10
    # ============================================================
    for i in range(15):
        size = rng.randint(2, 1023)
        _add_file(Path(f"small/small_{i:03d}.dat"), content=rng.randbytes(size), mtime=RECENT_MTIME)

    # ============================================================
    # 4. Deep nesting >260 chars
    # ============================================================
    deep_path = _make_deep_path(rng, corpus_root, max_depth=300)
    rel_deep = deep_path.relative_to(corpus_root)
    _add_file(rel_deep / "deep_file.txt", content=b"Deep nesting test", mtime=RECENT_MTIME)

    # ============================================================
    # 5. Unicode/emoji filenames
    # ============================================================
    for i in range(5):
        unicode_name = _make_unicode_name(rng)
        _add_file(Path(f"unicode/{unicode_name}"), content=f"Unicode content {i}".encode(), mtime=RECENT_MTIME)

    # ============================================================
    # 6. Leading/trailing spaces in names
    # ============================================================
    for i in range(5):
        spaced_name = _make_spaced_name(rng)
        _add_file(Path(f"spaced/{spaced_name}"), content=f"Spaced content {i}".encode(), mtime=RECENT_MTIME)

    # ============================================================
    # 7. Duplicate filenames across folders
    # ============================================================
    duplicate_name = "duplicate.txt"
    for folder_idx in range(4):
        _add_file(Path(f"dupes/folder_{folder_idx}/{duplicate_name}"), content=f"Duplicate in folder {folder_idx}".encode(), mtime=RECENT_MTIME)

    # ============================================================
    # 8. Read-only/hidden attributes
    # ============================================================
    _add_file(
        Path("attrs/readonly.txt"),
        content=b"Read-only file",
        mtime=RECENT_MTIME,
        attrs={"readonly": True},
    )
    _add_file(
        Path("attrs/hidden.txt"),
        content=b"Hidden file",
        mtime=RECENT_MTIME,
        attrs={"hidden": True},
    )
    _add_file(
        Path("attrs/readonly_hidden.txt"),
        content=b"Read-only and hidden",
        mtime=RECENT_MTIME,
        attrs={"readonly": True, "hidden": True},
    )
    _add_file(
        Path("attrs/system.txt"),
        content=b"System file",
        mtime=RECENT_MTIME,
        attrs={"system": True},
    )

    # ============================================================
    # 9. Fixed past/future mtimes
    # ============================================================
    _add_file(Path("mtimes/past.txt"), content=b"Past mtime", mtime=PAST_MTIME)
    _add_file(Path("mtimes/future.txt"), content=b"Future mtime", mtime=FUTURE_MTIME)
    _add_file(Path("mtimes/past2.txt"), content=b"Another past", mtime=PAST_MTIME + 1000)
    _add_file(Path("mtimes/future2.txt"), content=b"Another future", mtime=FUTURE_MTIME + 1000)

    # ============================================================
    # 10. Optional sparse >4GB file
    # ============================================================
    if sparse_4gb:
        _add_file(
            Path("sparse/large_sparse.dat"),
            content=b"",  # Content ignored for sparse
            mtime=RECENT_MTIME,
            sparse=True,
        )

    # ============================================================
    # Additional random files for variety
    # ============================================================
    for i in range(10):
        size = rng.randint(1024, 10240)  # 1KB to 10KB
        _add_file(
            Path(f"random/rand_{i:03d}.bin"),
            content=rng.randbytes(size),
            mtime=RECENT_MTIME + rng.randint(0, 86400 * 30),
        )

    # Build manifest - use deterministic generated_at based on seed
    base_dt = datetime(2026, 1, 1, 0, 0, 0, seed % 1000000, tzinfo=timezone.utc)
    manifest = {
        "seed": seed,
        "generated_at": base_dt.isoformat().replace("+00:00", "Z"),
        "total_files": len(files_manifest),
        "total_size": sum(f["size"] for f in files_manifest),
        "files": files_manifest,
    }

    # Write manifest
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=True)

    return manifest


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Generate deterministic nasty test corpus")
    parser.add_argument("output_dir", type=Path, help="Output directory for corpus")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility")
    parser.add_argument("--manifest", type=Path, help="Manifest output path (default: output_dir/manifest.json)")
    parser.add_argument("--sparse-4gb", action="store_true", help="Create a sparse file >4GB")
    parser.add_argument("--verify", action="store_true", help="Verify corpus after generation")

    args = parser.parse_args()

    if args.manifest is None:
        args.manifest = args.output_dir / "manifest.json"

    print(f"Generating corpus in {args.output_dir} with seed={args.seed}")
    manifest = generate_corpus(args.output_dir, args.seed, args.manifest, args.sparse_4gb)
    print(f"Generated {manifest['total_files']} files, {manifest['total_size']} bytes total")
    print(f"Manifest written to {args.manifest}")

    if args.verify:
        print("Verifying corpus...")
        _verify_corpus(args.output_dir, args.manifest)
        print("Verification passed!")


def _verify_corpus(corpus_root: Path, manifest_path: Path) -> None:
    """Verify that the corpus matches the manifest."""
    with open(manifest_path) as f:
        manifest = json.load(f)

    for entry in manifest["files"]:
        file_path = corpus_root / entry["path"]
        if not file_path.exists():
            raise FileNotFoundError(f"Missing file: {file_path}")

        if entry.get("sparse", False):
            # For sparse files, just check logical size
            if file_path.stat().st_size != entry["size"]:
                raise ValueError(f"Sparse file size mismatch: {file_path}")
        else:
            # Verify hash
            actual_hash = _blake3_file(file_path)
            if actual_hash != entry["hash"]:
                raise ValueError(f"Hash mismatch for {file_path}: expected {entry['hash']}, got {actual_hash}")

            # Verify size
            if file_path.stat().st_size != entry["size"]:
                raise ValueError(f"Size mismatch for {file_path}")

            # Verify mtime (allow 1 second tolerance)
            actual_mtime = int(file_path.stat().st_mtime)
            if abs(actual_mtime - entry["mtime"]) > 1:
                raise ValueError(f"Mtime mismatch for {file_path}: expected {entry['mtime']}, got {actual_mtime}")

    print(f"Verified {len(manifest['files'])} files")


if __name__ == "__main__":
    _cli()