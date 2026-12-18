"""
Transfera v2 — FastAPI End-to-End Synthetic Corpus Test.

Drives the real FastAPI HTTP API (POST /api/sessions -> POST /api/sessions/{id}/start ->
poll GET /api/sessions/{id}) against a deterministic synthetic corpus and verifies
bit-for-bit SHA-256, file-count, byte-size, and mtime parity at the destination.

Run: .venv\\Scripts\\python -m pytest -p no:xonsh backend/tests/test_e2e_corpus.py -v --tb=short
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from unittest.mock import patch

import httpx


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_fastapi_e2e_synthetic_corpus_transfer(client: httpx.Client, tmp_path: Path) -> None:
    src_dir = tmp_path / "corpus_src"
    dest_dir = tmp_path / "corpus_dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    # Build a nasty synthetic corpus (1-byte, normal, Unicode, nested duplicate name, fixed past mtime)
    fixed_mtime = 1_700_000_000.0
    files = {
        src_dir / "tiny_1b.jpg": b"Z",
        src_dir / "unicode_📸_test.jpg": b"unicode-photo-payload-" * 32,
        src_dir / "folder_a" / "dup.jpg": b"dup-payload-alpha-" * 16,
        src_dir / "folder_b" / "dup.jpg": b"dup-payload-beta--" * 16,
    }
    expected_hashes: dict[str, tuple[int, float]] = {}
    for fpath, data in files.items():
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_bytes(data)
        os.utime(fpath, (fixed_mtime, fixed_mtime))
        expected_hashes[hashlib.sha256(data).hexdigest()] = (len(data), fixed_mtime)

    with patch("backend.engines.thumbnailer._extract_embedded_thumbnail", return_value=None):
        create_resp = client.post(
            "/api/sessions",
            json={
                "session_name": "e2e-synthetic-corpus",
                "source_root": str(src_dir),
                "dest_root": str(dest_dir),
            },
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["id"]

        start_resp = client.post(f"/api/sessions/{session_id}/start")
        assert start_resp.status_code == 200, start_resp.text

        final_status = None
        for _ in range(60):
            poll = client.get(f"/api/sessions/{session_id}")
            assert poll.status_code == 200
            body = poll.json()
            final_status = body.get("status")
            if final_status in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.25)

    assert final_status == "completed", f"Session ended with status={final_status}: {body}"

    # Independent bit-for-bit verification outside Transfera's engine
    dest_files = [p for p in dest_dir.rglob("*") if p.is_file()]
    assert len(dest_files) == len(files)

    actual_hashes = {_sha256(p): (p.stat().st_size, p.stat().st_mtime) for p in dest_files}
    assert set(actual_hashes.keys()) == set(expected_hashes.keys())

    for digest, (exp_size, exp_mtime) in expected_hashes.items():
        act_size, act_mtime = actual_hashes[digest]
        assert act_size == exp_size
        assert abs(act_mtime - exp_mtime) <= 2.0
