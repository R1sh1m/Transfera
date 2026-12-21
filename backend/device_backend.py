"""
Transfera v2 -- DeviceBackend Abstraction
Three-tier waterfall: AFC (Apple driver) -> WPD (Windows Portable Devices)
-> WSL2/usbipd-win bridge.  Every device operation flows through this chain
automatically; the caller never picks a backend.

Order rationale:
  1. AFC -- first-party Apple support, fastest and most feature-complete when
     the Apple Mobile Device Support driver is installed.
  2. WPD -- device-agnostic, works via the Windows WPD COM API through a
     small native helper.  Engages when Apple drivers are absent or broken.
  3. WSL2 bridge -- last resort, routes through a Linux userspace stack
     inside WSL2.  Requires usbipd-win and a running bridge.

A per-device preference is persisted (keyed by stable serial, not display
name) so the last-successful tier is tried first on next connection -- but
the full waterfall always runs if that tier fails this time.

A global "prefer_tier2" setting lets users opt out of the Apple driver
entirely (off by default).

iOS Isolation:
  When prefer_tier2 is True AND the serial is recognised as an iOS device
  (40-char hex UDID or UUID pattern), the waterfall bypasses WPD entirely.
  WPD is an MTP-only transport incapable of full iOS filesystem access;
  routing iOS queries through it would always fail or return an empty DCIM-only
  view.  The isolation ensures the Tier 2 WSL bridge (or Tier 1 AFC) is used
  exclusively for genuine iOS devices, while WPD continues to serve other
  MTP devices (cameras, Android phones) unaffected.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import quote as _url_quote

from backend.ios_device import (
    AFCFileReader,
    DeviceFileInfo,
    DeviceStatus,
    IOSDevice,
    canonical_device_serial,
    check_driver_status,
    drop_afc_slots,
    invalidate_trust_cache,
    is_ios_support_available,
)
from backend.ios_device import (
    browse_device_directory as _browse_tier1,
)
from backend.ios_device import (
    get_device_file_info as _file_info_tier1,
)
from backend.ios_device import (
    list_ios_devices as _list_tier1,
)
from backend.ios_device import (
    read_device_file as _read_tier1,
)

try:
    from pymobiledevice3.exceptions import (
        ConnectionFailedToUsbmuxdError,
        DeviceHasPasscodeSetError,
        FatalPairingError,
        MuxException,
        NotPairedError,
        PairingDialogResponsePendingError,
        PasscodeRequiredError,
        UserDeniedPairingError,
    )

    _HAS_PYMOBILE_EXC = True
except ImportError:
    _HAS_PYMOBILE_EXC = False

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_PREFERENCE_DIR = Path.home() / ".transfera"
_DEVICE_TIER_FILE = _PREFERENCE_DIR / "device_tier_preferences.json"
_DEVICE_TIER_USER_FILE = _PREFERENCE_DIR / "device_tier_user_prefs.json"

# Valid per-device user override values. "auto" clears the override.
_VALID_USER_TIERS = frozenset({"auto", "tier1", "wpd", "tier2"})

# Empty-poll hysteresis: a single poll that finds nothing (transient usbmux
# miss right after plug/unlock) must not wipe the tier map, persisted prefs,
# or known-iOS set. Only after this many *consecutive* empty polls is the
# last-known state purged.
_EMPTY_LIST_PURGE_THRESHOLD = 3

# Regex for iOS UDID detection.
# iOS UDIDs are either 40-character hex strings or the "0000XXXX-XXXXXXXX"
# UUID format used by newer devices.  WPD device paths start with "\\?\" or
# contain "vid_" (USB VID substring).
_IOS_UDID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{8})$")
_WPD_PATH_PREFIX = "\\\\?\\"

# Bare 40-hex UDID search (WPD PnP IDs embed it among separators, e.g.
# USB#VID_05AC&PID_12A8#<UDID>#{...}).
_WPD_UDID_SEARCH_RE = re.compile(r"[0-9a-fA-F]{40}")


def _is_apple_wpd_row(serial: str, name: str, model: str) -> bool:
    """Heuristic: does this WPD row look like an Apple mobile device?"""
    blob = f"{serial or ''} {name or ''} {model or ''}".lower()
    return ("apple" in blob) or ("vid_05ac" in blob) or ("iphone" in blob) or ("ipad" in blob)


def _drop_shadowed_wpd_rows(
    devices: list[IOSDevice],
    row_tiers: dict[str, DeviceAccessTier],
) -> list[IOSDevice]:
    """Drop WPD rows shadowed by a READY Tier 1/2 row for the same phone.

    One physical iPhone shows up twice when its WPD PnP id does not embed
    the UDID (e.g. SWD#WPDBUSENUM form), defeating the UDID-substring check
    in the listing loop. Tier 1/2 supersede WPD for the same device, so a
    shadowed WPD row is never usable-extra.

    A WPD row is dropped when it looks like an Apple device AND either:
      (a) its id embeds a UDID matching a READY non-WPD row (exact), or
      (b) it is the single Apple WPD row next to a single READY non-WPD
          Apple row (same-phone heuristic).

    Rule (b) deliberately requires exactly-one-of-each: with two physical
    iPhones the row counts differ and nothing is dropped. WPD rows are kept
    whenever no READY Apple row exists (the fallback path).
    """
    apple_wpd = [
        d
        for d in devices
        if row_tiers.get(d.serial) == DeviceAccessTier.WPD and _is_apple_wpd_row(d.serial, d.name, d.model)
    ]
    if not apple_wpd:
        return devices
    ready_nonwpd = [
        d for d in devices if row_tiers.get(d.serial) != DeviceAccessTier.WPD and d.status == DeviceStatus.READY
    ]
    ready_apple = [d for d in ready_nonwpd if _is_apple_wpd_row(d.serial, d.name, d.model)]
    if not ready_apple:
        return devices

    drop_serials: set[str] = set()
    # Canonical identity: a Tier-1 UDID row and a WPD PnP path embedding
    # that UDID share one canonical key (case-insensitive).
    ready_canonicals: set[str] = set()
    for r in ready_nonwpd:
        if r.serial:
            try:
                ready_canonicals.add(canonical_device_serial(r.serial))
            except Exception:
                pass
    for w in apple_wpd:
        blob = (w.serial or "").replace("-", "").lower()
        udid_shadow = any((r.serial or "").replace("-", "").lower() in blob for r in ready_nonwpd if r.serial)
        try:
            canon_shadow = canonical_device_serial(w.serial) in ready_canonicals
        except Exception:
            canon_shadow = False
        lone_shadow = len(apple_wpd) == 1 and len(ready_apple) == 1
        if udid_shadow or canon_shadow or lone_shadow:
            drop_serials.add(w.serial)

    if drop_serials:
        logger.info(
            "DeviceBackend: dropping %d WPD row(s) shadowed by ready Tier 1/2 rows: %s",
            len(drop_serials),
            sorted(drop_serials),
        )
    return [d for d in devices if d.serial not in drop_serials]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_ios_serial(serial: str) -> bool:
    """Return True if *serial* looks like an iOS UDID rather than a WPD PnP path.

    iOS UDID formats:
      - Legacy: 40 hex characters (e.g. "a4c1e2f3b5d6789012345678abcdef0123456789")
      - Modern: 8-hex + hyphen + 8-hex (e.g. "00008100-1234ABCD")

    WPD device paths start with ``\\\\?\\`` or contain ``vid_``.
    """
    if serial.startswith(_WPD_PATH_PREFIX) or "vid_" in serial.lower():
        return False
    return bool(_IOS_UDID_RE.match(serial))


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class DeviceAccessTier(str, Enum):
    TIER_1 = "tier1"
    TIER_2 = "tier2"
    WPD = "wpd"
    NONE = "none"


# ---------------------------------------------------------------------------
# Tier probe result (for error reporting when both tiers fail)
# ---------------------------------------------------------------------------
@dataclass
class TierProbeResult:
    tier: DeviceAccessTier
    available: bool
    error: str | None = None
    details: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Abstract DeviceBackend protocol
# ---------------------------------------------------------------------------
class DeviceBackend(ABC):
    """
    Abstract interface for device operations.
    Both Tier 1 (Apple driver) and Tier 2 (WSL bridge) implement this.
    """

    @property
    @abstractmethod
    def tier(self) -> DeviceAccessTier:
        """Which tier this backend represents."""
        ...

    @property
    @abstractmethod
    def is_configured(self) -> bool:
        """Whether this backend is configured and could potentially serve requests."""
        ...

    @abstractmethod
    async def is_available(self) -> TierProbeResult:
        """
        Probe whether this backend can serve requests right now.
        Returns a TierProbeResult with availability + error details.
        """
        ...

    @abstractmethod
    async def list_devices(self) -> list[IOSDevice]:
        """Enumerate connected iOS devices via this backend."""
        ...

    @abstractmethod
    async def browse(self, serial: str, path: str) -> list[DeviceFileInfo]:
        """List contents of a directory on the device."""
        ...

    @abstractmethod
    async def file_info(self, serial: str, path: str) -> DeviceFileInfo:
        """Get metadata for a single file/directory on the device."""
        ...

    @abstractmethod
    async def read_file(self, serial: str, path: str) -> bytes:
        """Read entire file contents from the device."""
        ...

    @abstractmethod
    async def read_partial(self, serial: str, path: str, max_bytes: int) -> bytes | None:
        """Read up to *max_bytes* from the start of a file (thumbnail fast path).

        Returns None when a prefix read is unsupported or fails; callers
        fall back to a full read.
        """
        ...

    @abstractmethod
    def create_file_reader(self, serial: str, path: str) -> Any:
        """
        Create an async file-like reader for streaming large files.
        Returns either an AFCFileReader (Tier 1) or _BridgeFileReader (Tier 2).
        """
        ...  # type: ignore[return]


# ---------------------------------------------------------------------------
# Tier 1: Native Windows + Apple driver
# ---------------------------------------------------------------------------
class Tier1Backend(DeviceBackend):
    """Direct access via pymobiledevice3 on Windows (requires Apple Mobile Device Support)."""

    @property
    def tier(self) -> DeviceAccessTier:
        return DeviceAccessTier.TIER_1

    @property
    def is_configured(self) -> bool:
        """Tier 1 is always 'configured' -- availability depends on the driver."""
        return True

    async def is_available(self) -> TierProbeResult:
        if not is_ios_support_available():
            return TierProbeResult(
                tier=self.tier,
                available=False,
                error="pymobiledevice3 not installed",
                details={"import_error": "pymobiledevice3 import failed"},
            )
        status = await asyncio.to_thread(check_driver_status)
        if status == "ready":
            return TierProbeResult(tier=self.tier, available=True)
        return TierProbeResult(
            tier=self.tier,
            available=False,
            error=f"Apple driver status: {status}",
            details={"driver_status": status},
        )

    async def list_devices(self) -> list[IOSDevice]:
        return await _list_tier1()

    async def browse(self, serial: str, path: str) -> list[DeviceFileInfo]:
        return await _browse_tier1(serial, path)

    async def file_info(self, serial: str, path: str) -> DeviceFileInfo:
        return await _file_info_tier1(serial, path)

    async def read_file(self, serial: str, path: str) -> bytes:
        return await _read_tier1(serial, path)

    async def read_partial(self, serial: str, path: str, max_bytes: int) -> bytes | None:
        from backend.ios_device import read_device_file_partial as _read_partial_tier1

        return await _read_partial_tier1(serial, path, max_bytes)

    def create_file_reader(self, serial: str, path: str) -> Any:
        return AFCFileReader(serial, path)


# ---------------------------------------------------------------------------
# Tier 2: WSL2 + usbipd-win bridge
# ---------------------------------------------------------------------------
class Tier2Backend(DeviceBackend):
    """
    Access via WSL2 + usbipd-win bridge.
    Communicates with the bridge service running inside WSL2 via HTTP.
    """

    def __init__(self):
        self._bridge_url: str | None = None

    @property
    def tier(self) -> DeviceAccessTier:
        return DeviceAccessTier.TIER_2

    @property
    def is_configured(self) -> bool:
        """Tier 2 is configured only when the bridge URL is set."""
        return self._bridge_url is not None

    def set_bridge_url(self, url: str) -> None:
        self._bridge_url = url

    async def is_available(self) -> TierProbeResult:
        if self._bridge_url is None:
            return TierProbeResult(
                tier=self.tier,
                available=False,
                error="No bridge URL configured",
            )
        try:
            import aiohttp

            async with (
                aiohttp.ClientSession() as session,
                session.get(
                    f"{self._bridge_url}/api/ios-devices",
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp,
            ):
                if resp.status == 200:
                    return TierProbeResult(tier=self.tier, available=True)
                return TierProbeResult(
                    tier=self.tier,
                    available=False,
                    error=f"Bridge returned HTTP {resp.status}",
                )
        except Exception as exc:
            return TierProbeResult(
                tier=self.tier,
                available=False,
                error=f"Bridge unreachable: {exc}",
            )

    async def list_devices(self) -> list[IOSDevice]:
        import aiohttp

        devices: list[IOSDevice] = []
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.get(
                    f"{self._bridge_url}/api/ios-devices",
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp,
            ):
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning(
                        "Tier2 list_devices: bridge returned %d: %s",
                        resp.status,
                        body[:200],
                    )
                    return devices
                data = await resp.json()
                for d in data.get("devices", []):
                    devices.append(
                        IOSDevice(
                            serial=d["serial"],
                            name=d.get("name", "Unknown"),
                            model=d.get("model", "iPhone"),
                            ios_version=d.get("ios_version", "unknown"),
                            connection_type=d.get("connection_type", "USB"),
                            status=DeviceStatus(d.get("status", "ready")),
                        )
                    )
        except aiohttp.ClientError as exc:
            logger.warning("Tier2 list_devices: connection failed: %s", exc)
        except Exception as exc:
            logger.warning("Tier2 list_devices: unexpected error: %s", exc)
        return devices

    async def browse(self, serial: str, path: str) -> list[DeviceFileInfo]:
        import aiohttp

        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self._bridge_url}/api/ios-devices/browse",
                json={"serial": serial, "path": path},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp,
        ):
            if resp.status != 200:
                try:
                    body = await resp.json()
                except Exception:
                    body = {}
                detail = body.get("detail", body.get("message", "Browse failed"))
                status = body.get("status", "error")
                # Map bridge error statuses to appropriate exceptions so the
                # waterfall can detect and propagate them cleanly.
                if status == "locked":
                    raise DeviceLockedError(serial, detail)
                if status == "not_trusted":
                    raise DeviceNotTrustedError(serial, detail)
                raise RuntimeError(detail)
            data = await resp.json()
            return [
                DeviceFileInfo(
                    name=e["name"],
                    path=e["path"],
                    is_dir=e["is_dir"],
                    size=e["size"],
                    mtime=e["mtime"],
                )
                for e in data.get("entries", [])
            ]

    async def file_info(self, serial: str, path: str) -> DeviceFileInfo:
        import aiohttp

        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self._bridge_url}/api/ios-devices/file-info",
                json={"serial": serial, "path": path},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp,
        ):
            if resp.status != 200:
                error = await resp.json()
                raise RuntimeError(error.get("detail", "File info failed"))
            data = await resp.json()
            return DeviceFileInfo(
                name=data["name"],
                path=data["path"],
                is_dir=data["is_dir"],
                size=data["size"],
                mtime=data["mtime"],
            )

    async def read_file(self, serial: str, path: str) -> bytes:
        import aiohttp

        async with (
            aiohttp.ClientSession() as session,
            session.get(
                f"{self._bridge_url}/api/ios-devices/file/{_url_quote(serial, safe='')}{path}",
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp,
        ):
            if resp.status != 200:
                try:
                    body = await resp.json()
                    detail = body.get("detail", "")
                except Exception:
                    detail = (await resp.text())[:200]
                raise RuntimeError(f"File read failed (HTTP {resp.status}): {detail}")
            return await resp.read()

    async def read_partial(self, serial: str, path: str, max_bytes: int) -> bytes | None:
        # Range-first prefix read (audit item 2): ask the bridge for only the
        # first max_bytes via HTTP Range so thumbnails/EXIF never pay a full
        # download. Falls back to full-download-truncate on bridges without
        # Range support. Same bytes as before, just cheaper.
        try:
            import aiohttp

            capped = max(0, max_bytes)
            async with (
                aiohttp.ClientSession() as session,
                session.get(
                    f"{self._bridge_url}/api/ios-devices/file/{_url_quote(serial, safe='')}{path}",
                    headers={"Range": f"bytes=0-{capped - 1}"} if capped > 0 else {},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp,
            ):
                if resp.status in (200, 206):
                    data = await resp.read()
                    if data:
                        return data[:capped] if len(data) > capped else data
                    return None
        except Exception:
            pass
        try:
            data = await self.read_file(serial, path)
        except Exception:
            return None
        if not data:
            return None
        return data[:max_bytes] if len(data) > max_bytes else data

    def create_file_reader(self, serial: str, path: str) -> Any:  # type: ignore[override]
        if self._bridge_url is not None:
            return _BridgeFileReader(serial, path, self._bridge_url)
        from backend.ios_device import AFCFileReader

        return AFCFileReader(serial, path)


# ---------------------------------------------------------------------------
# Bridge file reader (Tier 2 streaming)
# ---------------------------------------------------------------------------
# Streaming reads are capped (audit item 5): a wedged bridge must fail the
# file, never buffer an unbounded response into memory.
_BRIDGE_MAX_READ_BYTES = 512 * 1024 * 1024
_BRIDGE_CLOSE_TIMEOUT_S = 2.0


class _BridgeFileReader:
    """Async file reader that streams from the WSL bridge instead of buffering the entire file."""

    def __init__(self, serial: str, path: str, bridge_url: str):
        self.serial = serial
        self.path = path
        self._bridge_url = bridge_url
        self._session = None
        self._resp = None
        self._pos = 0
        self._size = 0

    async def open(self):
        import aiohttp

        self._session = aiohttp.ClientSession()
        try:
            self._resp = await self._session.get(
                f"{self._bridge_url}/api/ios-devices/file/{_url_quote(self.serial, safe='')}{self.path}",
                timeout=aiohttp.ClientTimeout(total=60),
            )
            if self._resp.status != 200:
                raise RuntimeError(f"Failed to open file: {self._resp.status}")

            content_length = self._resp.headers.get("Content-Length")
            if content_length is not None:
                try:
                    self._size = int(content_length)
                except (ValueError, TypeError):
                    self._size = 0
        except Exception:
            if self._resp is not None:
                self._resp.close()
            if self._session is not None:
                await self._session.close()
            self._resp = None
            self._session = None
            raise
        return self

    async def read(self, n: int = -1) -> bytes:
        if self._resp is None:
            return b""
        if n == -1:
            # Stream with a hard cap so a misbehaving bridge cannot OOM us.
            chunks: list[bytes] = []
            total = 0
            while total < _BRIDGE_MAX_READ_BYTES:
                want = min(4 * 1024 * 1024, _BRIDGE_MAX_READ_BYTES - total)
                chunk = await self._resp.content.read(want)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                self._pos += len(chunk)
            return b"".join(chunks)
        elif n <= 0:
            return b""
        else:
            n = min(n, _BRIDGE_MAX_READ_BYTES - self._pos) if self._pos < _BRIDGE_MAX_READ_BYTES else 0
            if n <= 0:
                return b""
            chunk = await self._resp.content.read(n)
            self._pos += len(chunk)
            return chunk

    async def close(self, lock_timeout: float = _BRIDGE_CLOSE_TIMEOUT_S):
        """Bounded teardown (audit item 5): never hang shutdown on a wedged bridge."""
        if self._resp is not None:
            try:
                await asyncio.wait_for(asyncio.to_thread(self._resp.close), timeout=lock_timeout)
            except Exception:
                pass
            self._resp = None
        if self._session is not None:
            try:
                await asyncio.wait_for(self._session.close(), timeout=lock_timeout)
            except Exception:
                pass
            self._session = None
        self._pos = 0

    async def __aenter__(self):
        return await self.open()

    async def __aexit__(self, *args):
        await self.close()

    @property
    def size(self) -> int:
        return self._size

    @property
    def position(self) -> int:
        return self._pos


# ---------------------------------------------------------------------------
# Per-device tier preference persistence
# ---------------------------------------------------------------------------
def _load_device_tier_prefs() -> dict[str, str]:
    """Load persisted per-device tier preferences from disk.

    Keys are canonical device serials (see ``canonical_device_serial``):
    legacy files keyed by raw WPD PnP paths are migrated on load so a
    sticky WPD preference does not survive Tier-1 recovery under a new
    key. On canonical collision the most capable tier wins
    (tier1 > tier2 > wpd > none).
    """
    if _DEVICE_TIER_FILE.exists():
        try:
            raw: dict[str, str] = json.loads(_DEVICE_TIER_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
        migrated: dict[str, str] = {}
        _rank = {"tier1": 3, "tier2": 2, "wpd": 1, "none": 0}
        for key, value in raw.items():
            try:
                ckey = canonical_device_serial(key)
            except Exception:
                ckey = key
            if ckey not in migrated or _rank.get(value, 0) > _rank.get(migrated[ckey], 0):
                migrated[ckey] = value
        return migrated
    return {}


def _save_device_tier_prefs(prefs: dict[str, str]) -> None:
    """Persist per-device tier preferences to disk."""
    _PREFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    _DEVICE_TIER_FILE.write_text(
        json.dumps(prefs, indent=2),
        encoding="utf-8",
    )


def _load_device_tier_user_prefs() -> dict[str, str]:
    """Load persistent per-device *user* tier overrides from disk.

    Keys are canonical device serials; values are tier names
    (``tier1`` / ``wpd`` / ``tier2``).  The ``auto`` sentinel is never
    persisted -- setting ``auto`` removes the key.
    """
    if _DEVICE_TIER_USER_FILE.exists():
        try:
            raw = json.loads(_DEVICE_TIER_USER_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
        cleaned: dict[str, str] = {}
        if isinstance(raw, dict):
            # Support both the flat {serial: tier} layout and a wrapped
            # {"user_overrides": {...}} layout for forward compat.
            payload = raw.get("user_overrides") if isinstance(raw.get("user_overrides"), dict) else raw
            for key, value in payload.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    continue
                if value not in ("tier1", "wpd", "tier2"):
                    continue
                try:
                    ckey = canonical_device_serial(key)
                except Exception:
                    ckey = key
                cleaned[ckey] = value
        return cleaned
    return {}


def _save_device_tier_user_prefs(prefs: dict[str, str]) -> None:
    """Persist per-device user tier overrides to disk."""
    _PREFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    _DEVICE_TIER_USER_FILE.write_text(
        json.dumps(prefs, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Structured error types for iOS device access failures
# ---------------------------------------------------------------------------
class DeviceLockedError(RuntimeError):
    """Raised when the iOS device is locked and cannot be accessed."""

    def __init__(self, serial: str, detail: str | None = None):
        self.serial = serial
        self.status = "locked"
        self.message = detail or "Please unlock your device and tap 'Trust This Computer' on your iPhone"
        super().__init__(self.message)


class DeviceNotTrustedError(RuntimeError):
    """Raised when the iOS device has not completed the trust handshake."""

    def __init__(self, serial: str, detail: str | None = None):
        self.serial = serial
        self.status = "not_trusted"
        self.message = detail or "Please tap 'Trust This Computer' on your iPhone"
        super().__init__(self.message)


class WpdDeviceAccessDenied(RuntimeError):
    """Raised when WPD reports access denied for the given device/path."""

    def __init__(self, serial: str, path: str, detail: str | None = None):
        self.serial = serial
        self.path = path
        self.detail = detail or "WPD returned access denied -- device may not support browsing this path"
        super().__init__(self.detail)


# ---------------------------------------------------------------------------
# DeviceBackendManager -- the single entry point (3-step waterfall)
# ---------------------------------------------------------------------------
@dataclass
class _TierHealth:
    """Per-(device, tier) circuit breaker and latency tracker."""

    failures: int = 0
    cooldown_until: float = 0.0
    ewma_latency_ms: float | None = None
    successes: int = 0


class DeviceBackendManager:
    """
    Unified entry point for all device operations.

    Waterfall order (default):  AFC -> WPD -> WSL2 bridge
    If prefer_tier2 is set:     WPD -> WSL2 bridge -> AFC
    (AFC is deprioritized, never removed -- it may still work.)

    iOS Isolation:
      When a serial is identified as an iOS device (iOS UDID format) AND
      prefer_tier2 is True, WPD is excluded from the waterfall entirely.
      This prevents WPD's MTP-only DCIM view from masking the full AFC
      filesystem that Tier 2 provides.  WPD remains available for non-iOS
      MTP devices (cameras, Android phones).

    Per-device optimization:
      The last-successful tier for a device is persisted by serial and
      tried first on next connection.  If it fails this time, the full
      waterfall runs.

    Error semantics:
      - "no device found" (backend returned empty list, no exception):
        Not an error.  Don't log as failure.  If no earlier backend found
        a device, silently continue to the next backend.
      - "device found but failed to use" (exception from a backend that
        has a device mapping):  A real failure.  Log it clearly, then
        fall through to the next backend.
      - DeviceLockedError / DeviceNotTrustedError:  Terminal failures that
        should NOT be swallowed or fallen-through.  These bubble up to the
        API layer so the frontend can display the correct prompt.
    """

    def __init__(self):
        self._tier1 = Tier1Backend()
        self._tier2 = Tier2Backend()
        self._wpd = None  # Lazy-initialized to avoid import at module load
        self._device_tier_map: dict[str, DeviceAccessTier] = {}
        self._prefer_tier2: bool = False
        self._wsl_orchestrator = None

        # Load persisted per-device preferences (serial -> tier value)
        self._device_tier_prefs = _load_device_tier_prefs()

        # Persistent per-device *user* overrides (canonical serial -> tier).
        # Never written by automatic success tracking -- only via
        # set_user_tier() / reset_user_tier_preferences().
        self._device_tier_user_prefs = _load_device_tier_user_prefs()

        # Tier 2 probe result (error details)
        self._tier2_error: str | None = None

        # Track which serials are iOS UDIDs vs WPD PnP paths so we can
        # apply iOS isolation rules without re-checking every call.
        self._ios_serials: set[str] = set()

        # Consecutive empty list_devices() polls (hysteresis counter for
        # the tier-map purge below).
        self._empty_list_polls: int = 0

        # Per-(canonical_serial, tier) health & EWMA latency for auto-switching.
        self._tier_health: dict[tuple[str, DeviceAccessTier], _TierHealth] = {}

        # Auto-activation state -- set after initialize() probes each tier
        self._apple_driver_installable: bool = False
        self._apple_driver_package_name: str | None = None
        self._apple_driver_package_version: str | None = None
        self._pymobiledevice3_installable: bool = False
        self._bridge_auto_started: bool = False
        self._wsl_setup_suggested: bool = False

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        """
        Check which tiers are available at startup.
        Sets up the WSL orchestrator and bridge URL if Tier 2 is reachable.
        Initializes WPD backend if wpd_helper.exe is present.
        """
        # Check Tier 1
        t1_probe = await self._tier1.is_available()
        if t1_probe.available:
            logger.info("DeviceBackend: Tier 1 (Apple driver) available")
        else:
            logger.info("DeviceBackend: Tier 1 (Apple driver) not available: %s", t1_probe.error)
            # Auto-activation: if the driver is missing and winget can install it,
            # set a flag so the frontend can offer a one-click install prompt.
            if t1_probe.error and "no_driver" in t1_probe.error:
                try:
                    from backend.ios_driver_installer import check_winget_available_async, verify_package_async

                    winget_ok, _ = await check_winget_available_async()
                    if winget_ok:
                        pkg = await verify_package_async()
                        if pkg.success:
                            self._apple_driver_installable = True
                            self._apple_driver_package_name = pkg.package_name
                            self._apple_driver_package_version = pkg.version
                            logger.info(
                                "DeviceBackend: Apple driver installable via winget (%s %s)",
                                pkg.package_name or "Apple.AppleMobileDeviceSupport",
                                pkg.version or "latest",
                            )
                except Exception as exc:
                    logger.debug("DeviceBackend: Apple driver install check failed: %s", exc)

            # pymobiledevice3 installability: if the Python package is missing,
            # check whether pip is available so the frontend can offer to
            # install it.
            if t1_probe.error and "import_error" in t1_probe.error:
                import shutil

                pip_path = shutil.which("pip") or shutil.which("pip3")
                if pip_path:
                    self._pymobiledevice3_installable = True
                    logger.info(
                        "DeviceBackend: pymobiledevice3 not installed but pip is available at %s",
                        pip_path,
                    )
                    # Self-healing: pip installs need no UAC, so attempt a
                    # silent background install. The tier is re-probed
                    # afterwards; failure just keeps the manual prompt.
                    import asyncio as _asyncio
                    import sys as _sys

                    async def _self_install_pm3() -> None:
                        try:
                            proc = await _asyncio.create_subprocess_exec(
                                _sys.executable,
                                "-m",
                                "pip",
                                "install",
                                "pymobiledevice3>=5.0,<6.0",
                                stdout=_asyncio.subprocess.DEVNULL,
                                stderr=_asyncio.subprocess.DEVNULL,
                                creationflags=0x08000000 if _sys.platform == "win32" else 0,
                            )
                            rc = await proc.wait()
                            if rc != 0:
                                logger.info(
                                    "DeviceBackend: background pymobiledevice3 install "
                                    "failed (rc=%d) -- manual install prompt remains",
                                    rc,
                                )
                                return
                            retry = await self._tier1.is_available()
                            if retry.available:
                                logger.info("DeviceBackend: Tier 1 available after background pymobiledevice3 install")
                            else:
                                logger.info(
                                    "DeviceBackend: pymobiledevice3 installed but Tier 1 still unavailable: %s",
                                    retry.error,
                                )
                        except Exception as exc:
                            logger.debug(
                                "DeviceBackend: background pymobiledevice3 install skipped: %s",
                                exc,
                            )

                    # Frozen builds skip the self-install: sys.executable is the
                    # engine exe (not Python), so spawning it with `-m pip`
                    # would boot a duplicate engine instead of installing
                    # anything. The manual prompt remains available.
                    if getattr(_sys, "frozen", False):
                        logger.info(
                            "DeviceBackend: skipping background pymobiledevice3 install (frozen build is immutable)"
                        )
                    else:
                        _asyncio.ensure_future(_self_install_pm3())

            # Self-healing: the Apple service may be installed but stopped.
            # Try to restart it before giving up on Tier 1 entirely.
            try:
                from backend.ios_driver_installer import ensure_apple_service_running

                service_result = await ensure_apple_service_running()
                if service_result.state == "running":
                    logger.info("DeviceBackend: Apple service revived -- re-probing Tier 1")
                    t1_retry = await self._tier1.is_available()
                    if t1_retry.available:
                        t1_probe = t1_retry
                        logger.info("DeviceBackend: Tier 1 now available after service restart")
                elif service_result.state == "elevation_required":
                    logger.info("DeviceBackend: Apple service needs elevation to start -- frontend will prompt user")
                elif service_result.state == "not_installed":
                    logger.debug("DeviceBackend: Apple service not installed -- will use Tier 2")
            except Exception as exc:
                logger.debug("DeviceBackend: Apple service recovery attempt failed: %s", exc)

        # Check Tier 2
        try:
            from backend.wsl_orchestrator import BRIDGE_PORT, WSLOrchestrator

            self._wsl_orchestrator = WSLOrchestrator()
            status = await self._wsl_orchestrator.get_bridge_status()
            if status.reachable:
                self._tier2.set_bridge_url(f"http://127.0.0.1:{BRIDGE_PORT}")
                self._tier2_error = None
                logger.info("DeviceBackend: Tier 2 (WSL bridge) available")
            else:
                self._tier2_error = status.error or status.last_error
                logger.info("DeviceBackend: Tier 2 bridge not reachable -- checking auto-start")
                # Cold-start gate: the feasibility probe + bridge auto-start
                # below can stall for ~60s (WSL cold boot, usbipd attach). A
                # cheap `usbipd list` runs first — with no Apple-USB device
                # present there is nothing Tier 2 could serve, so the slow
                # probing is skipped entirely. The Apple-driver (Tier 1) and
                # WPD probes always run regardless of this gate.
                try:
                    _usb_devices = await self._wsl_orchestrator.list_usb_devices()
                except Exception as _usb_exc:
                    logger.debug("DeviceBackend: usbipd list check failed: %s", _usb_exc)
                    _usb_devices = []
                if not any(getattr(_d, "is_apple", False) for _d in _usb_devices):
                    logger.info(
                        "DeviceBackend: no Apple USB device visible via usbipd — "
                        "skipping WSL feasibility/auto-start probing"
                    )
                    self._wsl_setup_suggested = True
                else:
                    # Auto-activation: if WSL distro is ready but bridge isn't running,
                    # try to auto-start the bridge.
                    try:
                        feasibility = await self._wsl_orchestrator.check_feasibility()
                        if feasibility.distro_ready:
                            logger.info("DeviceBackend: WSL distro ready -- auto-starting bridge")
                            await self._wsl_orchestrator.start_bridge()
                            retry_status = await self._wsl_orchestrator.get_bridge_status()
                            if retry_status.reachable:
                                self._tier2.set_bridge_url(f"http://127.0.0.1:{BRIDGE_PORT}")
                                self._bridge_auto_started = True
                                self._tier2_error = None
                                logger.info("DeviceBackend: Bridge auto-started successfully")
                            else:
                                self._tier2_error = retry_status.error or retry_status.last_error
                                # Bridge start failed -- try USB passthrough recovery
                                # before giving up.  The Apple device may exist in
                                # usbipd but not be attached to WSL.
                                try:
                                    recovery = await self._wsl_orchestrator.auto_recover_apple_device()
                                    if recovery.get("success"):
                                        logger.info(
                                            "DeviceBackend: Apple device auto-attached via usbipd -- retrying bridge probe"
                                        )
                                        retry2 = await self._wsl_orchestrator.get_bridge_status()
                                        if retry2.reachable:
                                            self._tier2.set_bridge_url(f"http://127.0.0.1:{BRIDGE_PORT}")
                                            self._bridge_auto_started = True
                                            self._tier2_error = None
                                            logger.info("DeviceBackend: Bridge reachable after USB attach")
                                    elif recovery.get("needs_bind"):
                                        logger.info(
                                            "DeviceBackend: Apple device needs bind before attach -- busids: %s",
                                            recovery["needs_bind"],
                                        )
                                    elif recovery.get("needs_elevation"):
                                        logger.info(
                                            "DeviceBackend: Apple device attach needs elevation -- frontend will prompt"
                                        )
                                except Exception as recovery_exc:
                                    logger.debug("DeviceBackend: USB passthrough recovery failed: %s", recovery_exc)
                        elif feasibility.wsl_installed or not feasibility.error:
                            self._wsl_setup_suggested = True
                            logger.info("DeviceBackend: WSL available but not ready -- surfacing setup card")
                        else:
                            self._wsl_setup_suggested = True
                            logger.info("DeviceBackend: WSL not installed -- surfacing setup card")
                    except Exception as exc:
                        logger.debug("DeviceBackend: WSL auto-activation check failed: %s", exc)
        except Exception as exc:
            logger.debug("DeviceBackend: Tier 2 initialization failed: %s", exc)

        # Check WPD
        try:
            from backend.wpd_backend import WpdBackend

            self._wpd = WpdBackend()
            if self._wpd.is_configured:
                wpd_probe = await self._wpd.is_available()
                if wpd_probe.available:
                    logger.info("DeviceBackend: WPD backend available")
                else:
                    logger.info("DeviceBackend: WPD backend not available: %s", wpd_probe.error)
            else:
                logger.debug("DeviceBackend: wpd_helper.exe not found")
        except Exception as exc:
            logger.debug("DeviceBackend: WPD backend initialization failed: %s", exc)

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    @property
    def prefer_tier2(self) -> bool:
        return self._prefer_tier2

    @prefer_tier2.setter
    def prefer_tier2(self, value: bool) -> None:
        self._prefer_tier2 = value
        logger.info("DeviceBackend: prefer_tier2 set to %s", value)

    def reset_device_tier_preferences(self) -> None:
        """Clear all per-device tier preference mappings (in-memory and on disk).

        Also clears persistent user overrides so a full reset returns
        every device to automatic waterfall selection.
        """
        self._device_tier_prefs = {}
        if _DEVICE_TIER_FILE.exists():
            try:
                _DEVICE_TIER_FILE.unlink()
            except OSError as exc:
                logger.warning("Could not delete device tier prefs file: %s", exc)
        self.reset_user_tier_preferences()

    # ------------------------------------------------------------------
    # Per-device user tier overrides (persistent, never auto-written)
    # ------------------------------------------------------------------
    def _canonical_key(self, serial: str) -> str:
        try:
            return canonical_device_serial(serial)
        except Exception:
            return serial

    def get_user_tier(self, serial: str) -> str | None:
        """Return the persistent user override tier for *serial*, if any.

        Returns the tier string (``tier1``/``wpd``/``tier2``) or None when
        the device is on automatic selection.
        """
        store = getattr(self, "_device_tier_user_prefs", None)
        if store is None:
            store = self._device_tier_user_prefs = {}
        ckey = self._canonical_key(serial)
        tier = self._device_tier_user_prefs.get(ckey)
        if tier is None and serial != ckey:
            tier = self._device_tier_user_prefs.get(serial)
        return tier

    def set_user_tier(self, serial: str, tier: str) -> str:
        """Persist a per-device user tier override.

        *tier* must be one of ``auto`` / ``tier1`` / ``wpd`` / ``tier2``.
        ``auto`` clears the override (automatic waterfall selection).
        Returns the canonical serial the override was stored under.
        """
        if tier not in _VALID_USER_TIERS:
            raise ValueError(f"Invalid tier {tier!r}: expected one of {sorted(_VALID_USER_TIERS)}")
        if getattr(self, "_device_tier_user_prefs", None) is None:
            self._device_tier_user_prefs = {}
        ckey = self._canonical_key(serial)
        if tier == "auto":
            self._device_tier_user_prefs.pop(ckey, None)
            if serial != ckey:
                self._device_tier_user_prefs.pop(serial, None)
        else:
            self._device_tier_user_prefs[ckey] = tier
            if serial != ckey:
                self._device_tier_user_prefs.pop(serial, None)
        _save_device_tier_user_prefs(self._device_tier_user_prefs)
        return ckey

    def reset_user_tier_preferences(self) -> None:
        """Clear all per-device user tier overrides (in-memory and on disk)."""
        self._device_tier_user_prefs = {}
        if _DEVICE_TIER_USER_FILE.exists():
            try:
                _DEVICE_TIER_USER_FILE.unlink()
            except OSError as exc:
                logger.warning("Could not delete device tier user prefs file: %s", exc)

    async def get_active_tier(self) -> DeviceAccessTier:
        """Return the overall active tier (first *available* backend in waterfall order)."""
        for backend in self._waterfall_order(is_ios_query=False):
            if not backend.is_configured:
                continue
            try:
                probe = await backend.is_available()
                if probe.available:
                    return backend.tier
            except Exception:
                continue
        return DeviceAccessTier.NONE

    def get_device_tier(self, serial: str) -> DeviceAccessTier | None:
        """Return which tier is currently serving a specific device."""
        try:
            ckey = canonical_device_serial(serial)
        except Exception:
            ckey = serial
        tier = self._device_tier_map.get(ckey)
        if tier is None and serial != ckey:
            tier = self._device_tier_map.get(serial)
        return tier

    def get_orchestrator(self):
        """Return the WSL orchestrator (for Tier 2 setup routes)."""
        return self._wsl_orchestrator

    # ------------------------------------------------------------------
    # Auto-activation status (probed during initialize)
    # ------------------------------------------------------------------
    @property
    def apple_driver_installable(self) -> bool:
        """True when the Apple driver is missing but winget can install it."""
        return self._apple_driver_installable

    async def recheck_driver_installable(self) -> bool:
        """Re-probe whether the Apple driver is missing and installable via winget.
        Called after a driver install attempt so the frontend can update the banner."""
        self._apple_driver_installable = False
        t1_probe = await self._tier1.is_available()
        if t1_probe.available:
            return False
        if t1_probe.error and "no_driver" in t1_probe.error:
            try:
                from backend.ios_driver_installer import check_winget_available_async, verify_package_async

                winget_ok, _ = await check_winget_available_async()
                if winget_ok:
                    pkg = await verify_package_async()
                    if pkg.success:
                        self._apple_driver_installable = True
                        self._apple_driver_package_name = pkg.package_name
                        self._apple_driver_package_version = pkg.version
                        return True
            except Exception as exc:
                logger.debug("DeviceBackend: recheck_driver_installable failed: %s", exc)
        return False

    @property
    def apple_driver_package_name(self) -> str | None:
        return self._apple_driver_package_name

    @property
    def apple_driver_package_version(self) -> str | None:
        return self._apple_driver_package_version

    @property
    def pymobiledevice3_installable(self) -> bool:
        """True when pymobiledevice3 is missing but pip can install it."""
        return self._pymobiledevice3_installable

    @property
    def bridge_auto_started(self) -> bool:
        """True when the WSL bridge was auto-started during initialize()."""
        return self._bridge_auto_started

    @property
    def wsl_setup_suggested(self) -> bool:
        """True when WSL is not available and the setup wizard should be shown."""
        return self._wsl_setup_suggested

    @property
    def tier2_error(self) -> str | None:
        """Error from the last Tier 2 bridge probe."""
        return self._tier2_error

    @property
    def tier2_available(self) -> bool:
        """Whether the Tier 2 bridge is configured (reachable)."""
        return self._tier2.is_configured

    @property
    def ios_available(self) -> bool:
        """True if any tier has found at least one iOS device."""
        return len(self._device_tier_map) > 0

    # ------------------------------------------------------------------
    # iOS detection helpers
    # ------------------------------------------------------------------
    def _classify_serials(self, devices: list[IOSDevice]) -> None:
        """Update the internal set of known iOS serials from a device list.

        WPD PnP paths (e.g. ``\\\\?\\usb#vid_05ac...``) are excluded;
        only real iOS UDIDs are tracked.  This lets the waterfall skip
        WPD for iOS devices when prefer_tier2 is active.

        Keys are canonical serials so Tier-1 recovery under a UDID row
        matches later lookups for the same phone.
        """
        ios_now: set[str] = set()
        for d in devices:
            if is_ios_serial(d.serial):
                try:
                    ios_now.add(canonical_device_serial(d.serial))
                except Exception:
                    ios_now.add(d.serial)
        self._ios_serials |= ios_now
        for d in devices:
            if not is_ios_serial(d.serial):
                try:
                    ckey = canonical_device_serial(d.serial)
                except Exception:
                    ckey = d.serial
                # A WPD PnP id embedding a Tier-1 UDID canonicalizes to
                # that UDID -- never discard a live Tier-1 identity.
                if ckey not in ios_now:
                    self._ios_serials.discard(ckey)

    def _is_ios_device(self, serial: str) -> bool:
        """Return True if *serial* is known to be an iOS UDID.

        Checks both the runtime set (populated by device listings) and
        the static regex, so a serial is identified as iOS even before
        the first successful listing if it matches the UDID pattern.
        WPD PnP paths are never iOS, even when they embed a UDID --
        routing a WPD-keyed row through Tier 1 would break the WPD
        fallback path.
        """
        if serial.startswith(_WPD_PATH_PREFIX) or "vid_" in serial.lower():
            return False
        try:
            ckey = canonical_device_serial(serial)
        except Exception:
            ckey = serial
        return ckey in self._ios_serials or is_ios_serial(serial)

    # ------------------------------------------------------------------
    # Waterfall ordering
    # ------------------------------------------------------------------
    def _waterfall_order(
        self,
        is_ios_query: bool = False,
        serial: str | None = None,
        override_tier: str | None = None,
    ) -> list[DeviceBackend]:
        """
        Return all backends in the order they should be tried.

        Default:  AFC -> WPD -> WSL2 bridge
        prefer_tier2:  WPD -> WSL2 bridge -> AFC
        (AFC is never removed, just deprioritized when the user opts out.)

        iOS Isolation (is_ios_query=True):
          WPD is EXCLUDED from the chain unconditionally.  WPD can only
          see the DCIM/Photos namespace via MTP and would mask the full
          AFC filesystem that the user actually needs.  Only AFC (Tier 1)
          and the WSL bridge (Tier 2) support complete iOS filesystem
          access.

        Per-device user override (serial set):
          When a persistent user override exists for *serial* and the
          corresponding backend is configured, it is moved to the front;
          the remaining backends keep default waterfall order so the
          full fallback chain is always tried.

        One-shot override (*override_tier* set):
          An explicit, non-persisted tier for a single operation (e.g. a
          retry probe).  Takes precedence over the stored user override
          and never touches ``_device_tier_user_prefs``.
        """
        all_backends: list[DeviceBackend] = [self._tier1, self._tier2]
        if self._wpd and self._wpd.is_configured:
            all_backends.append(self._wpd)

        if self._prefer_tier2:
            order = [b for b in all_backends if b is not self._tier1] + [self._tier1]
        else:
            result: list[DeviceBackend] = [self._tier1]
            if self._wpd and self._wpd.is_configured:
                result.append(self._wpd)
            result.append(self._tier2)
            order = result

        # iOS isolation: WPD is MTP-only and incapable of full iOS
        # filesystem access.  Strip it unconditionally when the target
        # is an iOS device, regardless of prefer_tier2.
        if is_ios_query:
            order = [b for b in order if b.tier != DeviceAccessTier.WPD]

        # Per-device user override first (when configured).  The rest
        # keep default waterfall order so fallback always tries them.
        # An explicit one-shot *override_tier* wins over the stored
        # override and never touches _device_tier_user_prefs.
        effective_tier: str | None = None
        if override_tier in ("tier1", "wpd", "tier2"):
            effective_tier = override_tier
        elif serial is not None:
            try:
                effective_tier = self.get_user_tier(serial)
            except Exception:
                effective_tier = None
        if effective_tier in ("tier1", "wpd", "tier2"):
            try:
                wanted = DeviceAccessTier(effective_tier)
            except ValueError:
                wanted = None
            if wanted is not None:
                # iOS isolation wins over a stale WPD override.
                if not (is_ios_query and wanted == DeviceAccessTier.WPD):
                    match = next((b for b in order if b.tier == wanted), None)
                    if match is not None and match.is_configured:
                        order = [match] + [b for b in order if b is not match]

        return order

    def _resolve_backend(self, serial: str, override_tier: str | None = None) -> DeviceBackend:
        """
        Resolve which backend to try first for a given device.

        Priority: one-shot *override_tier* (when given) > persistent user
        override (when configured) > per-device automatic preference hint
        > first configured backend in waterfall order.  If the preferred
        backend isn't available, the caller falls through to the normal
        waterfall order -- this method never blocks the chain.

        Strict type filtering:
          If the serial matches an iOS UDID pattern, WPD is NEVER
          returned, regardless of per-device preference or waterfall
          ordering.  WPD is an MTP-only transport that cannot provide
          full iOS filesystem access; routing iOS through it would
          always return truncated results.
        """
        is_ios = self._is_ios_device(serial)
        try:
            ckey = canonical_device_serial(serial)
        except Exception:
            ckey = serial
        # 1. One-shot override, then persistent user override (when that
        # backend is configured).  Neither path writes user prefs here.
        user_tier_str: str | None = None
        if override_tier in ("tier1", "wpd", "tier2"):
            user_tier_str = override_tier
        else:
            try:
                user_tier_str = self.get_user_tier(serial)
            except Exception:
                user_tier_str = None
        if user_tier_str in ("tier1", "wpd", "tier2"):
            try:
                user_tier = DeviceAccessTier(user_tier_str)
            except ValueError:
                user_tier = None
            if user_tier is not None and not (is_ios and user_tier == DeviceAccessTier.WPD):
                for backend in self._waterfall_order(is_ios_query=is_ios, serial=serial, override_tier=override_tier):
                    if backend.tier == user_tier and backend.is_configured:
                        return backend
        # 2. Automatic last-successful-tier hint (never a user override).
        preferred_tier_str = self._device_tier_prefs.get(ckey)
        if preferred_tier_str is None and serial != ckey:
            preferred_tier_str = self._device_tier_prefs.get(serial)
        if preferred_tier_str:
            try:
                preferred_tier = DeviceAccessTier(preferred_tier_str)
            except ValueError:
                preferred_tier = None

            if preferred_tier is not None:
                for backend in self._waterfall_order(is_ios_query=is_ios):
                    if backend.tier == preferred_tier and backend.is_configured:
                        if is_ios and backend.tier == DeviceAccessTier.WPD:
                            break
                        return backend

        order = self._waterfall_order(is_ios_query=is_ios)
        for backend in order:
            if is_ios and backend.tier == DeviceAccessTier.WPD:
                continue
            if backend.is_configured:
                return backend

        return order[0] if order else self._tier1

    def _fallback_chain(
        self,
        preferred: DeviceBackend,
        is_ios: bool,
        serial: str | None = None,
        override_tier: str | None = None,
    ) -> list[DeviceBackend]:
        """Return the ordered fallback backends after *preferred*.

        When *serial* is given the user-override-aware waterfall order is
        used so the chain is [user_tier] + rest in default order.  An
        explicit *override_tier* takes precedence over the stored override
        for this chain only and never touches user prefs.
        """
        order = self._waterfall_order(is_ios_query=is_ios, serial=serial, override_tier=override_tier)
        try:
            idx = order.index(preferred)
            return order[idx + 1 :]
        except ValueError:
            return [b for b in order if b is not preferred]

    # ------------------------------------------------------------------
    # Core operations -- 3-step waterfall with failure semantics
    # ------------------------------------------------------------------
    async def list_devices(
        self,
    ) -> tuple[list[IOSDevice], DeviceAccessTier]:
        """
        Enumerate devices via the 3-step waterfall.

        For each backend in order:
          1. If the backend isn't available, skip it silently.
          2. If it returns devices -> return them immediately.
          3. If it returns an empty list (no device found):
             - Don't log as an error.
             - Continue to next backend.
          4. If it raises an exception (device found but failed to use):
             - Log clearly as a real failure (may indicate missing driver,
               WPD client-info mismatch, etc.).
             - Continue to next backend.
        """
        # This call is NOT ios-specific (it's enumerating ALL devices),
        # so we use the non-iOS-isolated waterfall to let WPD show
        # non-iOS MTP devices too.
        all_found_devices: list[IOSDevice] = []
        primary_tier = DeviceAccessTier.NONE
        known_apple_serials: set[str] = set()
        row_tiers: dict[str, DeviceAccessTier] = {}

        for backend in self._waterfall_order(is_ios_query=False):
            if not backend.is_configured:
                continue

            probe = await backend.is_available()
            if not probe.available:
                logger.debug(
                    "DeviceBackend: skipping %s -- not available: %s",
                    backend.tier.value,
                    probe.error,
                )
                continue

            try:
                devices = await backend.list_devices()
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "DeviceBackend: %s listed devices but failed to use them: %s",
                    backend.tier.value,
                    error_msg,
                )
                continue

            if devices:
                # If a backend found devices, but all of them are in non-ready states
                # (locked, not trusted, or error), still keep those rows while
                # probing fallbacks for a usable connection (e.g. WPD backend).
                # Dropping them hid a transient Tier 1 LOCKED (trust-probe
                # timeout under load) and left only the WPD row + blind-spot
                # banner, even though the phone was unlocked.
                all_non_ready = all(
                    d.status in (DeviceStatus.NOT_TRUSTED, DeviceStatus.LOCKED, DeviceStatus.ERROR) for d in devices
                )
                if all_non_ready and not all_found_devices:
                    # Check if there are other configured/available backends in the waterfall order
                    has_alternatives = False
                    waterfall = self._waterfall_order(is_ios_query=False)
                    try:
                        current_idx = waterfall.index(backend)
                        for alt_backend in waterfall[current_idx + 1 :]:
                            if alt_backend.is_configured:
                                alt_probe = await alt_backend.is_available()
                                if alt_probe.available:
                                    has_alternatives = True
                                    break
                    except ValueError:
                        pass

                    if has_alternatives:
                        logger.info(
                            "DeviceBackend: %s found devices but all are in non-ready states %s. "
                            "Keeping those rows and checking fallback backends for a usable connection.",
                            backend.tier.value,
                            [d.status.value for d in devices],
                        )

                for d in devices:
                    is_dup = False
                    d_serial_clean = (d.serial or "").replace("-", "").lower()
                    try:
                        d_canonical = canonical_device_serial(d.serial)
                    except Exception:
                        d_canonical = d.serial
                    if backend.tier == DeviceAccessTier.WPD:
                        for apple_serial in known_apple_serials:
                            if apple_serial and apple_serial in d_serial_clean:
                                is_dup = True
                                break
                        if not is_dup:
                            # Canonical identity: a WPD PnP id embedding a
                            # known Tier-1 UDID is the same phone.
                            for existing in all_found_devices:
                                try:
                                    if canonical_device_serial(existing.serial) == d_canonical:
                                        is_dup = True
                                        break
                                except Exception:
                                    continue
                    else:
                        # Canonical identity: Tier-1 UDID vs WPD PnP id
                        # embedding that UDID (any letter case) is one phone.
                        # Raw lower-compare would flap when the serving tier
                        # changes the serial format between polls.
                        for existing in all_found_devices:
                            try:
                                if canonical_device_serial(existing.serial) == d_canonical:
                                    is_dup = True
                                    break
                            except Exception:
                                if (d.serial or "").lower() == (existing.serial or "").lower():
                                    is_dup = True
                                    break

                    if not is_dup:
                        all_found_devices.append(d)
                        row_tiers[d.serial] = backend.tier
                        self._device_tier_map[d_canonical] = backend.tier
                        self._device_tier_prefs[d_canonical] = backend.tier.value
                        if backend.tier != DeviceAccessTier.WPD:
                            known_apple_serials.add(d_serial_clean)
                        if primary_tier == DeviceAccessTier.NONE:
                            primary_tier = backend.tier

            else:
                logger.debug(
                    "DeviceBackend: %s found no devices -- checking next backend",
                    backend.tier.value,
                )

        # One physical iPhone can surface with two rows when its WPD PnP id
        # does not embed the UDID (SWD#WPDBUSENUM form). Drop WPD rows that a
        # READY Tier 1/2 row shadows; the tier map stays consistent because
        # the purge below rebuilds from the kept rows.
        all_found_devices = _drop_shadowed_wpd_rows(all_found_devices, row_tiers)

        if all_found_devices:
            self._classify_serials(all_found_devices)
            # Demote sticky WPD: a Tier-1 READY row for canonical X proves
            # the Apple driver recovered. A persisted WPD preference for X
            # (kept under the raw PnP key before canonicalization) must
            # not keep routing X at WPD.
            ready_tier1_canonicals: set[str] = set()
            for d in all_found_devices:
                if row_tiers.get(d.serial) == DeviceAccessTier.TIER_1 and d.status == DeviceStatus.READY:
                    try:
                        ready_tier1_canonicals.add(canonical_device_serial(d.serial))
                    except Exception:
                        continue
            demoted = False
            for ckey in ready_tier1_canonicals:
                if self._device_tier_map.get(ckey) == DeviceAccessTier.WPD:
                    self._device_tier_map[ckey] = DeviceAccessTier.TIER_1
                    demoted = True
                if self._device_tier_prefs.get(ckey) == DeviceAccessTier.WPD.value:
                    self._device_tier_prefs[ckey] = DeviceAccessTier.TIER_1.value
                    demoted = True
            # Drop shadowed WPD rows' canonical keys from the tier map so
            # the PnP-keyed WPD entry cannot linger next to the UDID row.
            kept_canonicals: set[str] = set()
            for d in all_found_devices:
                try:
                    kept_canonicals.add(canonical_device_serial(d.serial))
                except Exception:
                    kept_canonicals.add(d.serial)
            # Re-key any legacy raw entries that canonicalize into a kept
            # row (e.g. PnP path embedding the recovered UDID).
            for raw_key in list(self._device_tier_map):
                try:
                    ckey = canonical_device_serial(raw_key)
                except Exception:
                    continue
                if ckey != raw_key and ckey in kept_canonicals and raw_key in self._device_tier_map:
                    del self._device_tier_map[raw_key]
                    self._device_tier_prefs.pop(raw_key, None)
                    demoted = True
            found_serials = {d.serial for d in all_found_devices} | kept_canonicals
            stale = [s for s in self._device_tier_map if s not in found_serials]
            for s in stale:
                del self._device_tier_map[s]
                self._device_tier_prefs.pop(s, None)
            _save_device_tier_prefs(self._device_tier_prefs)
            if stale:
                logger.debug(
                    "DeviceBackend: purged %d stale device(s) from tier map",
                    len(stale),
                )
            self._empty_list_polls = 0
            return all_found_devices, primary_tier

        # Empty-poll hysteresis: one empty poll is usually a transient
        # usbmux miss, not an unplug. Keep the last-known tier map, prefs,
        # and iOS set until _EMPTY_LIST_PURGE_THRESHOLD consecutive empty
        # polls; only then purge. (Managers built via __new__ in tests may
        # lack the counter — getattr keeps those working.)
        empty_polls = getattr(self, "_empty_list_polls", 0) + 1
        self._empty_list_polls = empty_polls
        if empty_polls < _EMPTY_LIST_PURGE_THRESHOLD:
            logger.debug(
                "DeviceBackend: empty poll %d/%d — keeping last-known tier map (%d entries)",
                empty_polls,
                _EMPTY_LIST_PURGE_THRESHOLD,
                len(self._device_tier_map),
            )
            return [], DeviceAccessTier.NONE
        self._empty_list_polls = 0

        if self._device_tier_map:
            logger.debug(
                "DeviceBackend: clearing %d stale device(s) from tier map (no devices found)",
                len(self._device_tier_map),
            )
            self._device_tier_map.clear()
            self._device_tier_prefs.clear()
            _save_device_tier_prefs(self._device_tier_prefs)

        self._ios_serials.clear()
        return [], DeviceAccessTier.NONE

    # ------------------------------------------------------------------
    # Operation waterfall (browse / file_info / read)
    # ------------------------------------------------------------------
    def _get_tier_health(self) -> dict[tuple[str, DeviceAccessTier], _TierHealth]:
        health = getattr(self, "_tier_health", None)
        if health is None:
            health = {}
            self._tier_health = health
        return health

    def _health_key(self, serial: str, tier: DeviceAccessTier) -> tuple[str, DeviceAccessTier]:
        try:
            ckey = canonical_device_serial(serial)
        except Exception:
            ckey = serial
        return (ckey, tier)

    def _record_tier_success(self, serial: str, tier: DeviceAccessTier, elapsed_ms: float) -> None:
        key = self._health_key(serial, tier)
        h = self._get_tier_health().setdefault(key, _TierHealth())
        h.failures = 0
        h.cooldown_until = 0.0
        h.successes += 1
        h.ewma_latency_ms = elapsed_ms if h.ewma_latency_ms is None else (0.3 * elapsed_ms + 0.7 * h.ewma_latency_ms)

    def _record_tier_failure(self, serial: str, tier: DeviceAccessTier, reason: str = "") -> None:
        key = self._health_key(serial, tier)
        h = self._get_tier_health().setdefault(key, _TierHealth())
        h.failures += 1
        backoff_s = min(300.0, 30.0 * (2 ** min(h.failures - 1, 3)))
        h.cooldown_until = time.monotonic() + backoff_s
        if tier == DeviceAccessTier.WPD:
            wpd = getattr(self, "_wpd", None)
            if wpd is not None:
                try:
                    wpd.invalidate_probe_cache()
                except Exception:
                    pass
        logger.debug(
            "DeviceBackend: %s for %s entering %.0fs cooldown (failures=%d): %s",
            tier.value,
            serial,
            backoff_s,
            h.failures,
            reason,
        )

    def _prioritize_by_health(
        self,
        serial: str,
        chain: list[DeviceBackend],
        *,
        override_tier: str | None = None,
    ) -> list[DeviceBackend]:
        """Put healthy, fastest backends before in-cooldown backends."""
        if override_tier in ("tier1", "wpd", "tier2"):
            return chain

        now = time.monotonic()
        user_tier_str: str | None = None
        try:
            user_tier_str = self.get_user_tier(serial)
        except Exception:
            user_tier_str = None

        health_map = self._get_tier_health()
        healthy: list[DeviceBackend] = []
        cooling: list[tuple[float, DeviceBackend]] = []
        for b in chain:
            h = health_map.get(self._health_key(serial, b.tier))
            if h is not None and h.cooldown_until > now:
                cooling.append((h.cooldown_until, b))
            else:
                healthy.append(b)

        default_bias = {
            DeviceAccessTier.TIER_1: 0.0,
            DeviceAccessTier.WPD: 10.0,
            DeviceAccessTier.TIER_2: 20.0,
        }

        def _score(b: DeviceBackend) -> tuple[int, float]:
            if user_tier_str and b.tier.value == user_tier_str:
                return (0, 0.0)
            h = health_map.get(self._health_key(serial, b.tier))
            lat = h.ewma_latency_ms if (h is not None and h.ewma_latency_ms is not None) else default_bias.get(b.tier, 50.0)
            return (1, lat)

        healthy.sort(key=_score)
        cooling.sort(key=lambda pair: pair[0])
        return healthy + [b for _, b in cooling]

    async def _run_operation(
        self,
        serial: str,
        operation: str,
        fn,
        *args,
        override_tier: str | None = None,
    ):
        """
        Run an operation with the 3-step waterfall.

        1. Try the resolved backend (per-device pref or first in chain).
        2. If it fails:
           - DeviceLockedError / DeviceNotTrustedError:  Terminal.
             Do NOT fall through.  Re-raise immediately so the caller
             sees the actual user-facing error, not a generic "all
             backends failed" summary.
           - Other errors:  If the backend has a device mapping (device
             was found but operation failed), log as a real failure.
           - Fall through to the next backend in the chain.
        3. If all fail, raise a single error with per-step details.
        """
        is_ios = self._is_ios_device(serial)
        preferred = self._resolve_backend(serial, override_tier=override_tier)
        raw_chain = [preferred] + self._fallback_chain(preferred, is_ios, serial=serial, override_tier=override_tier)
        chain = self._prioritize_by_health(serial, raw_chain, override_tier=override_tier)
        attempted: list[tuple[DeviceAccessTier, str]] = []
        last_exc: Exception | None = None
        seen: set[DeviceAccessTier] = set()

        for backend in chain:
            if backend.tier in seen:
                continue
            seen.add(backend.tier)
            if not backend.is_configured:
                continue

            # Live re-probe per attempt: never skip a fallback backend due
            # to a stale configured/available snapshot.  Unavailable tiers
            # are recorded in attempted[] for diagnostics.
            try:
                probe = await backend.is_available()
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                self._record_tier_failure(serial, backend.tier, msg)
                attempted.append((backend.tier, msg))
                last_exc = exc
                continue
            if not probe.available:
                msg = probe.error or "not available"
                self._record_tier_failure(serial, backend.tier, msg)
                attempted.append((backend.tier, msg))
                continue

            t0 = time.perf_counter()
            try:
                result = await fn(backend, *args)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self._record_tier_success(serial, backend.tier, elapsed_ms)
                try:
                    ckey = canonical_device_serial(serial)
                except Exception:
                    ckey = serial
                # Serving-tier bookkeeping only: the automatic map/prefs may
                # be updated, but a persistent user override is NEVER
                # overwritten here.
                self._device_tier_map[ckey] = backend.tier
                if backend.tier != preferred.tier:
                    self._device_tier_prefs[ckey] = backend.tier.value
                    _save_device_tier_prefs(self._device_tier_prefs)
                return result
            except (DeviceLockedError, DeviceNotTrustedError) as exc:
                # Terminal failure -- do NOT fall through to other backends.
                # The device is either locked or untrusted, and no other tier
                # can bypass that.  Re-raise immediately so the API layer
                # returns the correct status to the frontend.
                # Lock is transient: drop pooled AFC slots so a stale
                # session can never report Ready on the next poll — the
                # next caller reconnects and re-probes trust fresh.
                # The cached trust verdict is dropped too so the next
                # enumeration runs a full probe instead of reusing READY.
                try:
                    drop_afc_slots(serial)
                except Exception:
                    pass
                try:
                    invalidate_trust_cache(serial)
                except Exception:
                    pass
                logger.warning(
                    "DeviceBackend: %s %s terminal for device %s: %s",
                    backend.tier.value,
                    operation,
                    serial,
                    exc,
                )
                raise
            # -- pymobiledevice3 exception mapping (only when lib is loaded) --
            except Exception as exc:
                if _HAS_PYMOBILE_EXC:
                    if isinstance(exc, (PasscodeRequiredError, DeviceHasPasscodeSetError)):
                        logger.warning(
                            "DeviceBackend: %s %s device %s locked (passcode required): %s",
                            backend.tier.value,
                            operation,
                            serial,
                            exc,
                        )
                        try:
                            drop_afc_slots(serial)
                        except Exception:
                            pass
                        try:
                            invalidate_trust_cache(serial)
                        except Exception:
                            pass
                        raise DeviceLockedError(
                            serial,
                            detail="Your iPhone is locked. Please unlock it and tap "
                            "'Trust This Computer' when prompted.",
                        ) from exc
                    if isinstance(
                        exc,
                        (NotPairedError, PairingDialogResponsePendingError, UserDeniedPairingError, FatalPairingError),
                    ):
                        logger.warning(
                            "DeviceBackend: %s %s device %s not trusted: %s",
                            backend.tier.value,
                            operation,
                            serial,
                            exc,
                        )
                        try:
                            drop_afc_slots(serial)
                        except Exception:
                            pass
                        try:
                            invalidate_trust_cache(serial)
                        except Exception:
                            pass
                        raise DeviceNotTrustedError(
                            serial,
                            detail="Please tap 'Trust This Computer' on your iPhone "
                            "and enter your passcode, then try again.",
                        ) from exc
                    if isinstance(exc, (MuxException, ConnectionFailedToUsbmuxdError)):
                        error_msg = f"{type(exc).__name__}: {exc}"
                        self._record_tier_failure(serial, backend.tier, error_msg)
                        logger.warning(
                            "DeviceBackend: %s %s usbmux connection failed for %s: %s",
                            backend.tier.value,
                            operation,
                            serial,
                            error_msg,
                        )
                        attempted.append((backend.tier, error_msg))
                        last_exc = exc
                        continue
                # -- end pymobiledevice3 mapping --
                error_msg = f"{type(exc).__name__}: {exc}"
                self._record_tier_failure(serial, backend.tier, error_msg)
                try:
                    ckey = canonical_device_serial(serial)
                except Exception:
                    ckey = serial
                is_known_device = ckey in self._device_tier_map or serial in self._device_tier_map

                if is_known_device:
                    logger.warning(
                        "DeviceBackend: %s %s failed for device %s (was previously connected): %s",
                        backend.tier.value,
                        operation,
                        serial,
                        error_msg,
                    )
                else:
                    logger.debug(
                        "DeviceBackend: %s %s failed for %s: %s",
                        backend.tier.value,
                        operation,
                        serial,
                        error_msg,
                    )

                attempted.append((backend.tier, error_msg))
                last_exc = exc

        lines = [f"All backends failed for {operation}({serial}):"]
        for tier, err in attempted:
            lines.append(f"  {tier.value}: {err}")

        if not attempted:
            lines.append("  (no backends were available to attempt)")

        raise RuntimeError("\n".join(lines)) from last_exc

    async def browse_device(
        self,
        serial: str,
        path: str,
        override_tier: str | None = None,
    ) -> list[DeviceFileInfo]:
        """Browse a directory on a device with automatic 3-step fallback."""

        # Normalise path separators: iOS and the WSL bridge use forward
        # slashes exclusively.  WPD internally converts, but we normalise
        # at the entry point to prevent backslash contamination.
        normalised_path = path.replace("\\", "/")
        if not normalised_path.startswith("/"):
            normalised_path = f"/{normalised_path}"

        async def _browse(backend: DeviceBackend, p: str):
            return await backend.browse(serial, p)

        return await self._run_operation(serial, "browse", _browse, normalised_path, override_tier=override_tier)

    async def browse_device_with_override(
        self,
        serial: str,
        path: str,
        override_tier: str | None = None,
    ) -> list[DeviceFileInfo]:
        """Browse with an explicit one-shot tier override (never persisted).

        Convenience wrapper around :meth:`browse_device`; the override only
        reorders the waterfall for this call and never touches
        ``_device_tier_user_prefs``.
        """
        return await self.browse_device(serial, path, override_tier=override_tier)

    async def get_device_file_info(
        self,
        serial: str,
        path: str,
        override_tier: str | None = None,
    ) -> DeviceFileInfo:
        """Get file info with automatic 3-step fallback."""

        normalised_path = path.replace("\\", "/")

        async def _file_info(backend: DeviceBackend, p: str):
            return await backend.file_info(serial, p)

        return await self._run_operation(serial, "file_info", _file_info, normalised_path, override_tier=override_tier)

    async def read_device_file(
        self,
        serial: str,
        path: str,
        override_tier: str | None = None,
    ) -> bytes:
        """Read a file from the device with automatic 3-step fallback."""

        normalised_path = path.replace("\\", "/")

        async def _read(backend: DeviceBackend, p: str):
            return await backend.read_file(serial, p)

        return await self._run_operation(serial, "read", _read, normalised_path, override_tier=override_tier)

    async def read_device_file_partial(
        self,
        serial: str,
        path: str,
        max_bytes: int,
        override_tier: str | None = None,
    ) -> bytes | None:
        """Read a file prefix with automatic 3-step fallback (thumbnail fast path)."""

        normalised_path = path.replace("\\", "/")

        async def _read_partial(backend: DeviceBackend, p: str):
            return await backend.read_partial(serial, p, max_bytes)

        return await self._run_operation(
            serial, "read_partial", _read_partial, normalised_path, override_tier=override_tier
        )

    def create_file_reader(self, serial: str, path: str) -> Any:
        """
        Create an async file-like reader for a device file, dispatching to
        the correct tier based on the per-device tier map.

        The returned object supports the async context manager protocol with
        ``async read(n)`` and a ``size`` property.  Both ``AFCFileReader``
        and ``_BridgeFileReader`` implement this interface.

        Falls back to Tier 1 (AFC) if the device has no tier mapping yet.
        """
        try:
            ckey = canonical_device_serial(serial)
        except Exception:
            ckey = serial
        tier = self._device_tier_map.get(ckey)
        if tier is None and serial != ckey:
            tier = self._device_tier_map.get(serial)

        normalised_path = path.replace("\\", "/")

        if tier == DeviceAccessTier.WPD and self._wpd and self._wpd.is_configured:
            return self._wpd.create_file_reader(serial, normalised_path)

        if tier == DeviceAccessTier.TIER_2 and self._tier2.is_configured:
            return self._tier2.create_file_reader(serial, normalised_path)

        return self._tier1.create_file_reader(serial, normalised_path)

    def create_tier2_afc_reader(self, serial: str, path: str):
        """Create a file reader that goes through the Tier 2 bridge."""
        normalised_path = path.replace("\\", "/")
        if self._tier2._bridge_url:
            return _BridgeFileReader(serial, normalised_path, self._tier2._bridge_url)
        from backend.ios_device import AFCFileReader

        return AFCFileReader(serial, normalised_path)

    # ------------------------------------------------------------------
    # Probe all tiers (for error reporting / diagnostic UI)
    # ------------------------------------------------------------------
    async def probe_all_tiers(self) -> list[TierProbeResult]:
        """Probe all three tiers and return their results."""
        results = []
        for backend in self._waterfall_order(is_ios_query=False):
            results.append(await backend.is_available())
        return results

    async def get_available_tiers(self) -> dict[str, dict[str, Any]]:
        """Return per-tier availability for UI consumption.

        Shape: ``{tier_value: {"available": bool, "error": str | None}}``.
        Covers tier1/wpd/tier2; unconfigured backends report
        available=False with an explanatory error.
        """
        out: dict[str, dict[str, Any]] = {}
        for backend in self._waterfall_order(is_ios_query=False):
            try:
                probe = await backend.is_available()
                out[backend.tier.value] = {
                    "available": probe.available,
                    "error": probe.error,
                }
            except Exception as exc:
                out[backend.tier.value] = {
                    "available": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        for tier_value in ("tier1", "wpd", "tier2"):
            out.setdefault(tier_value, {"available": False, "error": "not configured"})
        return out

    # Legacy compatibility -- callers that expect a 2-tuple
    async def probe_both_tiers(self) -> tuple[TierProbeResult, TierProbeResult]:
        """Probe Tier 1 and Tier 2 (for backward-compatible error UI)."""
        t1 = await self._tier1.is_available()
        t2 = await self._tier2.is_available()
        return t1, t2


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------
_instance: DeviceBackendManager | None = None


def get_device_backend_manager() -> DeviceBackendManager:
    global _instance
    if _instance is None:
        _instance = DeviceBackendManager()
    return _instance
