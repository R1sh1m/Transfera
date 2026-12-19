"""
Transfera v2 — Metadata Extractor
ExifTool subprocess integration with automated bootstrapper and filesystem fallback.

Bootstrapper priority:
  1. Packaged read-only app resources (backend/bin/exiftool/exiftool.exe)
  2. Writable user AppData local storage (AppData/Roaming/.../bin/exiftool/exiftool.exe)
  3. Global system PATH lookup
  4. Auto-download from official distribution (Windows only, with full error handling)
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from backend.config import EXIFTOOL_DIR, PACKAGED_EXIFTOOL_DIR, PACKAGED_EXIFTOOL_EXE

logger = logging.getLogger(__name__)

# pillow-heif opener registration is LAZY (see note in device_preview):
# importing it at module top pulled PIL (+ the native extension) into engine
# cold start. It is registered on first use in the public extract_* entry
# points below, before any Pillow HEIC decode elsewhere in the process.
import threading as _heif_threading

_heif_attempted = False
_heif_lock = _heif_threading.Lock()


def _ensure_heif_opener() -> None:
    """Register the pillow-heif opener on first use (idempotent, thread-safe)."""
    global _heif_attempted
    if _heif_attempted:
        return
    with _heif_lock:
        if _heif_attempted:
            return
        _heif_attempted = True
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
            logger.debug("pillow-heif registered for HEIC/HEIF support")
        except ImportError:
            logger.warning(
                "pillow-heif not installed — HEIC files will fall back to mtime. Install with: pip install pillow-heif"
            )


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_EXIFTOOL_EXE_NAME = "exiftool.exe" if sys.platform == "win32" else "exiftool"
_LOCAL_EXIFTOOL: Path = EXIFTOOL_DIR / _EXIFTOOL_EXE_NAME
_PACKAGED_EXIFTOOL: Path = PACKAGED_EXIFTOOL_DIR / _EXIFTOOL_EXE_NAME

# Official ExifTool Windows zip download page
_EXIFTOOL_HOME = "https://exiftool.org"
_EXIFTOOL_VER_URL = "https://exiftool.org/ver.txt"
_EXIFTOOL_ZIP_PATTERN = "exiftool-{ver}_?\\.zip"

# Direct-mirror form: redirects straight to a file mirror, skipping the
# /files/.../download mirror-selection negotiation that frequently stalls
# (WinError 10060 / read timeouts). Measured ~3.6s vs ~17s to first byte.
_SF_MIRROR_URL = "https://downloads.sourceforge.net/project/exiftool/{zip}"

# Network protections
_CONNECT_TIMEOUT = 10  # seconds
_READ_TIMEOUT = 60  # seconds
_DOWNLOAD_CHUNK = 8192  # bytes

# Per-URL download retries (SourceForge mirrors are flaky; each attempt
# re-rolls mirror selection server-side).
_MAX_DOWNLOAD_ATTEMPTS = 3
_RETRY_BACKOFF_S = 2.0


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class FileMetadata:
    """Normalised metadata for a single media file."""

    file_path: str
    file_name: str
    file_size: int
    extension: str
    mime_type: str | None = None

    # Prioritised date fields (oldest -> newest preference in the scanner)
    date_taken: datetime | None = None  # EXIF DateTimeOriginal
    date_created: datetime | None = None  # EXIF CreateDate / filesystem ctime
    date_modified: datetime | None = None  # EXIF ModifyDate / filesystem mtime

    # Raw EXIF tags (if available)
    exif_tags: dict[str, str] = field(default_factory=dict)

    # Structured intelligence fields (persisted to media_items when present)
    width: int | None = None
    height: int | None = None
    duration_s: float | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------
_EXIF_DATETIME_FORMATS: list[str] = [
    "%Y:%m:%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S.%f%z",
]


def _parse_exif_datetime(raw: str | None) -> datetime | None:
    """Attempt to parse an EXIF datetime string into a timezone-aware datetime.

    EXIF DateTimeOriginal is always local time at the capture location with
    NO timezone information. Formats without an explicit timezone offset are
    treated as local time using the system timezone. Formats with an explicit
    offset (e.g. "+05:30") are parsed as-is.
    """
    if not raw or not raw.strip():
        return None
    raw = raw.strip()

    for fmt in _EXIF_DATETIME_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt
        except ValueError:
            continue
    return None


def _ts_to_datetime(ts: float) -> datetime:
    """Convert a POSIX timestamp to a UTC datetime."""
    return datetime.fromtimestamp(ts, tz=UTC)


# Capture-date candidates in priority order. DateTimeOriginal is the still-photo
# gold standard; CreationDate / MediaCreateDate / TrackCreateDate cover MOV/MP4
# (including com.apple.quicktime creation tags); CreateDate is the generic
# fallback. Files with none of these keep date_taken=None (frontend: Unknown).
_CAPTURE_DATE_KEYS: tuple[str, ...] = (
    "DateTimeOriginal",
    "CreationDate",
    "MediaCreateDate",
    "TrackCreateDate",
    "CreateDate",
)


def _pick_capture_date(tags: dict) -> datetime | None:
    """Return the first parseable capture date from *tags*, or None."""
    for key in _CAPTURE_DATE_KEYS:
        dt = _parse_exif_datetime(tags.get(key))
        if dt is not None:
            return dt
    return None


# ---------------------------------------------------------------------------
# ExifTool Bootstrapper
# ---------------------------------------------------------------------------
# Resolved absolute path to the ExifTool binary; None until bootstrap runs.
_resolved_exiftool: str | None = None
_bootstrap_done = False


def _is_real_binary(path: Path) -> bool:
    """True when *path* is a non-empty file.

    ``src-tauri/resources/`` holds 0-byte placeholders on fresh checkouts (and
    for Windows-only helpers on Linux/macOS) so ``cargo check`` / the Tauri
    build-script passes without packaging. Those placeholders must never win
    bootstrap resolution — same rule as ``_resolve_wpd_helper`` in
    ``backend/config.py``.
    """
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _bootstrap_exiftool() -> str | None:
    """
    Resolve the ExifTool binary path using a five-tier fallback:

      0. Single-file Tauri resource (src-tauri/resources/exiftool.exe, ~12 MB)
      1. Packaged read-only app resources (backend/bin/exiftool/)
      2. Writable user AppData local storage (AppData/Roaming/.../bin/exiftool/)
      3. System PATH via shutil.which()
      4. Auto-download from official source (Windows only)

    Returns the absolute path string on success, or None if unavailable.
    """
    global _resolved_exiftool, _bootstrap_done
    if _bootstrap_done:
        if _resolved_exiftool:
            logger.debug("ExifTool resolved path (cached): %s", _resolved_exiftool)
        return _resolved_exiftool
    _bootstrap_done = True

    # Tier 0: Single-file Tauri resource (preferred — 12 MB vs 33 MB tree).
    # Size-gated: fresh checkouts and non-Windows stages carry 0-byte
    # placeholders here that must not shadow a real binary further down.
    if _is_real_binary(PACKAGED_EXIFTOOL_EXE):
        logger.info("ExifTool found as single-file resource at %s", PACKAGED_EXIFTOOL_EXE)
        _resolved_exiftool = str(PACKAGED_EXIFTOOL_EXE)
        return _resolved_exiftool

    # Tier 1: Packaged binary (prioritized for Microsoft Store and offline support)
    if _is_real_binary(_PACKAGED_EXIFTOOL):
        logger.info("ExifTool found in package resources at %s", _PACKAGED_EXIFTOOL)
        _resolved_exiftool = str(_PACKAGED_EXIFTOOL)
        return _resolved_exiftool

    # Tier 2: Writable AppData local binary (fallback for non-Store download channel)
    if _is_real_binary(_LOCAL_EXIFTOOL):
        logger.info("ExifTool found in AppData local storage at %s", _LOCAL_EXIFTOOL)
        _resolved_exiftool = str(_LOCAL_EXIFTOOL)
        return _resolved_exiftool

    # Tier 3: System PATH
    path_loc = shutil.which("exiftool")
    if path_loc:
        logger.info("ExifTool found on system PATH at %s", path_loc)
        _resolved_exiftool = path_loc
        return _resolved_exiftool

    logger.info("ExifTool not found in package, AppData, or on PATH -- attempting automated download")

    # Tier 3: Auto-download (Windows only)
    if sys.platform != "win32":
        logger.warning(
            "Auto-download only supported on Windows; ExifTool unavailable -- falling back to filesystem timestamps"
        )
        return None

    try:
        downloaded = _download_exiftool()
        if downloaded and downloaded.is_file():
            _resolved_exiftool = str(downloaded)
            logger.info("ExifTool bootstrapped successfully at %s", _resolved_exiftool)
            return _resolved_exiftool
    except Exception:
        logger.warning(
            "ExifTool auto-download failed -- falling back to filesystem timestamps",
            exc_info=True,
        )

    return None


def _fetch_zip_candidates() -> list[str]:
    """
    Scrape the ExifTool homepage for Windows zip *download URLs*.

    exiftool.org no longer hosts the zips itself — the Windows builds
    (e.g. ``exiftool-13.59_32.zip`` / ``exiftool-13.59_64.zip``, where the
    underscore separates the CPU arch, NOT a version dot) live on
    SourceForge behind ``.../files/<name>.zip/download`` links.
    Reconstructing ``https://exiftool.org/<name>.zip`` therefore 404s, so
    the downloader must follow these verbatim hrefs. Returns deduplicated
    absolute URLs in page order (latest first), preferring 64-bit builds.
    """
    import re

    try:
        req = Request(
            _EXIFTOOL_HOME,
            headers={"User-Agent": "Transfera/2.0"},
        )
        with urlopen(req, timeout=_CONNECT_TIMEOUT) as resp:
            html = resp.read().decode("utf-8", errors="replace")

        # Anchor hrefs whose target is an official Windows exiftool-*.zip
        hrefs = re.findall(r"""<a[^>]*href\s*=\s*["']([^"']+)["']""", html, re.IGNORECASE)
        seen: list[str] = []
        for href in hrefs:
            # Official builds are `exiftool-<version>.zip` (dash). The dash
            # requirement excludes third-party zips like `modExiftool_101`.
            m = re.search(r"(exiftool-[\d][\d._]*\.zip)(/download)?", href, re.IGNORECASE)
            if not m:
                continue
            # Only official distribution hosts (sourceforge project files);
            # skip third-party zips (List_Exif_Metadata, modExiftool, ...).
            if "sourceforge.net/projects/exiftool/files/" not in href and not href.startswith(_EXIFTOOL_HOME):
                continue
            url = href if href.lower().endswith("/download") else href
            if url not in seen:
                seen.append(url)
        # Prefer 64-bit archives on 64-bit Windows, keep page order otherwise
        if sys.platform == "win32":
            seen.sort(key=lambda u: 0 if "_64" in u else 1)
        return seen
    except (URLError, OSError, ValueError):
        return []


def _normalise_candidate_version(zip_name_or_url: str) -> str | None:
    """Derive a display version from a scraped zip filename or URL.

    ``.../exiftool-13.59_64.zip/download`` -> ``13.59`` (trailing _32/_64
    is the CPU arch); ``exiftool-12_97.zip`` -> ``12.97``
    (legacy underscore-as-dot). The trailing SourceForge ``/download``
    suffix (and any query/fragment) is stripped before parsing.
    """
    import re

    s = zip_name_or_url.strip()
    # Strip SourceForge /download suffix, query strings, and fragments
    # before taking the basename — otherwise base is "download" and the
    # match below always fails.
    if s.lower().endswith("/download"):
        s = s[: -len("/download")]
    s = s.split("?", 1)[0].split("#", 1)[0]
    base = s.rsplit("/", 1)[-1]
    m = re.match(r"exiftool[_-]([\d._]+)\.zip$", base, re.IGNORECASE)
    if not m:
        return None
    ver = m.group(1).replace("_", ".")
    parts = ver.split(".")
    if len(parts) == 3 and parts[2] in ("32", "64"):
        ver = ".".join(parts[:2])
    return ver


def _fetch_latest_version() -> str | None:
    """
    Scrape the ExifTool homepage to find the latest Windows zip filename.
    Returns the version string (e.g. '12.97', '13.59') or None on failure.
    """
    candidates = _fetch_zip_candidates()
    if not candidates:
        return None
    return _normalise_candidate_version(candidates[0])


def _candidates_from_version_txt() -> list[str]:
    """Build SourceForge download URLs from the ``ver.txt`` endpoint.

    ``https://exiftool.org/ver.txt`` returns a bare version string
    (e.g. ``13.59``). The Windows zips are named
    ``exiftool-<ver>_64.zip`` / ``exiftool-<ver>_32.zip`` on SourceForge,
    so this reconstructs both URLs (64-bit first) without parsing HTML.
    Returns [] on any network/parse failure.
    """
    import re

    try:
        req = Request(
            _EXIFTOOL_VER_URL,
            headers={"User-Agent": "Transfera/2.0"},
        )
        with urlopen(req, timeout=_CONNECT_TIMEOUT) as resp:
            ver = resp.read().decode("utf-8", errors="replace").strip()
        if not re.fullmatch(r"\d+\.\d+", ver):
            return []
        return [
            f"https://sourceforge.net/projects/exiftool/files/exiftool-{ver}_64.zip/download",
            f"https://sourceforge.net/projects/exiftool/files/exiftool-{ver}_32.zip/download",
        ]
    except (URLError, OSError, ValueError):
        return []


def _with_mirror_variants(candidates: list[str]) -> list[str]:
    """Prepend direct-mirror URLs for each scraped SourceForge link.

    The ``.../files/<zip>/download`` page negotiates mirror selection
    before redirecting, and that negotiation is what stalls out
    (``WinError 10060`` / read timeouts). The
    ``downloads.sourceforge.net`` form redirects straight to a mirror,
    so try those first and keep the verbatim homepage links as fallback.
    Dedupes while preserving order.
    """
    out: list[str] = []
    for url in candidates:
        s = url.strip()
        if s.lower().endswith("/download"):
            s = s[: -len("/download")]
        s = s.split("?", 1)[0].split("#", 1)[0]
        zip_name = s.rsplit("/", 1)[-1]
        if zip_name.lower().endswith(".zip"):
            mirror = _SF_MIRROR_URL.format(zip=zip_name)
            if mirror not in candidates and mirror not in out:
                out.append(mirror)
    out.extend(u for u in candidates if u not in out)
    return out


def _download_exiftool(dest_dir: Path | str | None = None) -> Path | None:
    """
    Download the official ExifTool Windows zip, extract exiftool.exe,
    and clean up the archive. Returns the path to the extracted binary.

    ``dest_dir`` selects the install root (defaults to the user-data
    ``EXIFTOOL_DIR``). Release builds pass ``backend/bin/exiftool`` so the
    binary ships inside the installer and first-run works offline.

    Windows only: the official distribution channels scraped here ship
    Windows PE binaries. On Linux/macOS the backend resolves ExifTool via
    Tier 1 (pre-seeded Unix layout) or Tier 3 (system package, e.g.
    ``apt install libimage-exiftool-perl`` / ``brew install exiftool``) —
    downloading a Windows executable there would only shadow the working
    system binary, so refuse immediately.
    """
    import tempfile
    import time

    if sys.platform != "win32":
        logger.warning(
            "ExifTool auto-download is Windows-only -- on Linux/macOS install "
            "the system package (apt: libimage-exiftool-perl, brew: exiftool) "
            "and rely on PATH resolution"
        )
        return None

    candidates = _fetch_zip_candidates()
    if not candidates:
        # Homepage scrape failed (DreamHost throttling / markup change).
        # Fall back to the tiny ver.txt endpoint ("13.59") and construct
        # the canonical SourceForge URLs directly — 64-bit first.
        candidates = _candidates_from_version_txt()
    if not candidates:
        logger.warning("Could not determine latest ExifTool version from homepage")
        return None
    # Direct-mirror URLs first: they skip the stall-prone /files/
    # mirror-selection negotiation (see _with_mirror_variants).
    candidates = _with_mirror_variants(candidates)

    tmp_dir = Path(tempfile.mkdtemp(prefix="exiftool_dl_"))
    last_error: Exception | None = None
    try:
        # Try each download URL in order — older entries may have been
        # removed upstream (404), so fall through. Each URL gets several
        # attempts because SourceForge mirrors stall transiently and each
        # attempt re-rolls server-side mirror selection.
        for url in candidates:
            version = _normalise_candidate_version(url) or "unknown"
            zip_name = url.rsplit("/", 1)[-1]
            if zip_name.lower() == "download":
                zip_name = f"exiftool-{version.replace('.', '_')}.zip"
            zip_name = zip_name.split("?", 1)[0].split("#", 1)[0]
            logger.info("Downloading ExifTool %s from %s", version, url)
            zip_path = tmp_dir / zip_name
            for attempt in range(1, _MAX_DOWNLOAD_ATTEMPTS + 1):
                try:
                    req = Request(url, headers={"User-Agent": "Transfera/2.0"})
                    with urlopen(req, timeout=_READ_TIMEOUT) as resp:
                        total = int(resp.headers.get("Content-Length", 0))
                        downloaded = 0
                        with open(zip_path, "wb") as fh:
                            while True:
                                chunk = resp.read(_DOWNLOAD_CHUNK)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                downloaded += len(chunk)
                                if total and downloaded % (1024 * 1024) == 0:
                                    pct = (downloaded / total) * 100 if total else 0
                                    logger.debug(
                                        "Download progress: %d/%d bytes (%.0f%%)",
                                        downloaded,
                                        total,
                                        pct,
                                    )

                    logger.info("Download complete: %d bytes -- extracting", zip_path.stat().st_size)

                    extracted = _extract_from_zip(zip_path, dest_dir)
                    if extracted and extracted.is_file():
                        return extracted
                    # Zip downloaded but extraction found no binary — the
                    # archive itself is bad, so retrying the same URL is
                    # pointless; move on to the next candidate.
                    logger.warning("ExifTool archive from %s contained no binary -- trying next source", url)
                    break
                except (URLError, OSError, TimeoutError) as exc:
                    last_error = exc
                    # Stale partial file must not poison the next attempt.
                    with contextlib.suppress(OSError):
                        zip_path.unlink(missing_ok=True)
                    if attempt < _MAX_DOWNLOAD_ATTEMPTS:
                        wait = _RETRY_BACKOFF_S * attempt
                        logger.warning(
                            "ExifTool download failed for %s (attempt %d/%d): %s -- retrying in %.0fs",
                            url,
                            attempt,
                            _MAX_DOWNLOAD_ATTEMPTS,
                            exc,
                            wait,
                        )
                        time.sleep(wait)
                    else:
                        logger.warning("ExifTool download failed for %s: %s", url, exc)
                    continue

        logger.warning("All ExifTool download candidates failed (last: %s)", last_error)
        return None
    finally:
        # Always clean up the temp directory and zip
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _extract_from_zip(zip_path: Path, dest_dir: Path | str | None = None) -> Path | None:
    """
    Extract the ExifTool distribution from the downloaded zip into the local
    bin directory, resolving to ``<dest>/exiftool.exe``.

    ``dest_dir`` defaults to the user-data ``EXIFTOOL_DIR``; release builds
    pass ``backend/bin/exiftool`` (``PACKAGED_EXIFTOOL_DIR``) so the binary
    ships inside the installer.

    Layouts handled:
      * legacy: single dir with `exiftool.exe` / `exiftool(-k).exe` at root.
      * current (v13.59+): `exiftool(-k).exe` stub plus a bundled
        `exiftool_files/` runtime tree (perl DLLs, exiftool.pl, lib/).
        The stub locates its runtime in `exiftool_files/` next to the exe,
        so the whole tree must be extracted alongside it.
    """
    from pathlib import PurePath as _PurePath

    out_dir = Path(dest_dir) if dest_dir else EXIFTOOL_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            # Find the exiftool executable inside the archive. Current
            # official zips ship it as `exiftool(-k).exe` at the archive
            # root (upstream tells users to rename it to `exiftool.exe`;
            # the bracket options only apply when kept in the filename, so
            # our renamed copy runs without the -k pause). Match on the
            # *basename* — directory names like `exiftool_files/` must not
            # count, otherwise perl.exe would be picked by accident.
            from pathlib import PurePath as _PurePath

            wanted = _EXIFTOOL_EXE_NAME.lower()
            exe_names = [
                n
                for n in zf.namelist()
                if _PurePath(n).suffix.lower() == ".exe" and "exiftool" in _PurePath(n).stem.lower()
            ]
            if not exe_names:
                logger.warning("ExifTool executable not found inside zip archive")
                return None
            exe_names.sort(key=lambda n: 0 if n.lower().endswith(wanted) else 1)

            # Extract the executable plus its bundled runtime tree (if any).
            # The exe lives one directory below the archive root
            # (<root>/exiftool(-k).exe); strip that root so the layout lands
            # as <out_dir>/exiftool.exe + <out_dir>/exiftool_files/.
            exe_entry = exe_names[0]
            root_prefix = exe_entry.rsplit("/", 1)[0] + "/"
            target = out_dir / _EXIFTOOL_EXE_NAME

            for member in zf.namelist():
                if not member.startswith(root_prefix):
                    continue
                rel = member[len(root_prefix) :]
                if not rel or rel.endswith("/"):
                    continue
                # Zip-slip guard: stay inside out_dir
                dest = out_dir / _PurePath(rel)
                try:
                    dest.relative_to(out_dir)
                except ValueError:
                    logger.warning("Skipping suspicious zip entry: %s", member)
                    continue
                if _PurePath(rel).name.lower() == _PurePath(exe_entry).name.lower():
                    dest = target
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(dest, "wb") as dst:
                    while True:
                        chunk = src.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        dst.write(chunk)

            # Mark as executable on Unix-like systems
            if sys.platform != "win32":
                target.chmod(0o755)

            logger.info("Extracted %s -> %s", exe_entry, target)
            return target if target.is_file() else None

    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Failed to extract ExifTool zip: %s", exc)
        return None


# ---------------------------------------------------------------------------
# ExifTool extraction
# ---------------------------------------------------------------------------


def _build_exiftool_cmd() -> list[str]:
    """Build the ExifTool command list using the resolved binary path."""
    exe = _bootstrap_exiftool()
    if not exe:
        return []
    return [
        exe,
        "-json",
        "-time:all",
        "-s3",
        "-charset",
        "utf8",
    ]


def _extract_via_exiftool(file_path: Path) -> FileMetadata:
    """Run ExifTool and parse its JSON output into a FileMetadata."""
    cmd = _build_exiftool_cmd()
    if not cmd:
        return _extract_via_filesystem(file_path)

    try:
        result = subprocess.run(
            cmd + [str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            logger.warning("ExifTool returned %d for %s", result.returncode, file_path)
            return _extract_via_filesystem(file_path)

        data = json.loads(result.stdout)
        if not data:
            return _extract_via_filesystem(file_path)

        tags = data[0] if isinstance(data, list) else data

        # Extract timestamps -- ExifTool returns ISO-ish strings with -time:all.
        # _pick_capture_date covers stills (DateTimeOriginal) and MOV/MP4
        # creation tags (CreationDate / MediaCreateDate / TrackCreateDate).
        date_taken = _pick_capture_date(tags)
        date_created = _parse_exif_datetime(tags.get("CreateDate")) or _parse_exif_datetime(tags.get("CreationDate"))
        date_modified = _parse_exif_datetime(tags.get("ModifyDate"))

        stat = file_path.stat()
        fs_mtime = _ts_to_datetime(stat.st_mtime)
        exif_tags = {k: str(v) for k, v in tags.items() if v}
        try:
            from backend.engines.intelligence import structured_from_tags as _structured

            _s = _structured(tags)
        except Exception:
            _s = {}
        return FileMetadata(
            file_path=str(file_path.resolve()),
            file_name=file_path.name,
            file_size=stat.st_size,
            extension=file_path.suffix.lower(),
            mime_type=tags.get("MIMEType"),
            date_taken=date_taken,
            date_created=date_created or fs_mtime,
            date_modified=date_modified or fs_mtime,
            exif_tags=exif_tags,
            width=(_s.get("width") if isinstance(_s, dict) else None),
            height=(_s.get("height") if isinstance(_s, dict) else None),
            duration_s=(_s.get("duration_s") if isinstance(_s, dict) else None),
            camera_make=(_s.get("camera_make") if isinstance(_s, dict) else None),
            camera_model=(_s.get("camera_model") if isinstance(_s, dict) else None),
            gps_lat=(_s.get("gps_lat") if isinstance(_s, dict) else None),
            gps_lon=(_s.get("gps_lon") if isinstance(_s, dict) else None),
        )
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        logger.warning(
            "ExifTool failed for %s: %s -- using filesystem fallback",
            file_path,
            exc,
        )
        return _extract_via_filesystem(file_path)


# ---------------------------------------------------------------------------
# ExifTool -stay_open persistent batch session
# ---------------------------------------------------------------------------
import io as _io
import queue as _queue
import threading as _threading


class _ExifToolSession:
    """
    Persistent ExifTool process using ``-stay_open True -@ -``.

    Instead of spawning a new ``exiftool.exe`` per file (50-200 ms overhead on
    Windows per spawn), this keeps one process alive and sends file paths over
    stdin, reading JSON back from stdout.  A single lock serialises calls so it
    is safe to call from multiple threads.

    The session is lazy-started on first use and transparently restarted if
    the process dies unexpectedly.
    """

    _SENTINEL = "{ready}"
    _MAX_ITEMS_BEFORE_RECYCLE = 1000

    def __init__(self) -> None:
        self._lock = _threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stdout_queue: _queue.Queue[bytes] = _queue.Queue()
        self._reader_thread: _threading.Thread | None = None
        self._items_processed: int = 0

    def _read_stdout_loop(self, stdout: _io.BufferedReader, q: _queue.Queue[bytes]) -> None:
        """Daemon thread reading lines from stdout and putting them in the queue."""
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(b"")  # sentinel for EOF

    def _start(self) -> bool:
        """Start the persistent ExifTool process. Returns False if unavailable."""
        exe = _bootstrap_exiftool()
        if not exe:
            return False
        try:
            self._proc = subprocess.Popen(
                [
                    exe,
                    "-stay_open",
                    "True",
                    "-@",
                    "-",
                    "-common_args",
                    "-json",
                    "-time:all",
                    "-s3",
                    "-charset",
                    "utf8",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._items_processed = 0
            logger.info("ExifTool stay_open session started (PID %d)", self._proc.pid)

            # Start the reader thread
            self._stdout_queue = _queue.Queue()
            self._reader_thread = _threading.Thread(
                target=self._read_stdout_loop,
                args=(self._proc.stdout, self._stdout_queue),
                daemon=True,
                name="exiftool-reader",
            )
            self._reader_thread.start()

            return True
        except OSError as exc:
            logger.warning("ExifTool stay_open failed to start: %s", exc)
            self._proc = None
            self._items_processed = 0
            return False

    def _ensure_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        return self._start()

    def _send_command(self, paths: list[Path]) -> str | None:
        """Send paths to ExifTool and return raw JSON stdout, or None on failure."""
        if self._proc is None or self._proc.stdin is None:
            return None

        # Each path on its own line, terminated by -execute\n
        cmd_block = "\n".join(str(p) for p in paths) + "\n-execute\n"
        try:
            self._proc.stdin.write(cmd_block.encode("utf-8"))
            self._proc.stdin.flush()
        except OSError as exc:
            logger.warning("ExifTool stay_open stdin write failed: %s", exc)
            return None

        buf = _io.BytesIO()
        while True:
            try:
                # 10.0 seconds timeout to prevent thread deadlock
                line = self._stdout_queue.get(timeout=10.0)
            except _queue.Empty:
                logger.warning("ExifTool command timed out! Terminating hung process...")
                try:
                    if self._proc:
                        self._proc.kill()
                        self._proc.wait(timeout=2.0)
                except Exception:
                    pass
                self._proc = None
                self._items_processed = 0
                return None

            if not line:
                return None  # EOF — process died or was terminated
            stripped = line.decode("utf-8", errors="replace").rstrip()
            if stripped == self._SENTINEL:
                break
            buf.write(line)

        return buf.getvalue().decode("utf-8", errors="replace")

    def extract_batch(self, paths: list[Path]) -> dict[str, FileMetadata]:
        """
        Extract metadata for all *paths* in a single ExifTool round-trip.

        Returns a dict mapping resolved path str -> FileMetadata.
        Falls back to filesystem extraction for any paths that fail.
        """
        if not paths:
            return {}

        with self._lock:
            if not self._ensure_running():
                return {str(p.resolve()): _extract_via_filesystem(p) for p in paths}
            raw = self._send_command(paths)
            if raw is None:
                logger.warning("ExifTool stay_open died mid-batch; will restart on next call")
                self._proc = None
                self._items_processed = 0
                return {str(p.resolve()): _extract_via_filesystem(p) for p in paths}

            self._items_processed += len(paths)
            if self._items_processed >= self._MAX_ITEMS_BEFORE_RECYCLE:
                logger.info(
                    "ExifTool session processed %d items; recycling process to prevent memory bloat",
                    self._items_processed,
                )
                self._close_process_locked()

        # Parse JSON outside the lock
        try:
            data = json.loads(raw) if raw.strip() else []
            if isinstance(data, dict):
                data = [data]
        except json.JSONDecodeError as exc:
            logger.warning("ExifTool batch JSON parse failed: %s", exc)
            data = []

        # ExifTool reports SourceFile for each record
        exiftool_by_path: dict[str, dict] = {}
        for record in data:
            if isinstance(record, dict):
                src = record.get("SourceFile") or ""
                exiftool_by_path[src] = record

        results: dict[str, FileMetadata] = {}
        for path in paths:
            resolved = str(path.resolve())
            tags = exiftool_by_path.get(resolved) or exiftool_by_path.get(str(path)) or {}
            if not tags:
                results[resolved] = _extract_via_filesystem(path)
                continue
            try:
                stat = path.stat()
                date_taken = _pick_capture_date(tags)
                date_created = _parse_exif_datetime(tags.get("CreateDate")) or _parse_exif_datetime(
                    tags.get("CreationDate")
                )
                date_modified_tag = _parse_exif_datetime(tags.get("ModifyDate"))
                fs_mtime = _ts_to_datetime(stat.st_mtime)
                exif_tags = {k: str(v) for k, v in tags.items() if v}
                try:
                    from backend.engines.intelligence import structured_from_tags as _structured_batch

                    _sb = _structured_batch(tags)
                except Exception:
                    _sb = {}
                results[resolved] = FileMetadata(
                    file_path=resolved,
                    file_name=path.name,
                    file_size=stat.st_size,
                    extension=path.suffix.lower(),
                    mime_type=tags.get("MIMEType"),
                    date_taken=date_taken,
                    date_created=date_created or fs_mtime,
                    date_modified=date_modified_tag or fs_mtime,
                    exif_tags=exif_tags,
                    width=(_sb.get("width") if isinstance(_sb, dict) else None),
                    height=(_sb.get("height") if isinstance(_sb, dict) else None),
                    duration_s=(_sb.get("duration_s") if isinstance(_sb, dict) else None),
                    camera_make=(_sb.get("camera_make") if isinstance(_sb, dict) else None),
                    camera_model=(_sb.get("camera_model") if isinstance(_sb, dict) else None),
                    gps_lat=(_sb.get("gps_lat") if isinstance(_sb, dict) else None),
                    gps_lon=(_sb.get("gps_lon") if isinstance(_sb, dict) else None),
                )
            except Exception as exc:
                logger.debug("Batch metadata parse error for %s: %s", path.name, exc)
                results[resolved] = _extract_via_filesystem(path)

        return results

    def _close_process_locked(self) -> None:
        """Gracefully shut down the persistent ExifTool process. Assumes self._lock held."""
        if self._proc is not None:
            if self._proc.poll() is None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write(b"-stay_open\nFalse\n")
                        self._proc.stdin.flush()
                        self._proc.stdin.close()
                    self._proc.wait(timeout=2.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None
        self._items_processed = 0

    def close(self) -> None:
        """Gracefully shut down the persistent ExifTool process."""
        with self._lock:
            self._close_process_locked()
            logger.info("ExifTool stay_open session closed")


# Module-level singleton — one persistent ExifTool process per backend process
_exiftool_session = _ExifToolSession()


class _ExifToolBinarySession:
    """
    Persistent ExifTool process for raw binary extraction (embedded JPEGs).

    Same stay-open mechanics as :class:`_ExifToolSession`, but each command
    runs ``-b -ThumbnailImage <path>`` and the raw bytes (which may contain
    ``\\n``) are accumulated until the exact ``{ready}`` sentinel line. The
    sentinel line itself is discarded; embedded newlines inside the payload
    are preserved because ``readline`` keeps its delimiter.
    """

    _SENTINEL = b"{ready}\n"
    _SENTINEL_BYTES = b"{ready}"

    def __init__(self) -> None:
        self._lock = _threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stdout_queue: _queue.Queue[bytes] = _queue.Queue()
        self._reader_thread: _threading.Thread | None = None

    def _start(self) -> bool:
        exe = _bootstrap_exiftool()
        if not exe:
            return False
        try:
            self._proc = subprocess.Popen(
                [exe, "-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._stdout_queue = _queue.Queue()
            self._reader_thread = _threading.Thread(
                target=_ExifToolSession._read_stdout_loop,
                args=(self, self._proc.stdout, self._stdout_queue),
                daemon=True,
                name="exiftool-binary-reader",
            )
            self._reader_thread.start()
            return True
        except OSError as exc:
            logger.warning("ExifTool binary stay_open failed to start: %s", exc)
            self._proc = None
            return False

    def _ensure_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        return self._start()

    def extract_thumbnail(self, path: Path) -> bytes | None:
        """Return embedded JPEG bytes for *path*, or None."""
        with self._lock:
            if not self._ensure_running():
                return None
            assert self._proc is not None and self._proc.stdin is not None
            for tag in ("-ThumbnailImage", "-PreviewImage", "-JpgFromRaw"):
                cmd_block = f"-b\n{tag}\n{path}\n-execute\n"
                try:
                    self._proc.stdin.write(cmd_block.encode("utf-8"))
                    self._proc.stdin.flush()
                except OSError:
                    self._proc = None
                    return None
                buf = _io.BytesIO()
                while True:
                    try:
                        line = self._stdout_queue.get(timeout=10.0)
                    except _queue.Empty:
                        logger.warning("ExifTool binary command timed out; recycling session")
                        try:
                            if self._proc:
                                self._proc.kill()
                        except Exception:
                            pass
                        self._proc = None
                        return None
                    if not line:
                        self._proc = None
                        return None
                    stripped = line.rstrip(b"\r\n")
                    if stripped == self._SENTINEL_BYTES:
                        break
                    if stripped.endswith(self._SENTINEL_BYTES):
                        buf.write(stripped[: -len(self._SENTINEL_BYTES)])
                        break
                    buf.write(line)
                data = buf.getvalue()
                if len(data) > 100:
                    return data
            return None

    def close(self) -> None:
        """Gracefully shut down the persistent ExifTool binary process."""
        with self._lock:
            if self._proc is not None:
                if self._proc.poll() is None:
                    try:
                        if self._proc.stdin:
                            self._proc.stdin.write(b"-stay_open\nFalse\n")
                            self._proc.stdin.flush()
                            self._proc.stdin.close()
                        self._proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass
                self._proc = None


_binary_session = _ExifToolBinarySession()


def extract_embedded_thumbnail_bytes(file_path: str | Path) -> bytes | None:
    """Embedded JPEG thumbnail via the persistent binary session.

    Falls back to None (callers keep their one-shot/Pillow fallbacks) when
    ExifTool is unavailable or the file has no embedded preview.
    """
    try:
        return _binary_session.extract_thumbnail(Path(file_path))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Filesystem fallback
# ---------------------------------------------------------------------------
def _extract_via_filesystem(file_path: Path) -> FileMetadata:
    """Derive metadata purely from the OS filesystem."""
    stat = file_path.stat()
    mtime = _ts_to_datetime(stat.st_mtime)
    # On Windows st_ctime is "creation time" (not change time) and os.utime
    # cannot set it, so we mirror mtime for date_created to keep sort stable.
    return FileMetadata(
        file_path=str(file_path.resolve()),
        file_name=file_path.name,
        file_size=stat.st_size,
        extension=file_path.suffix.lower(),
        mime_type=None,
        date_taken=None,
        date_created=mtime,
        date_modified=mtime,
        exif_tags={},
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def extract_metadata(file_path: str | Path) -> FileMetadata:
    """
    Extract metadata for a single file.

    Uses ExifTool when available; falls back to filesystem timestamps.
    For bulk directory scans, prefer ``extract_metadata_batch()`` which uses
    a persistent ExifTool session and is dramatically faster.
    """
    _ensure_heif_opener()
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"No such file: {path}")

    if _bootstrap_exiftool():
        # Prefer the persistent stay-open session: one ~15 ms round-trip
        # instead of a ~500 ms process spawn per file on Windows. The
        # one-shot subprocess remains as fallback (session dead), then
        # filesystem timestamps.
        try:
            via_session = _exiftool_session.extract_batch([path]).get(str(path))
            if via_session is not None:
                return via_session
        except Exception:
            pass
        return _extract_via_exiftool(path)
    return _extract_via_filesystem(path)


def extract_metadata_batch(file_paths: list[Path]) -> dict[str, FileMetadata]:
    """
    Extract metadata for a list of files in ExifTool round-trips.

    Uses the module-level ``_ExifToolSession`` (``-stay_open True``) to keep
    ExifTool alive between calls, avoiding per-file subprocess creation overhead.

    Large lists are chunked (audit item 3: 32 files per round-trip) so one
    giant camera roll never holds a single ExifTool command + JSON payload
    unbounded in memory, and a mid-batch process death only loses one chunk
    (which falls back to filesystem timestamps per file).

    Returns a dict mapping resolved path string -> FileMetadata.
    Falls back gracefully to filesystem extraction if ExifTool is unavailable.
    """
    _ensure_heif_opener()
    if not file_paths:
        return {}

    if _bootstrap_exiftool():
        return extract_metadata_batched(file_paths)

    return {str(p.resolve()): _extract_via_filesystem(p) for p in file_paths}


_EXIF_BATCH_CHUNK_SIZE = 32


def extract_metadata_batched(
    file_paths: list[Path], chunk_size: int = _EXIF_BATCH_CHUNK_SIZE
) -> dict[str, FileMetadata]:
    """Chunked variant of :func:`extract_metadata_batch` (20–50 files/chunk).

    Each chunk is one stay-open round-trip; failures degrade per-chunk to
    filesystem extraction without losing the whole batch.
    """
    _ensure_heif_opener()
    if not file_paths:
        return {}
    chunk_size = max(1, min(chunk_size, 50))
    results: dict[str, FileMetadata] = {}
    for start in range(0, len(file_paths), chunk_size):
        chunk = file_paths[start : start + chunk_size]
        try:
            results.update(_exiftool_session.extract_batch(chunk))
        except Exception as exc:
            logger.warning("ExifTool chunk [%d:%d] failed, filesystem fallback: %s", start, start + len(chunk), exc)
            for p in chunk:
                try:
                    results[str(p.resolve())] = _extract_via_filesystem(p)
                except Exception:
                    continue
    return results
