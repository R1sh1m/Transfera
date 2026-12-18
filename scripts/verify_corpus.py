#!/usr/bin/env python3
"""
transfera-corpus-verifier — independently verify a destination archive against
a corpus manifest.

Usage:
    python scripts/verify_corpus.py <manifest.json> <destination_root>

Pure stdlib + hashlib. No Transfera engine code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

MTIME_TOLERANCE_S = 2.0  # FAT32 / exFAT rounding tolerance


def _sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of *path*."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _walk_files(root: Path) -> dict[str, Path]:
    """Return {relative_path: absolute_path} for every regular file under *root*."""
    files: dict[str, Path] = {}
    for p in root.rglob("*"):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            files[rel] = p
    return files


def verify_corpus(manifest_path: Path, dest_root: Path) -> tuple[bool, list[str]]:
    """
    Verify *dest_root* against *manifest_path*.

    Returns (ok, messages) where *ok* is True only when every check passes.
    *messages* contains human-readable PASS/FAIL diff lines.
    """
    messages: list[str] = []

    # ------------------------------------------------------------------
    # Load manifest
    # ------------------------------------------------------------------
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, [f"FAIL: cannot read manifest {manifest_path}: {exc}"]

    manifest_files_raw = manifest.get("files", [])
    manifest_by_path: dict[str, dict] = {}
    for entry in manifest_files_raw:
        manifest_by_path[entry["path"]] = entry

    manifest_count = manifest.get("total_files", len(manifest_files_raw))
    manifest_bytes = manifest.get(
        "total_bytes", sum(e.get("size", 0) for e in manifest_files_raw)
    )

    # ------------------------------------------------------------------
    # Walk destination
    # ------------------------------------------------------------------
    if not dest_root.is_dir():
        return False, [f"FAIL: destination root not found: {dest_root}"]

    dest_files = _walk_files(dest_root)
    dest_count = len(dest_files)
    dest_bytes = sum(p.stat().st_size for p in dest_files.values())

    messages.append(f"Destination files:     {dest_count}  (manifest: {manifest_count})")
    messages.append(f"Destination bytes:     {dest_bytes:,}  (manifest: {manifest_bytes:,})")

    ok = True

    # ------------------------------------------------------------------
    # File count check
    # ------------------------------------------------------------------
    if dest_count != manifest_count:
        ok = False
        messages.append(
            f"FAIL: file count mismatch — destination has {dest_count} files, "
            f"manifest expects {manifest_count}"
        )
    else:
        messages.append("PASS: file count matches")

    # ------------------------------------------------------------------
    # Total byte size check
    # ------------------------------------------------------------------
    if dest_bytes != manifest_bytes:
        ok = False
        messages.append(
            f"FAIL: total byte size mismatch — destination is {dest_bytes:,} bytes, "
            f"manifest expects {manifest_bytes:,} bytes"
        )
    else:
        messages.append("PASS: total byte size matches")

    # ------------------------------------------------------------------
    # Per-file SHA-256, size, mtime checks
    # ------------------------------------------------------------------
    dest_rel_paths = set(dest_files.keys())
    manifest_rel_paths = set(manifest_by_path.keys())

    missing_in_dest = manifest_rel_paths - dest_rel_paths
    extra_in_dest = dest_rel_paths - manifest_rel_paths

    if missing_in_dest:
        ok = False
        for rel in sorted(missing_in_dest):
            messages.append(f"FAIL: missing in destination: {rel}")
    else:
        messages.append("PASS: no missing files")

    if extra_in_dest:
        ok = False
        for rel in sorted(extra_in_dest):
            messages.append(f"FAIL: extra file not in manifest: {rel}")
    else:
        messages.append("PASS: no extra files")

    # Check every file present in both
    common = dest_rel_paths & manifest_rel_paths
    for rel in sorted(common):
        dest_path = dest_files[rel]
        entry = manifest_by_path[rel]
        dest_stat = dest_path.stat()
        dest_size = dest_stat.st_size
        dest_mtime = dest_stat.st_mtime

        # SHA-256
        actual_sha = _sha256_file(dest_path)
        expected_sha = entry.get("sha256", "")
        if actual_sha.lower() != expected_sha.lower():
            ok = False
            messages.append(
                f"FAIL: SHA-256 mismatch — {rel}\n"
                f"  expected: {expected_sha}\n"
                f"  actual:   {actual_sha}"
            )

        # Size
        expected_size = entry.get("size")
        if expected_size is not None and dest_size != expected_size:
            ok = False
            messages.append(
                f"FAIL: size mismatch — {rel}\n"
                f"  expected: {expected_size}\n"
                f"  actual:   {dest_size}"
            )

        # Mtime (with tolerance)
        expected_mtime = entry.get("mtime")
        if expected_mtime is not None:
            mtime_diff = abs(dest_mtime - expected_mtime)
            if mtime_diff > MTIME_TOLERANCE_S:
                ok = False
                messages.append(
                    f"FAIL: mtime mismatch — {rel}\n"
                    f"  expected: {expected_mtime}\n"
                    f"  actual:   {dest_mtime}\n"
                    f"  diff:     {mtime_diff:.3f}s (tolerance: {MTIME_TOLERANCE_S}s)"
                )

    if not missing_in_dest and not extra_in_dest:
        # Only report per-file hash/size/mtime PASS if all files matched
        file_checks_failed = any(
            "FAIL:" in m and ("SHA-256" in m or "size" in m or "mtime" in m)
            for m in messages
        )
        if not file_checks_failed:
            messages.append("PASS: all per-file hashes, sizes, and mtimes match")

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    status = "PASS" if ok else "FAIL"
    messages.insert(0, f"{status}: corpus verification {status.lower()}")
    messages.append("")  # trailing newline

    return ok, messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a destination archive against a corpus manifest "
        "(SHA-256, file count, byte size, mtime with 2s tolerance)."
    )
    parser.add_argument("manifest", type=Path, help="Path to manifest JSON file")
    parser.add_argument(
        "dest_root", type=Path, help="Path to destination root directory"
    )
    args = parser.parse_args(argv)

    ok, messages = verify_corpus(args.manifest, args.dest_root)
    for msg in messages:
        print(msg)

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
