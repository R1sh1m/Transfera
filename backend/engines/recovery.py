"""
Transfera v2 — Crash Recovery
Handles interrupted batches on startup:
  - LOADING (Hop 1 interrupted): delete partials, reset items to PENDING.
  - ARCHIVED (Hop 2 interrupted): verify destination, mark VERIFIED or retry.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select

from backend.config import BATCH_SIZE, CACHE_DIR, PARTIAL_SUFFIX
from backend.database.manager import session_scope
from backend.database.models import (
    BatchStatus,
    HopStatus,
    MediaItem,
    TransferBatch,
    TransferSession,
)
from backend.engines.cache_manager import _partial_path, get_cache_path
from backend.engines.importer import cleanup_cache_file
from backend.engines.organizer import locate_archive_file

logger = logging.getLogger(__name__)

# BLAKE3 import — centralised flag from utils.hashing (Q-1 fix: single source of truth)
from backend.utils.hashing import _BLAKE3_AVAILABLE

try:
    import blake3 as _blake3  # type: ignore[import-untyped]
except ImportError:
    _blake3 = None  # type: ignore[assignment]


def _clean_orphaned_partials(cache_dir: Path) -> int:
    """Scan cache_dir for .partial files and remove them."""
    count = 0
    if not cache_dir.is_dir():
        return 0

    logger.debug("Scanning for orphaned partial files in: %s", cache_dir)
    # Use rglob to find .partial files recursively
    for entry in cache_dir.rglob(f"*{PARTIAL_SUFFIX}"):
        if entry.is_file():
            try:
                entry.unlink()
                count += 1
                logger.debug("Removed orphaned partial file: %s", entry)
            except OSError as e:
                logger.warning("Failed to remove orphaned partial file %s: %s", entry, e)
    return count


async def _clean_orphaned_dest_partials_async() -> int:
    """Async dest-partial sweep across all known session dest_roots."""
    from sqlalchemy import select as _select

    count = 0
    try:
        async with session_scope() as session:
            result = await session.execute(_select(TransferSession.dest_root).distinct())
            roots = [row[0] for row in result.all() if row[0]]
    except Exception:
        return 0
    for root in roots:
        try:
            dest = Path(root)
            if not dest.is_dir():
                continue
            for entry in dest.rglob(f"*{PARTIAL_SUFFIX}"):
                try:
                    if entry.is_file():
                        entry.unlink()
                        count += 1
                except OSError:
                    continue
        except OSError:
            continue
    if count:
        logger.info("Cleaned up %d orphaned .partial destination files.", count)
    return count


def _clean_orphaned_thumbnails() -> int:
    """No-op: thumbnails are memory-only, nothing to clean on disk."""
    return 0


# ---------------------------------------------------------------------------
# Public recovery entry point
# ---------------------------------------------------------------------------
async def recover_interrupted_batches(
    *,
    cache_dir: Path = CACHE_DIR,
) -> dict[str, Any]:
    """
    Scan all sessions for batches stuck in LOADING or ARCHIVED and recover.

    Returns a summary dict:
      ``{"loading_recovered": N, "archived_recovered": M,
         "resumable_session_ids": [int, ...]}``

    ``resumable_session_ids`` contains the unique session IDs that had at
    least one recovered batch — the caller should re-start the transfer
    background task for each of these sessions so the remaining items
    actually get processed.
    """
    stats: dict[str, Any] = {
        "loading_recovered": 0,
        "archived_recovered": 0,
        "resumable_session_ids": [],
    }
    resumable: set[int] = set()
    known_thumbnails: set[str] = set()

    async with session_scope() as session:
        # Find all stuck batches — LOADING/ARCHIVED are crash-interrupted;
        # PROCESSING/PARTIAL orphaned at boot means the worker died mid-batch.
        result = await session.execute(
            select(TransferBatch).where(
                TransferBatch.status.in_(
                    [
                        BatchStatus.LOADING.value,
                        BatchStatus.ARCHIVED.value,
                        BatchStatus.PROCESSING.value,
                        BatchStatus.PARTIAL.value,
                    ]
                )
            )
        )
        stuck_batches = list(result.scalars().all())

        # Prescan sessions are inventory-only: their batches still get state
        # repair below (consistent DB), but they are never auto-resumed —
        # re-running a transfer task on one would import files into the
        # staging dir as if it were an archive destination.
        prescan_ids: set[int] = set()
        session_ids = {b.session_id for b in stuck_batches}
        if session_ids:
            prescan_rows = await session.execute(
                select(TransferSession.id).where(
                    TransferSession.id.in_(session_ids),
                    TransferSession.is_prescan.is_(True),
                )
            )
            prescan_ids = set(prescan_rows.scalars().all())
            if prescan_ids:
                logger.info(
                    "Skipping auto-resume for %d prescan session(s): %s",
                    len(prescan_ids),
                    sorted(prescan_ids),
                )

    def _mark_resumable(session_id: int) -> None:
        if session_id not in prescan_ids:
            resumable.add(session_id)

    orphan_reset_ids: list[tuple[int, str, int]] = []
    for batch in stuck_batches:
        if batch.status == BatchStatus.LOADING.value:
            await _recover_loading_batch(batch, cache_dir=cache_dir)
            stats["loading_recovered"] = int(stats["loading_recovered"]) + 1  # type: ignore[arg-type]
            _mark_resumable(batch.session_id)
        elif batch.status == BatchStatus.ARCHIVED.value:
            await _recover_archived_batch(batch, cache_dir=cache_dir)
            stats["archived_recovered"] = int(stats["archived_recovered"]) + 1  # type: ignore[arg-type]
            _mark_resumable(batch.session_id)
        else:  # PROCESSING / PARTIAL orphaned at boot -> re-queue
            orphan_reset_ids.append((batch.id, batch.status, batch.session_id))

    if orphan_reset_ids:
        async with session_scope() as session:
            for batch_id, batch_status, batch_session_id in orphan_reset_ids:
                db_batch = await session.get(TransferBatch, batch_id)
                if db_batch is not None:
                    logger.info(
                        "Resetting orphaned %s batch %d to PENDING",
                        batch_status,
                        batch_id,
                    )
                    db_batch.status = BatchStatus.PENDING.value
                    db_batch.error_message = None
                    db_batch.touch()
                _mark_resumable(batch_session_id)

    # Orphaned .partial sweeps (rglob over cache_dir + every known dest_root —
    # the old ~7s cold-start blocker on large caches) run only when at least
    # one stuck batch existed. With zero stuck batches there is nothing to
    # resume, so any lingering orphans are left in place and retried on the
    # next boot whose recovery finds stuck batches and sweeps then. This
    # keeps the common clean-boot path to the single indexed DB query above.
    if not stuck_batches:
        logger.debug("No stuck batches — skipping orphaned .partial sweeps (retried next boot)")
        orphaned_partials_removed = 0
        dest_partials_removed = 0
    else:
        # Orphaned partials cleanup (sync, no DB session needed)
        orphaned_partials_removed = _clean_orphaned_partials(cache_dir=cache_dir)
        if orphaned_partials_removed > 0:
            logger.info("Cleaned up %d orphaned .partial cache files.", orphaned_partials_removed)
        # Destination partial sweep (crash with renamed dest_root previously leaked)
        try:
            dest_partials_removed = await _clean_orphaned_dest_partials_async()
        except Exception:
            dest_partials_removed = 0
    stats["orphaned_partials_removed"] = orphaned_partials_removed  # type: ignore[index]
    stats["orphaned_dest_partials_removed"] = dest_partials_removed  # type: ignore[index]

    orphaned_thumbnails_removed = _clean_orphaned_thumbnails()
    stats["orphaned_thumbnails_removed"] = orphaned_thumbnails_removed  # type: ignore[index]

    stats["resumable_session_ids"] = sorted(resumable)

    logger.info(
        "Recovery complete: %d LOADING, %d ARCHIVED batches handled "
        "(%d session(s) eligible for auto-resume).  "
        "Orphaned partials: %d.  Orphaned thumbnails: %d.",
        stats["loading_recovered"],
        stats["archived_recovered"],
        len(resumable),
        orphaned_partials_removed,
        orphaned_thumbnails_removed,
    )
    return stats


async def _recover_loading_batch(
    batch: TransferBatch,
    *,
    cache_dir: Path,
) -> None:
    """
    A batch stuck in LOADING means Hop 1 was interrupted mid-copy.

    Action:
    1. Delete all .partial files for items in this batch.
    2. Reset hop1_status back to PENDING for unfinished items.
    3. Mark the batch as PENDING for re-processing.
    """
    logger.info("Recovering LOADING batch %d (session %d)", batch.id, batch.session_id)

    async with session_scope() as session:
        # Get all items in this batch
        result = await session.execute(select(MediaItem).where(MediaItem.batch_id == batch.id))
        items = list(result.scalars().all())

        for item in items:
            # Delete .partial cache file
            from backend.ios_device import is_ios_source

            if is_ios_source(item.source_path):
                from backend.ios_device import parse_ios_source

                serial, afc_path = parse_ios_source(item.source_path)
                src_filename = afc_path.rsplit("/", 1)[-1] if "/" in afc_path else afc_path
                dst = get_cache_path(cache_dir, item.source_path, src_filename)
            else:
                dst = get_cache_path(cache_dir, item.source_path, item.file_name)
            partial = _partial_path(dst)
            partial.unlink(missing_ok=True)

            # Reset hop1_status if not completed
            if item.hop1_status != HopStatus.COMPLETED.value:
                item.hop1_status = HopStatus.PENDING.value
                item.error_message = None
                item.touch()

        # Reset batch status
        db_batch = await session.get(TransferBatch, batch.id)
        if db_batch is not None:
            db_batch.status = BatchStatus.PENDING.value
            db_batch.error_message = None
            db_batch.completed_items = 0
            db_batch.failed_items = 0
            db_batch.touch()

    logger.info("LOADING batch %d recovered: %d items reset to PENDING", batch.id, len(items))


# ---------------------------------------------------------------------------
# ARCHIVED recovery: verify destination, mark or retry
# ---------------------------------------------------------------------------
async def _recover_archived_batch(
    batch: TransferBatch,
    *,
    cache_dir: Path,
) -> None:
    """
    A batch stuck in ARCHIVED means Hop 2 was interrupted mid-import.

    Action:
    1. For each item, check if the destination file exists and matches cache_hash.
    2. If match: mark item as COMPLETED (verified).
    3. If no match: delete partials, reset item to PENDING for retry.
    4. Reset batch to PENDING for re-processing.
    """
    logger.info("Recovering ARCHIVED batch %d (session %d)", batch.id, batch.session_id)

    # Items verified as fully imported — cache cleaned up after the session closes
    # to avoid holding the outer DB connection open during file I/O (BUG-3 fix).
    verified_items_for_cleanup: list[MediaItem] = []

    async with session_scope() as session:
        # Get session to find dest_root
        ts = await session.get(TransferSession, batch.session_id)
        dest_root = Path(ts.dest_root) if ts else Path(".")

        result = await session.execute(select(MediaItem).where(MediaItem.batch_id == batch.id))
        items = list(result.scalars().all())

        folder_layout = ts.folder_layout if ts else "year/month"

        for item in items:
            # Locate the actual archived file (base or _001.._999 suffix),
            # hash-verified so size-collisions never mark the wrong file.
            # NEVER use compute_archive_path here: it always returns a
            # non-existing path, which previously caused verified archives
            # to be deleted and re-copied on every crash-recovery.
            existing = locate_archive_file(dest_root, item, layout=folder_layout, verify_hash=True)

            # Clean up any .partial siblings for base + located file
            try:
                from backend.engines.organizer import build_folder, build_folder_for_item, derive_timestamp

                dt = derive_timestamp(item)
                folder = build_folder_for_item(dest_root, item, dt, folder_layout)
                base = folder / item.file_name
                base.with_suffix(base.suffix + PARTIAL_SUFFIX).unlink(missing_ok=True)
                # Documents: also sweep the legacy unified-tree slot so
                # pre-split partials never block re-import.
                legacy_folder = build_folder(dest_root, dt, folder_layout)
                if legacy_folder != folder:
                    legacy_base = legacy_folder / item.file_name
                    legacy_base.with_suffix(legacy_base.suffix + PARTIAL_SUFFIX).unlink(missing_ok=True)
            except OSError:
                pass
            if existing is not None:
                try:
                    existing.with_suffix(existing.suffix + PARTIAL_SUFFIX).unlink(missing_ok=True)
                except OSError:
                    pass

            hash_mismatch = False
            if existing is not None and existing.is_file() and item.source_hash:
                # locate_archive_file with verify_hash=True already confirmed
                # size (+hash when available). Re-verify cheaply for safety.
                try:
                    if _verify_hash(existing, item.source_hash):
                        verified_items_for_cleanup.append(item)
                        item.hop2_status = HopStatus.COMPLETED.value
                        item.final_status = HopStatus.COMPLETED.value
                        item.error_message = None
                        item.touch()
                        continue
                    hash_mismatch = True
                except OSError as exc:
                    logger.warning("Recovery hash read failed for %s: %s", existing, exc)

            # No verified destination — reset for retry WITHOUT deleting
            # anything unless we explicitly confirmed a hash mismatch.
            if hash_mismatch and existing is not None and existing.is_file():
                # Hash mismatch means a stale/corrupt file occupies the slot;
                # remove it so re-import can reclaim the name. Verified files
                # never reach here.
                try:
                    existing.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        "Recovery could not remove mismatched %s: %s",
                        existing,
                        exc,
                    )

            item.hop2_status = HopStatus.PENDING.value
            item.final_status = HopStatus.PENDING.value
            item.error_message = None
            item.touch()

        # Reset batch
        db_batch = await session.get(TransferBatch, batch.id)
        if db_batch is not None:
            db_batch.status = BatchStatus.PENDING.value
            db_batch.error_message = None
            completed = sum(1 for i in items if i.hop2_status == HopStatus.COMPLETED.value)
            db_batch.completed_items = completed
            db_batch.failed_items = 0
            db_batch.touch()

    # Clean up Hop 1 cache files AFTER closing the outer session.
    for item in verified_items_for_cleanup:
        await cleanup_cache_file(cache_dir, item)

    logger.info("ARCHIVED batch %d recovered: items verified or reset", batch.id)


# ---------------------------------------------------------------------------
# Hash verification helper
# ---------------------------------------------------------------------------
def _verify_hash(file_path: Path, expected: str) -> bool:
    """Synchronously verify a file's hash against an expected digest."""
    if _BLAKE3_AVAILABLE:
        hasher = _blake3.blake3()  # type: ignore[union-attr]
    else:
        hasher = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(BATCH_SIZE * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest() == expected.lower()
