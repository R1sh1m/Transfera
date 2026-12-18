"""
Transfera v2 — 3-Pass Idempotency & FAT32/exFAT 2-Second mtime Tolerance Tests.

Run: .venv\\Scripts\\python -m pytest -p no:xonsh backend/tests/test_idempotency.py -v --tb=short
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.database.manager import create_all_tables, session_scope
from backend.database.models import HopStatus, MediaItem, TransferSession
from backend.engines.batch_manager import create_batches
from backend.engines.cache_manager import cache_batch
from backend.engines.duplicate_detector import scan_batch_duplicates
from backend.engines.importer import import_batch
from backend.engines.scanner import scan
from scripts.verify_corpus import verify_corpus


@pytest.fixture(autouse=True)
async def _ensure_tables_exist() -> None:
    await create_all_tables()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_manifest(manifest_path: Path, root: Path, files: list[Path]) -> None:
    entries = []
    for f in files:
        rel = f.relative_to(root).as_posix()
        st = f.stat()
        entries.append(
            {
                "path": rel,
                "sha256": _sha256(f),
                "size": st.st_size,
                "mtime": st.st_mtime,
            }
        )
    manifest_path.write_text(json.dumps({"files": entries}, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_three_pass_idempotency() -> None:
    """
    Pass 1: copies all 3 files to destination.
    Pass 2: re-running cache_batch/import_batch on the same batch copies 0 files.
    Pass 3: after editing 1 file and adding 1 new file, duplicate detection + pipeline
            processes only the 2 changed/new files.
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        src_dir = Path(tmp) / "source"
        cache_dir = Path(tmp) / "cache"
        dest_dir = Path(tmp) / "dest"
        src_dir.mkdir()
        cache_dir.mkdir()
        dest_dir.mkdir()

        f_a = src_dir / "a.jpg"
        f_b = src_dir / "b.jpg"
        f_c = src_dir / "c.jpg"
        f_a.write_bytes(b"alpha-content-" * 32)
        f_b.write_bytes(b"beta-content--" * 32)
        f_c.write_bytes(b"gamma-content-" * 32)

        with patch("backend.engines.thumbnailer._extract_embedded_thumbnail", return_value=None):
            # --- Pass 1 ---
            async with session_scope() as session:
                ts1 = TransferSession(
                    session_name="idem-pass1",
                    source_root=str(src_dir),
                    dest_root=str(dest_dir),
                )
                session.add(ts1)
                await session.flush()
                s1_id = ts1.id

            ids1 = await scan(src_dir, session_id=s1_id)
            assert len(ids1) == 3
            b1_ids = await create_batches(s1_id, ids1)
            cached1 = await cache_batch(b1_ids[0], cache_dir=cache_dir)
            imported1 = await import_batch(b1_ids[0], dest_root=dest_dir, cache_dir=cache_dir)
            assert cached1 == 3
            assert imported1 == 3

            dest_files_p1 = {p.name: p for p in dest_dir.rglob("*.jpg") if p.is_file()}
            assert set(dest_files_p1.keys()) == {"a.jpg", "b.jpg", "c.jpg"}
            a_mtime_p1 = dest_files_p1["a.jpg"].stat().st_mtime_ns
            c_mtime_p1 = dest_files_p1["c.jpg"].stat().st_mtime_ns

            # --- Pass 2: re-running same backup detects 3/3 duplicates and imports 0 files ---
            async with session_scope() as session:
                ts2 = TransferSession(
                    session_name="idem-pass2",
                    source_root=str(src_dir),
                    dest_root=str(dest_dir),
                )
                session.add(ts2)
                await session.flush()
                s2_id = ts2.id

            ids2 = await scan(src_dir, session_id=s2_id)
            b2_ids = await create_batches(s2_id, ids2)
            await cache_batch(b2_ids[0], cache_dir=cache_dir)
            report2 = await scan_batch_duplicates(b2_ids[0], archive_root=dest_dir)
            assert report2.has_duplicates
            dup_ids_p2 = {m.item_id for m in report2.exact_duplicates}
            assert len(dup_ids_p2) == 3

            async with session_scope() as session:
                for mid in dup_ids_p2:
                    item = await session.get(MediaItem, mid)
                    assert item is not None
                    item.hop2_status = HopStatus.SKIPPED.value
                    item.final_status = HopStatus.SKIPPED.value

            await import_batch(b2_ids[0], dest_root=dest_dir, cache_dir=cache_dir)
            dest_files_p2 = [p for p in dest_dir.rglob("*.jpg") if p.is_file()]
            assert len(dest_files_p2) == 3
            assert dest_files_p1["a.jpg"].stat().st_mtime_ns == a_mtime_p1
            assert dest_files_p1["c.jpg"].stat().st_mtime_ns == c_mtime_p1

            # --- Pass 3: edit 1 file (b.jpg) + add 1 new file (d.jpg) ---
            f_b.write_bytes(b"beta-MODIFIED-" * 32)
            f_d = src_dir / "d.jpg"
            f_d.write_bytes(b"delta-new-----" * 32)

            async with session_scope() as session:
                ts3 = TransferSession(
                    session_name="idem-pass3",
                    source_root=str(src_dir),
                    dest_root=str(dest_dir),
                )
                session.add(ts3)
                await session.flush()
                s3_id = ts3.id

            ids3 = await scan(src_dir, session_id=s3_id)
            assert len(ids3) == 4

            b3_ids = await create_batches(s3_id, ids3)
            await cache_batch(b3_ids[0], cache_dir=cache_dir)
            report = await scan_batch_duplicates(b3_ids[0], archive_root=dest_dir)
            assert report.has_duplicates
            dup_ids_p3 = {m.item_id for m in report.exact_duplicates}
            assert len(dup_ids_p3) == 2

            async with session_scope() as session:
                for mid in dup_ids_p3:
                    item = await session.get(MediaItem, mid)
                    assert item is not None
                    item.hop2_status = HopStatus.SKIPPED.value
                    item.final_status = HopStatus.SKIPPED.value

            await import_batch(b3_ids[0], dest_root=dest_dir, cache_dir=cache_dir)

            # Unchanged a.jpg and c.jpg were never touched; modified b.jpg + new d.jpg were added
            assert dest_files_p1["a.jpg"].stat().st_mtime_ns == a_mtime_p1
            assert dest_files_p1["c.jpg"].stat().st_mtime_ns == c_mtime_p1
            dest_files_p3 = [p for p in dest_dir.rglob("*.jpg") if p.is_file()]
            assert len(dest_files_p3) == 5
            assert any(p.name == "d.jpg" and _sha256(p) == _sha256(f_d) for p in dest_files_p3)
            assert any(_sha256(p) == _sha256(f_b) for p in dest_files_p3)


