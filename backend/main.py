"""
Transfera v2 — FastAPI Engine
Application entry point with lifespan management.
Serves compiled React frontend as SPA from frontend/dist/.
"""

from __future__ import annotations

import multiprocessing
import sys

# Windows PyInstaller child worker guard: must execute before any heavy
# application imports or initialization when spawned as a multiprocessing child.
if __name__ == "__main__":
    multiprocessing.freeze_support()

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.api.device_preview import router as device_preview_router
from backend.api.intelligence_routes import curation_router, faces_router, trash_router
from backend.api.intelligence_routes import router as intelligence_router
from backend.api.routes import router, ws_transfer
from backend.api.tier2_routes import router as tier2_router
from backend.config import APP_VERSION, HOST, LOG_DIR, LOG_FORMAT, PORT
from backend.config import LOG_LEVEL as _LOG_LEVEL
from backend.database.manager import create_all_tables, dispose_engine

# ---------------------------------------------------------------------------
# Logging setup — ensure stdout uses UTF-8 so Unicode log characters
# (→, —, and any other standard Unicode) render correctly on Windows
# consoles that support it (Windows 10 1903+).  Purely cosmetic.
# ---------------------------------------------------------------------------
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_log_level = getattr(logging, _LOG_LEVEL.upper(), logging.INFO)
# Under the windowed frozen bootloader stdio is detached (sys.stdout is
# None): a StreamHandler bound to None raises on every emit (silently
# swallowed, but wasted work) — so only attach it when stdout exists.
# The rotating file handler below is the real record in packaged builds.
_log_handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)] if sys.stdout is not None else []
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _file = RotatingFileHandler(
        str(LOG_DIR / "transfera.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    _log_handlers.append(_file)
except OSError:
    pass

logging.basicConfig(
    level=_log_level,
    format=LOG_FORMAT,
    handlers=_log_handlers,
)
logger = logging.getLogger("transfera")

# ---------------------------------------------------------------------------
# Resolve the compiled React asset directory (frontend/dist/)
# ---------------------------------------------------------------------------
FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


# ---------------------------------------------------------------------------
# SPA StaticFiles — serves index.html for any path not matching a real asset
# ---------------------------------------------------------------------------
class SPAStaticFiles(StaticFiles):
    """StaticFiles subclass that falls back to index.html for client-side routes.
    Passes through non-HTTP scopes (WebSocket, lifespan) and API/WS paths
    so they reach explicitly registered endpoints instead of being swallowed."""

    async def __call__(self, scope, receive, send):
        # Non-HTTP scopes (WebSocket handshake, lifespan) must pass through
        # to the handlers registered BEFORE this mount — just return.
        if scope["type"] != "http":
            return

        path = scope.get("path", "")

        # API and WS paths should have been matched by registered routes above
        # this mount. If they reach here, no route matched — send a 404 so the
        # connection is properly closed rather than left hanging.
        if path.startswith("/api/") or path.startswith("/ws/"):
            from starlette.responses import JSONResponse

            response = JSONResponse(
                {"detail": f"Not found: {path}"},
                status_code=404,
            )
            await response(scope, receive, send)
            return

        # For all other paths, try to serve a static file.
        # Falls back to index.html via get_response override below.
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except Exception:
            return FileResponse(str(FRONTEND_DIST / "index.html"))


# ---------------------------------------------------------------------------
# Deferred startup work — everything here runs AFTER the app is already
# serving HTTP traffic so /api/health returns 200 immediately. Only the
# lightweight essentials (executor sizing, frontend-dir check, table
# creation) stay on the synchronous lifespan path; the items below used
# to block Uvicorn startup for ~7s ("Starting engine" spinner) on cold
# boots with large caches or a slow WSL bridge.
# ---------------------------------------------------------------------------
async def _run_startup_background() -> None:
    """Crash recovery, resume, Tier 2 state, ExifTool, AI seeding. Never raises."""
    t0 = asyncio.get_event_loop().time() if hasattr(asyncio.get_event_loop(), "time") else 0.0
    logger.info("Background startup tasks beginning (non-blocking)")

    # Reset stale in-memory thumbnail sentinels — after a restart the LRU
    # cache is empty, so "memory" entries from a prior process no longer
    # have actual bytes available.  Setting them to NULL means the frontend
    # will get a clean 404 instead of endlessly retrying.
    try:
        from typing import cast

        from sqlalchemy import CursorResult, text

        from backend.database.manager import session_scope as _session_scope

        async with _session_scope() as session:
            result = await session.execute(
                text("UPDATE media_items SET thumbnail_path = NULL WHERE thumbnail_path = 'memory'")
            )
            cursor_result = cast(CursorResult, result)
            if cursor_result.rowcount > 0:
                logger.info("Reset %d stale 'memory' thumbnail entries after restart", cursor_result.rowcount)
        logger.info("Stale thumbnail sentinels cleared")
    except Exception as exc:
        logger.warning("Stale thumbnail sentinel reset skipped: %s", exc)

    # Run crash recovery (can scan a large cache dir — the old ~7s blocker)
    try:
        from backend.config import CACHE_DIR as _CACHE_DIR
        from backend.engines.recovery import recover_interrupted_batches as _recover

        stats = await _recover(cache_dir=_CACHE_DIR)
        logger.info(
            "Recovery complete: %d LOADING, %d ARCHIVED batches handled (%d orphaned partials removed)",
            stats.get("loading_recovered", 0),
            stats.get("archived_recovered", 0),
            stats.get("orphaned_partials_removed", 0),
        )

        # Auto-resume sessions that had interrupted batches
        resumable = stats.get("resumable_session_ids", [])
        if resumable:
            logger.info("Auto-resuming %d interrupted session(s): %s", len(resumable), resumable)
            from backend.api.routes import _cancellation_events, _run_transfer_background

            for sid in resumable:
                # Register a fresh cancellation event BEFORE spawning so the UI can
                # pause or cancel the resumed transfer immediately (GAP-4 fix).
                if sid not in _cancellation_events:
                    _cancellation_events[sid] = asyncio.Event()
                asyncio.create_task(_run_transfer_background(sid))
    except Exception as exc:
        logger.warning("Crash recovery skipped: %s", exc)

    # Check if Tier 2 setup needs to resume after restart
    try:
        from backend.wsl_orchestrator import Tier2PersistedState

        tier2_state = Tier2PersistedState.load()
        if tier2_state and tier2_state.pending_step:
            logger.info(
                "Tier 2 setup was interrupted (step: %s) — will resume automatically",
                tier2_state.pending_step,
            )
    except Exception:
        pass

    # Resolve (+ cache) the ExifTool binary path only — the stay_open session
    # spawn (~1s on cold boot) is deferred to the first metadata call, which
    # lazily starts it via _ensure_running() with the existing one-shot
    # subprocess / filesystem fallbacks covering the gap.
    try:
        from backend.engines.metadata_extractor import _bootstrap_exiftool

        exiftool_path = _bootstrap_exiftool()
        if exiftool_path:
            logger.info("ExifTool resolved at %s — stay_open session spawns on first use", exiftool_path)
        else:
            logger.warning("ExifTool not available — metadata extraction limited to filesystem timestamps")
    except Exception as exc:
        logger.warning("Failed to resolve ExifTool: %s", exc)

    # Seed AI models from bundle if present (offline installer support),
    # or kick off background download if on-device AI is enabled but face models are missing.
    try:
        from backend.engines.intelligence import (
            _onnx_available,
            ensure_seeded_from_bundle,
            missing_face_models,
            start_background_face_download,
        )

        ensure_seeded_from_bundle()
        if _onnx_available() and missing_face_models():
            start_background_face_download()
            logger.info("Auto-started background face model download for missing models")
    except Exception as exc:
        logger.debug("AI model seeding check skipped: %s", exc)

    try:
        elapsed = asyncio.get_event_loop().time() - t0
        logger.info("Background startup tasks finished in %.1fs", elapsed)
    except Exception:
        logger.info("Background startup tasks finished")


async def _init_device_manager_background(manager) -> None:
    """Runs after the app is already serving HTTP traffic. Probes
    device tiers and may auto-start the WSL bridge, which can take
    up to ~60s on a cold start — this MUST NOT block Uvicorn's
    startup, so it is scheduled as a background task instead of
    being awaited inside lifespan()."""
    try:
        await manager.initialize()
        active_tier = await manager.get_active_tier()
        logger.info("Device manager initialized — active tier: %s", active_tier.value)
    except Exception as exc:
        logger.warning("Device manager init failed (Tier 2 unavailable): %s", exc)

    try:
        orchestrator = manager.get_orchestrator()
        if orchestrator is not None:
            await orchestrator.cleanup_orphaned_bridge()
    except Exception as exc:
        logger.debug("Bridge orphan cleanup skipped: %s", exc)


# ---------------------------------------------------------------------------
# Lifespan (startup/shutdown)
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: init DB + recovery. Shutdown: dispose engine."""
    logger.info("Transfera v2 starting on %s:%d", HOST, PORT)

    # Expand the default asyncio executor thread pool so CPU-bound thumbnail
    # generation and AFC I/O don't queue behind each other.
    # Default is min(32, cpu_count + 4) — we double that, capped at 32.
    import concurrent.futures

    _cpu = os.cpu_count() or 4
    _pool_size = min(32, max(16, _cpu * 2))
    loop = asyncio.get_event_loop()
    loop.set_default_executor(
        concurrent.futures.ThreadPoolExecutor(
            max_workers=_pool_size,
            thread_name_prefix="uvicorn-exec",
        )
    )
    logger.info("Asyncio executor expanded to %d threads (%d CPUs)", _pool_size, _cpu)

    if not FRONTEND_DIST.is_dir():
        logger.warning(
            "Frontend dist not found at %s — API-only mode (expected for the frozen sidecar: "
            "Tauri serves its own bundled frontend, the engine only needs the API)",
            FRONTEND_DIST,
        )
    else:
        logger.info("Serving frontend from %s", FRONTEND_DIST)

    # Ensure tables exist (fast local SQLite DDL — stays on the startup
    # path so /api/health never serves before the DB is ready)
    await create_all_tables()
    logger.info("Database tables ready")

    # Everything heavy (recovery scan, resume, Tier 2 state, ExifTool,
    # AI seeding) runs after yield so health checks pass immediately.
    # The device manager probe (up to ~60s cold WSL) was already
    # backgrounded; the rest follows it now.
    app.state.startup_background_task = asyncio.create_task(_run_startup_background())

    # Fire up device manager in background — don't block server startup
    from backend.tier2_manager import get_device_manager

    manager = get_device_manager()
    app.state.device_manager_init_task = asyncio.create_task(_init_device_manager_background(manager))
    yield

    # Shutdown — teardown runs concurrently where ordering allows. The
    # transfer drain must precede engine disposal (it writes the DB), but
    # the ExifTool session close and thumbnail flush are independent of
    # it, so all three run together instead of sequentially (~15s worst
    # case before). Blocking sync closes run in threads to avoid stalling
    # the event loop.
    task = getattr(app.state, "device_manager_init_task", None)
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    startup_task = getattr(app.state, "startup_background_task", None)
    if startup_task is not None and not startup_task.done():
        startup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await startup_task

    async def _drain_transfer_tasks() -> None:
        try:
            from backend.api.routes import _active_tasks, _cancellation_events

            for sid in list(_active_tasks.keys()):
                try:
                    ev = _cancellation_events.get(sid)
                    if ev is not None:
                        ev.set()
                except Exception:
                    pass
            if _active_tasks:
                tasks = list(_active_tasks.values())
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True),
                        timeout=10.0,
                    )
                except TimeoutError:
                    logger.warning(
                        "Shutdown timed out waiting for %d transfer task(s)",
                        len(tasks),
                    )
                    for t in tasks:
                        t.cancel()
        except Exception as exc:
            logger.debug("Transfer drain skipped: %s", exc)

    async def _close_exiftool_session() -> None:
        try:
            from backend.engines.metadata_extractor import _binary_session, _exiftool_session

            await asyncio.to_thread(_exiftool_session.close)
            await asyncio.to_thread(_binary_session.close)
        except Exception:
            pass

    async def _flush_thumbnail_queue() -> None:
        try:
            from backend.engines.cache_manager import flush_thumb_worker

            await asyncio.to_thread(flush_thumb_worker, 3.0)
        except Exception:
            pass

    async def _drain_thread_runner() -> None:
        # Bounded sentinel drain + deadline join (audit item 5): the shared
        # DB bridge loop is a daemon, but in-flight writes get 2 s to land.
        try:
            from backend.engines import thread_runner as _tr

            await asyncio.to_thread(_tr.shutdown, 2.0)
        except Exception:
            pass

    await asyncio.gather(
        _drain_transfer_tasks(),
        _close_exiftool_session(),
        _flush_thumbnail_queue(),
        _drain_thread_runner(),
        return_exceptions=True,
    )

    await dispose_engine()
    logger.info("Transfera v2 shutdown complete")


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------
def create_app() -> FastAPI:
    app = FastAPI(
        title="Transfera v2",
        description="Local media backup engine",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    # CORS for Electron renderer and same-origin dev.
    # http(s)://tauri.localhost is REQUIRED: the packaged app's page runs
    # there (see frontend/src/lib/api-client.ts), and axios sends
    # Content-Type: application/json on every request, which forces a CORS
    # preflight. Without this entry all installed-app API calls are blocked
    # by the browser (permanent Engine Unavailable with a healthy engine).
    # Keep the list tight (loopback + Tauri only): an open allowlist would
    # expose the local engine to DNS-rebinding sites.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5173",  # Vite dev server
            "http://localhost:5173",
            f"http://127.0.0.1:{PORT}",
            f"http://localhost:{PORT}",
            "http://tauri.localhost",  # Tauri production shell
            "https://tauri.localhost",  # future-proof secure variant
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "*",
            "X-Thumb-Status",
            "X-Thumbnail-Status",
            "X-Thumb-Fallback",
            "X-Local-Token",
            "Retry-After",
        ],
    )

    # Consistent error envelope (validation errors + unhandled 500s without leaks)
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request, exc):  # type: ignore[no-untyped-def]
        return JSONResponse(
            status_code=422,
            content={"detail": "Validation error", "errors": exc.errors()},
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request, exc):  # type: ignore[no-untyped-def]
        logger.error("Unhandled error on %s: %s", request.url.path, exc, exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )

    # Register API routes FIRST -- these take priority over the SPA catch-all
    app.include_router(router)
    app.include_router(tier2_router)
    app.include_router(device_preview_router)
    app.include_router(intelligence_router)
    app.include_router(faces_router)
    app.include_router(curation_router)
    app.include_router(trash_router)

    # WebSocket endpoint — token required via ?token= (X-Local-Token value)
    @app.websocket("/ws/transfer/{session_id}")
    async def websocket_endpoint(websocket: WebSocket, session_id: int):
        from backend.api.auth import verify_ws_token

        token = websocket.query_params.get("token")
        if not await verify_ws_token(token):
            await websocket.close(code=4403, reason="Forbidden")
            return
        await ws_transfer(websocket, session_id)

    # Mount compiled React frontend (SPA catch-all)
    if FRONTEND_DIST.is_dir():
        app.mount(
            "/",
            SPAStaticFiles(directory=str(FRONTEND_DIST), html=True),
            name="spa",
        )
    else:
        # Fallback: return JSON status when frontend is not built
        @app.get("/")
        async def root():
            return {
                "name": "Transfera Backend API",
                "status": "active",
                "version": APP_VERSION,
                "note": "Frontend not built — run 'npm run build' in frontend/",
            }

    return app


app = create_app()


# ---------------------------------------------------------------------------
# CLI runner
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    multiprocessing.freeze_support()
    import uvicorn

    if getattr(sys, "frozen", False):
        # PyInstaller one-dir: this entry script runs as __main__, so the
        # "backend.main:app" import string cannot resolve inside the bundle
        # (uvicorn dies with "Could not import module"). Hand over the
        # already-created app object instead — identical serving behavior.
        # use_colors=False: the windowed bootloader detaches stdio
        # (sys.stdout is None), and uvicorn's color auto-detect calls
        # sys.stdout.isatty() during logging setup, which crashes boot.
        uvicorn.run(
            app,
            host=HOST,
            port=PORT,
            ws="wsproto",
            reload=False,
            log_level="info",
            use_colors=False,
        )
    else:
        uvicorn.run(
            "backend.main:app",
            host=HOST,
            port=PORT,
            ws="wsproto",
            reload=False,
            log_level="info",
        )