@pytest.mark.asyncio
async def test_pass3_edit_add() -> None:
    """
    Test idempotency pass 3: modify one corpus file (1 byte flip),
    add one new file, re-run pipeline.

    Acceptance criteria:
    - Only 2 items have new cache writes (modified + new file)
    - Only 2 items have new destination writes (modified + new file)
    - All other items are cache hits / destination skips
    - Verifier passes with updated manifest
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        src_dir = tmp / "source"
        cache_dir = tmp / "cache"
        dest_dir = tmp / "dest"
        manifest_path = tmp / "manifest.json"

        src_dir.mkdir()
        cache_dir.mkdir()
        dest_dir.mkdir()

        # ---- Create N source files ----
        N = 5
        source_files = []
        for i in range(N):
            f = src_dir / f"file_{i:03d}.jpg"
            f.write_bytes(b"content-" * 100)
            source_files.append(f)

        with patch("backend.engines.thumbnailer._extract_embedded_thumbnail", return_value=None):
            # ==================================================================
            # PHASE 1: First pipeline run (baseline)
            # ==================================================================
            async with session_scope() as session:
                ts = TransferSession(
                    session_name="pass3-baseline",
                    source_root=str(src_dir),
                    dest_root=str(dest_dir),
                )
                session.add(ts)
                await session.flush()
                session_id = ts.id

            item_ids = await scan(str(src_dir), session_id=session_id)
            assert len(item_ids) == N

            batch_ids = await create_batches(session_id, item_ids)
            batch_id = batch_ids[0]

            # Track durable_replace calls (used by both cache_manager Hop 1
            # and importer Hop 2 for atomic file commits)
            import backend.utils.durability as _dur
            import backend.engines.importer as _im

            original_durable = _dur.durable_replace

            all_writes_1: list = []

            def _track_durable_1(src, dst, max_retries=5):
                all_writes_1.append((Path(src), Path(dst)))
                return original_durable(src, dst, max_retries=max_retries)

            # Mock cleanup_cache_file so cache files persist after import,
            # allowing unchanged items to be cache hits on the re-run.
            async def _no_op_cleanup(cache_dir_param, item):
                pass

            with patch.object(_dur, "durable_replace", _track_durable_1), \
                 patch.object(_im, "cleanup_cache_file", _no_op_cleanup):
                cached1 = await cache_batch(batch_id, cache_dir=cache_dir)
                imported1 = await import_batch(batch_id, dest_root=dest_dir, cache_dir=cache_dir)

            assert cached1 == N, f"Expected {N} cached, got {cached1}"
            assert imported1 == N, f"Expected {N} imported, got {imported1}"

            # Classify first-run writes
            cache_writes_1 = [dst for _, dst in all_writes_1 if str(dst).startswith(str(cache_dir))]
            dest_writes_1 = [dst for _, dst in all_writes_1 if str(dst).startswith(str(dest_dir))]
            assert len(cache_writes_1) == N, f"Expected {N} cache writes on first run, got {len(cache_writes_1)}"
            assert len(dest_writes_1) == N, f"Expected {N} dest writes on first run, got {len(dest_writes_1)}"

            # ==================================================================
            # PHASE 2: Modify corpus (1 byte flip + 1 new file)
            # ==================================================================
            # Flip 1 byte in the first file
            target_file = source_files[0]
            original_content = target_file.read_bytes()
            assert len(original_content) > 0, "Target file must not be empty"
            modified = bytearray(original_content)
            modified[-1] = (modified[-1] + 1) % 256  # flip 1 byte
            target_file.write_bytes(bytes(modified))

            # Add one new file
            new_file = src_dir / "file_new.jpg"
            new_file.write_bytes(b"new-file-content-for-idempotency-test")

            # Clear source_hash for the modified item to force re-cache/re-import
            async with session_scope() as session:
                target_item = await session.get(MediaItem, item_ids[0])
                target_item.source_hash = None
                target_item.touch()

            # ==================================================================
            # PHASE 3: Re-run pipeline
            # ==================================================================
            item_ids_2 = await scan(str(src_dir), session_id=session_id)
            assert len(item_ids_2) == N + 1, f"Expected {N+1} items after adding new file, got {len(item_ids_2)}"

            batch_ids_2 = await create_batches(session_id, item_ids_2)
            batch_id_2 = batch_ids_2[0]

            all_writes_2: list = []

            def _track_durable_2(src, dst, max_retries=5):
                all_writes_2.append((Path(src), Path(dst)))
                return original_durable(src, dst, max_retries=max_retries)

            with patch.object(_dur, "durable_replace", _track_durable_2), \
                 patch.object(_im, "cleanup_cache_file", _no_op_cleanup):
                cached2 = await cache_batch(batch_id_2, cache_dir=cache_dir)
                imported2 = await import_batch(batch_id_2, dest_root=dest_dir, cache_dir=cache_dir)

            # Classify re-run writes
            cache_writes_2 = [dst for _, dst in all_writes_2 if str(dst).startswith(str(cache_dir))]
            dest_writes_2 = [dst for _, dst in all_writes_2 if str(dst).startswith(str(dest_dir))]

            # ---- Acceptance: only 2 items have new cache writes ----
            assert len(cache_writes_2) == 2, (
                f"Expected exactly 2 new cache writes (modified + new item), "
                f"got {len(cache_writes_2)}: {cache_writes_2}"
            )

            # ---- Acceptance: only 2 items have new destination writes ----
            assert len(dest_writes_2) == 2, (
                f"Expected exactly 2 new destination writes (modified + new item), "
                f"got {len(dest_writes_2)}: {dest_writes_2}"
            )

            # ==================================================================
            # PHASE 4: Build updated manifest and run verifier
            # ==================================================================
            manifest_entries = []
            for f in dest_dir.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(dest_dir).as_posix()
                    st = f.stat()
                    manifest_entries.append({
                        "path": rel,
                        "sha256": _sha256(f),
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    })

            manifest = {
                "version": 2,
                "total_files": len(manifest_entries),
                "total_bytes": sum(e["size"] for e in manifest_entries),
                "files": manifest_entries,
            }
            manifest_path.write_text(json.dumps(manifest, indent=2))

            ok, messages = verify_corpus(manifest_path, dest_dir)
            assert ok, f"Corpus verifier FAILED:\n" + "\n".join(messages)

            print(f"\n=== test_pass3_edit_add ===")
            print(f"  Corpus files: {N} -> {N+1} (added 1 new file)")
            print(f"  Cache writes (first run): {len(cache_writes_1)} (all {N} items)")
            print(f"  Cache writes (re-run): {len(cache_writes_2)} (expected 2: modified + new)")
            print(f"  Dest writes (first run): {len(dest_writes_1)} (all {N} items)")
            print(f"  Dest writes (re-run): {len(dest_writes_2)} (expected 2: modified + new)")
            print(f"  Verifier: PASS")


def test_fat32_exfat_two_second_mtime_tolerance(tmp_path: Path) -> None:
    """
    FAT32/exFAT has 2-second mtime resolution:
    - +1.0s and +2.0s mtime offsets MUST PASS independent verification.
    - +3.0s mtime offset MUST FAIL independent verification.
    """
    src_root = tmp_path / "src"
    dest_root = tmp_path / "dest"
    src_root.mkdir()
    dest_root.mkdir()

    src_file = src_root / "sample.jpg"
    src_file.write_bytes(b"fat32-mtime-test-payload")
    base_mtime = 1_700_000_000.0
    os.utime(src_file, (base_mtime, base_mtime))

    manifest_path = tmp_path / "manifest.json"
    _write_manifest(manifest_path, src_root, [src_file])

    dest_file = dest_root / "sample.jpg"
    shutil.copy2(src_file, dest_file)

    # +1s and +2s within FAT32 tolerance -> PASS
    for delta in (1.0, 2.0):
        os.utime(dest_file, (base_mtime + delta, base_mtime + delta))
        ok, errors = verify_corpus(manifest_path, dest_root)
        assert ok is True, f"Expected PASS for +{delta}s offset, got errors: {errors}"

    # +3s outside tolerance -> FAIL
    os.utime(dest_file, (base_mtime + 3.0, base_mtime + 3.0))
    ok, errors = verify_corpus(manifest_path, dest_root)
    assert ok is False
    assert any("mtime" in e.lower() for e in errors)
