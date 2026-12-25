"""Runs the system install (see adb/system.py) over ADB, with progress steps.

gen1 needs only 'adb root'. gen2 races the stock firmware update script, which can only be done
safely in this order: everything is pushed, the watcher is armed and proven, then the update check is
triggered. Until the swap the run can always be undone (both zips removed, trigger cleared); after
it the payload runs as root on its own and the display must not be rebooted until it is done.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import hashlib
import io
import logging
import os
import secrets
import tempfile
import time
from typing import IO, Any, Literal
from urllib.parse import urlparse

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import APP_REPO, DOMAIN
from . import steps, system
from .manager import AdbError, AdbManager, ProgressCallback
from .transport import AdbDevice

_LOGGER = logging.getLogger(__name__)

FIRMWARE_MANIFEST_URL = f"https://updates.shelly.cloud/update/{system.FW_NAME}"
FIRMWARE_HOST = "fwcdn.shelly.cloud"
# a public archive of past firmware (walldisplay-firmware release), because Shelly serves only the
# current stable and drops the rest. see tools and .github/workflows/archive-firmware.yml in the app repo
FIRMWARE_ARCHIVE_TAG = "walldisplay-firmware"
FIRMWARE_ARCHIVE_BASE = f"https://github.com/{APP_REPO}/releases/download/{FIRMWARE_ARCHIVE_TAG}/"
FIRMWARE_INDEX_URL = f"{FIRMWARE_ARCHIVE_BASE}index.json"
# the firmware itself is checked by SHA-256, so the host list is only a second guard
ARCHIVE_HOSTS = frozenset({"github.com", "objects.githubusercontent.com"})
LATEST = "latest"
FIRMWARE_TIMEOUT = 900
FIRMWARE_MAX_BYTES = 1024 * 1024 * 1024

STOCK_START_TIMEOUT = 15
ARM_TIMEOUT = 15
SWAP_TIMEOUT = 120
PROBE_TIMEOUT = 10
"""the dd self-test for the new primary path should land in a second or two."""
FORGE_TIMEOUT = 120
"""how long to forge the whole-file gate and wait for the payload to be sourced as root."""
ROOT_TIMEOUT = 60
PAYLOAD_TIMEOUT = 300
STOCK_EXIT_TIMEOUT = 20
PUSH_TIMEOUT = 600
BOOT_AUTH_TIMEOUT = 60
"""after the reboot adbd may ask on the screen again to allow the key"""
MALI_ROOT_TIMEOUT = 120
"""how long the gpu page cache helper has to patch the cache and get the payload sourced as root."""

MALI_HELPER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), system.MALI_HELPER_NAME)


def mali_helper_available() -> bool:
    """Whether the bundled se_mali_root helper is present (the gpu page cache root needs it)."""
    return os.path.isfile(MALI_HELPER_PATH)


def _mali_helper_bytes() -> bytes:
    with open(MALI_HELPER_PATH, "rb") as handle:
        return handle.read()


Phase = Literal["idle", "pushing", "armed", "rooted"]

# step keys a provisioning may fall back from: nothing was changed on the display yet
SAFE_FALLBACK = frozenset(
    {
        "adb_root_failed",
        "firmware_download_failed",
        "firmware_newer",
        "firmware_older",
        "firmware_unknown",
        "firmware_unavailable",
        "stock_not_running",
        "watcher_failed",
        "swap_missed",
        "forge_missed",
        "mali_missed",
    }
)

_RUNNING: set[str] = set()
"""Hosts with a system install or owner restore in progress (two runs would break each other)."""


def ensure_idle(host: str) -> None:
    """Refuse other ADB work on a display while a system install or owner restore runs on it.

    checked by provision upgrade and revert and by the install_app install_apk and adb_shell
    actions and the app update entity
    """
    if host in _RUNNING:
        raise _error("system_install_running")


@contextlib.contextmanager
def _exclusive(host: str) -> Iterator[None]:
    ensure_idle(host)
    _RUNNING.add(host)
    try:
        yield
    finally:
        _RUNNING.discard(host)


@dataclass(frozen=True, slots=True)
class FirmwareInfo:
    """What the update server offers as the current firmware of the newer models."""

    version: str
    url: str
    digest: str


@dataclass(frozen=True, slots=True)
class Firmware:
    """A downloaded firmware zip in a temporary file."""

    version: str
    """The version in the zip's own manifest (the display checks the zip's signature)."""
    manifest: str | None
    path: str
    size: int


@dataclass(frozen=True, slots=True)
class SystemResult:
    """What the system install did."""

    method: system.Method
    device_owner: bool
    """ShellyElevate is the device owner afterwards."""


def _error(key: str, **placeholders: Any) -> AdbError:
    return AdbError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()} or None,
    )


async def async_firmware_info(hass: HomeAssistant) -> FirmwareInfo:
    """Ask the update server for the current firmware of the newer models (no download yet)."""
    # private certificate authority (the stock app does not check it either): the download is checked
    # against the SHA-256 its CDN address is made of and the version in the zip itself
    session = async_get_clientsession(hass, verify_ssl=False)
    try:
        async with asyncio.timeout(30):
            resp = await session.get(FIRMWARE_MANIFEST_URL)
            resp.raise_for_status()
            info = await resp.json(content_type=None)
        stable = info.get("stable") if isinstance(info, dict) else None
        if not isinstance(stable, dict) or not stable.get("url") or not stable.get("version"):
            raise ValueError("no stable firmware in the update server reply")
        url = str(stable["url"])
        parsed = urlparse(url)
        digest = parsed.path.rsplit("/", 1)[-1].lower()
        if parsed.scheme != "https" or parsed.hostname != FIRMWARE_HOST or len(digest) != 64:
            raise ValueError(f"unexpected firmware address {url}")
    except (TimeoutError, aiohttp.ClientError, ValueError) as err:
        raise _error("firmware_download_failed", error=str(err) or type(err).__name__) from err
    return FirmwareInfo(version=str(stable["version"]), url=url, digest=digest)


async def async_archive_index(hass: HomeAssistant) -> list[FirmwareInfo]:
    """The archived firmware versions (walldisplay-firmware release index.json), newest last."""
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(30):
            resp = await session.get(FIRMWARE_INDEX_URL)
            resp.raise_for_status()
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError) as err:
        raise _error("firmware_download_failed", error=str(err) or type(err).__name__) from err
    entries = data.get("firmware") if isinstance(data, dict) else None
    out: list[FirmwareInfo] = []
    for entry in entries if isinstance(entries, list) else []:
        # the archive also holds the legacy WallDisplay firmware; the root route is WallDisplayV2 only
        if not isinstance(entry, dict) or entry.get("name", system.FW_NAME) != system.FW_NAME:
            continue
        version, url, digest = entry.get("version"), entry.get("url"), str(entry.get("sha256", "")).lower()
        parsed = urlparse(str(url))
        if version and parsed.scheme == "https" and parsed.hostname in ARCHIVE_HOSTS and len(digest) == 64:
            out.append(FirmwareInfo(version=str(version), url=str(url), digest=digest))
    return out


async def async_default_firmware(hass: HomeAssistant, installed: str | None) -> str:
    """the firmware a run uses unless one is picked

    the version the display runs when the archive has it so no update is forced and else the current one
    """
    if installed:
        with contextlib.suppress(AdbError):
            for info in await async_archive_index(hass):
                if system.same_version(info.version, installed):
                    return info.version
    return LATEST


FIRMWARE_PREFIX = "shellyelevate-fw-"
FIRMWARE_STALE_S = 6 * 3600


def _sweep_stale_firmware() -> None:
    """Zips left behind by a run that Home Assistant did not finish (a restart during the download)."""
    folder = tempfile.gettempdir()
    now = time.time()
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.startswith(FIRMWARE_PREFIX) and now - os.path.getmtime(path) > FIRMWARE_STALE_S:
                with contextlib.suppress(OSError):
                    os.remove(path)


async def async_download_firmware(hass: HomeAssistant, info: FirmwareInfo) -> Firmware:
    """Download the firmware zip to a temporary file; checks its hash and the version in its manifest."""
    host = urlparse(info.url).hostname
    # Shelly's CDN uses a private certificate authority; the archive is on GitHub with a public one
    session = async_get_clientsession(hass, verify_ssl=host in ARCHIVE_HOSTS)
    await hass.async_add_executor_job(_sweep_stale_firmware)
    handle: IO[bytes] = await hass.async_add_executor_job(
        lambda: tempfile.NamedTemporaryFile(prefix=FIRMWARE_PREFIX, suffix=".zip", delete=False)  # noqa: SIM115
    )
    path = handle.name
    try:
        try:
            # the shared session would stop the download after its default 300 s
            timeout = aiohttp.ClientTimeout(total=FIRMWARE_TIMEOUT, sock_read=60)
            async with asyncio.timeout(FIRMWARE_TIMEOUT), session.get(info.url, timeout=timeout) as resp:
                resp.raise_for_status()
                sha = hashlib.sha256()
                size = 0
                async for chunk in resp.content.iter_chunked(1 << 20):
                    size += len(chunk)
                    if size > FIRMWARE_MAX_BYTES:
                        raise ValueError("firmware too large")
                    sha.update(chunk)
                    await hass.async_add_executor_job(handle.write, chunk)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise _error("firmware_download_failed", error=str(err) or type(err).__name__) from err
        finally:
            await hass.async_add_executor_job(handle.close)
        if sha.hexdigest() != info.digest:
            raise _error("firmware_download_failed", error="checksum mismatch")
        raw = await hass.async_add_executor_job(system.read_zip_manifest, path)
        version = system.parse_manifest(raw).get("version")
        key = system.version_key(version)
        if key is None or key != system.version_key(info.version):
            raise _error(
                "firmware_download_failed",
                error=f"the zip is version {version or 'unknown'}, the update server offered {info.version}",
            )
    except BaseException:
        await async_remove_firmware(hass, path)
        raise
    return Firmware(version=str(version), manifest=raw, path=path, size=size)


async def async_remove_firmware(hass: HomeAssistant, path: str) -> None:
    """Delete a downloaded firmware zip."""
    with contextlib.suppress(OSError):
        await hass.async_add_executor_job(os.remove, path)


async def _sh(device: AdbDevice, command: str, timeout: float = 30) -> str:
    output = await device.shell(command, transport_timeout_s=timeout, read_timeout_s=timeout, timeout_s=timeout * 2)
    return output.replace("\r", "").strip()


class SystemInstaller:
    """System install, upgrade and owner restore of one display."""

    def __init__(self, hass: HomeAssistant, adb: AdbManager, progress: ProgressCallback | None = None) -> None:
        """Initialize."""
        self.hass = hass
        self.adb = adb
        self._progress = progress
        self._phase: Phase = "idle"
        self._forging = False
        """the active delivery is the new forge, not the old watcher race (picks the right disarm)."""
        self._mali_run = False
        """the active delivery is the gpu page cache root (picks the right disarm and cleanup)."""

    def _step(self, step: str, status: str, **data: Any) -> None:
        if self._progress:
            self._progress(step, {"status": status, **data})

    async def async_route(self) -> system.Route:
        """Read-only: which system install the display takes."""
        self._step("route_check", "running", command=system.ROUTE_CHECK)
        route = system.parse_route(await self.adb.async_shell(system.ROUTE_CHECK, timeout=60, auth_timeout=60))
        self._step("route_check", "done", **route.as_dict())
        return route

    async def async_install(
        self,
        route: system.Route,
        apk: bytes,
        *,
        device_owner: bool = False,
        allow_firmware_update: bool = False,
        firmware_version: str | None = None,
    ) -> SystemResult:
        """Install the app the system way. The display reboots once."""
        method = route.method
        if method is None:
            raise _error("system_install_unavailable")
        with _exclusive(self.adb.host):
            if method == "gen1":
                await self._gen1(route, apk)
                return SystemResult("gen1", device_owner=False)
            return await self._gen2(
                route,
                apk,
                device_owner=device_owner,
                allow_firmware_update=allow_firmware_update,
                firmware_version=firmware_version,
            )

    async def async_prepare_restore(
        self, route: system.Route, *, allow_firmware_update: bool = False, firmware_version: str | None = None
    ) -> Firmware | None:
        """Everything that can fail before the owner restore changes the display: route and firmware.

        The caller hands the firmware to async_restore_owner, or deletes it (async_remove_firmware).
        None when the gpu page cache root is used, which needs no firmware at all.
        """
        ensure_idle(self.adb.host)
        if route.method != "gen2":
            raise _error("system_install_unavailable")
        if route.mali and mali_helper_available():
            return None
        info = await self._firmware_check(route, allow_firmware_update, firmware_version)
        return await self._firmware_download(info, route, allow_firmware_update)

    async def async_restore_owner(
        self, route: system.Route, *, allow_firmware_update: bool = False, firmware: Firmware | None = None
    ) -> None:
        """Give the device owner role back to the stock app (the revert needs it before an uninstall)."""
        use_mali = route.mali and mali_helper_available()
        if firmware is None and not use_mali:
            firmware = await self.async_prepare_restore(route, allow_firmware_update=allow_firmware_update)
        try:
            with _exclusive(self.adb.host):
                if use_mali:
                    payload_log = await self._mali("restore")
                else:
                    assert firmware is not None
                    manifest = system.payload_manifest(firmware.manifest, route)
                    payload_log = await self._race(system.build_payload(manifest, "restore"), firmware, apk=None)
                if "restored" not in payload_log:
                    self._step(
                        "restore_owner", "failed", error="no stock copy was put back, the files were only unlocked"
                    )
                if system.ADMIN_REMOVE_FAILED in payload_log:
                    self._step("restore_owner", "failed", error="the active admin record could not be removed")
                await self._reboot()
        finally:
            if firmware is not None:
                await async_remove_firmware(self.hass, firmware.path)
        dump = await self.adb.async_shell(system.OWNER_CHECK, timeout=30)
        owner, admin = system.owner_status(dump)
        if owner:
            raise _error("owner_restore_failed")
        if admin:
            self._step(
                "restore_owner",
                "failed",
                error="Android still lists Shelly Elevate as an active admin, so it may not uninstall",
            )

    # ------------------------------------------------------------------ gen1

    async def _gen1(self, route: system.Route, apk: bytes) -> None:
        if not route.shell_root:
            self._step("adb_root", "running", command="adb root")
            if not await self.adb.async_adb_root():
                self._step("adb_root", "failed", error="adbd did not come back as root")
                raise _error("adb_root_failed")
            self._step("adb_root", "done")

        async def _run(device: AdbDevice) -> None:
            self._step("priv_app_prepare", "running", command=system.GEN1_PREPARE)
            output = await _sh(device, system.GEN1_PREPARE, 60)
            if "ready" not in output:
                self._step("priv_app_prepare", "failed", error=output[-300:])
                raise _error("system_not_writable")
            self._step("priv_app_prepare", "done", output=output[-300:])
            self._step("push", "running", bytes=len(apk), command=f"push {system.PRIV_APK} ({len(apk)} bytes)")
            try:
                await device.push(_stream(apk), system.PRIV_APK, transport_timeout_s=120, read_timeout_s=PUSH_TIMEOUT)
            except BaseException:
                # no half written app in /system and /system read-only again, also after a cancel
                with contextlib.suppress(Exception):
                    await _uncancellable(_sh(device, system.GEN1_UNDO_PUSH, 30))
                raise
            self._step("push", "done")

        await self.adb.async_session(_run, auth_timeout=30)
        # adbd stays root until the reboot, so this session is root too
        done = await self.adb.async_run_steps(
            system.gen1_finish_commands(self.adb.public_key), self._progress, auth_timeout=30
        )
        if "priv_app" not in done:
            raise _error("system_not_writable")
        await self._reboot()
        after = await self.async_route()
        if not after.priv_app:
            raise _error("system_install_missing")

    # ------------------------------------------------------------------ gen2

    def _check_version(self, version: str, route: system.Route, allow_firmware_update: bool) -> None:
        """A lost race installs this firmware for real: never older, newer only when allowed."""
        match = system.compare_firmware(version, route.stock_version)
        if match == "same" or (match == "newer" and allow_firmware_update):
            return
        self._step("firmware", "failed", error=f"Shelly firmware {version}, display {route.stock_version}")
        key = {"older": "firmware_older", "newer": "firmware_newer"}.get(match, "firmware_unknown")
        raise _error(key, official=version, installed=route.stock_version or "?")

    async def _resolve_info(self, firmware_version: str | None) -> FirmwareInfo:
        """The firmware to use: the current one from Shelly, or a pinned version from the archive."""
        if not firmware_version or firmware_version == LATEST:
            return await async_firmware_info(self.hass)
        for info in await async_archive_index(self.hass):
            if info.version == firmware_version:
                return info
        raise _error("firmware_unavailable", version=firmware_version)

    async def _firmware_check(
        self, route: system.Route, allow_firmware_update: bool, firmware_version: str | None
    ) -> FirmwareInfo:
        """Before the download: which firmware and whether its version is allowed on this display."""
        self._step("firmware", "running", command=f"GET {FIRMWARE_MANIFEST_URL}")
        try:
            info = await self._resolve_info(firmware_version)
        except AdbError as err:
            self._step("firmware", "failed", error=str(err))
            raise
        self._check_version(info.version, route, allow_firmware_update)
        return info

    async def _firmware_download(
        self, info: FirmwareInfo, route: system.Route, allow_firmware_update: bool
    ) -> Firmware:
        """Download and check the version again, now the one in the zip."""
        self._step("firmware", "running", command=f"GET {info.url}")
        try:
            firmware = await async_download_firmware(self.hass, info)
        except AdbError as err:
            self._step("firmware", "failed", error=str(err))
            raise
        try:
            self._check_version(firmware.version, route, allow_firmware_update)
        except AdbError:
            await async_remove_firmware(self.hass, firmware.path)
            raise
        self._step("firmware", "done", version=firmware.version, installed=route.stock_version, bytes=firmware.size)
        return firmware

    async def _gen2(
        self,
        route: system.Route,
        apk: bytes,
        *,
        device_owner: bool,
        allow_firmware_update: bool,
        firmware_version: str | None,
    ) -> SystemResult:
        if device_owner and not await self.hass.async_add_executor_job(system.apk_has_admin_receiver, apk):
            # releases before device owner support: the app still goes in as root, without the owner swap
            self._step("owner", "failed", error="this app version cannot be the device owner yet")
            device_owner = False
        if route.mali and mali_helper_available():
            # the new primary path: the gpu page cache root, no firmware and no stock verifier race,
            # and it works where the forge signature gate is patched for real (2.8.7)
            payload_log = await self._mali("install", apk=apk, device_owner=device_owner)
        elif route.forge and await self._probe_forge():
            # a local-root forge that needs NO genuine signed firmware zip
            payload_log = await self._forge(route, apk, device_owner=device_owner)
        else:
            # fallback: the old watcher race, which still needs a genuine signed firmware zip
            info = await self._firmware_check(route, allow_firmware_update, firmware_version)
            firmware = await self._firmware_download(info, route, allow_firmware_update)
            try:
                manifest = system.payload_manifest(firmware.manifest, route)
                payload = system.build_payload(
                    manifest, "install", device_owner=device_owner, adb_key=self.adb.public_key
                )
                payload_log = await self._race(payload, firmware, apk=apk)
            finally:
                await async_remove_firmware(self.hass, firmware.path)
        if system.PAYLOAD_INSTALLED not in payload_log:
            self._step("root_install", "failed", error=_tail(payload_log))
            raise _error("payload_install_failed", log=_tail(payload_log))
        owner_ready = system.OWNER_READY in payload_log
        if device_owner and not owner_ready:
            self._step("owner", "failed", error=_tail(payload_log))
        await self._reboot()
        after = await self.async_route()
        if not after.app_installed:
            raise _error("system_install_missing")
        is_owner = False
        if device_owner and owner_ready:
            self._step("owner", "running", command=system.OWNER_CHECK)
            owner, admin = system.owner_status(await self.adb.async_shell(system.OWNER_CHECK, timeout=30))
            if owner and not admin:
                # the payload sets it with dpm but that may not have stuck so one more try as shell
                with contextlib.suppress(AdbError):
                    await self.adb.async_shell(system.SET_ACTIVE_ADMIN, timeout=30)
                owner, admin = system.owner_status(await self.adb.async_shell(system.OWNER_CHECK, timeout=30))
            is_owner = owner
            if owner and admin:
                self._step("owner", "done")
            elif owner:
                # the stock owner runs without an active admin too so this only warns
                self._step(
                    "owner",
                    "failed",
                    error="Shelly Elevate is the device owner, but Android does not list it as an active admin",
                )
            else:
                self._step("owner", "failed", error=f"Android reports owner={owner} admin={admin}")
        return SystemResult("gen2", device_owner=is_owner)

    async def _mali(self, mode: system.PayloadMode, *, apk: bytes | None = None, device_owner: bool = False) -> str:
        """GPU page cache root: push the helper and the payload, run it, let it finish. Never reboots.

        the on-disk stock updater is never changed; the helper only swaps its first page in the cache
        and restores it, and a reboot drops the patched page, so an interrupted run cannot brick it.
        """
        binary = await self.hass.async_add_executor_job(_mali_helper_bytes)
        script = system.mali_root_script(mode, device_owner=device_owner, adb_key=self.adb.public_key)
        self._phase = "idle"
        self._mali_run = True
        try:
            task = asyncio.ensure_future(
                self.adb.async_session(lambda d: self._mali_session(d, binary, script, apk), auth_timeout=30)
            )
            return await self._see_delivery(task)
        finally:
            self._mali_run = False

    async def _mali_session(self, device: AdbDevice, binary: bytes, script: str, apk: bytes | None) -> str:
        if await _sh(device, system.STOCK_SCRIPT_RUNNING):
            # an earlier run of ours may still be rooting or installing as root
            earlier = await _sh(device, system.READ_PAYLOAD)
            if (system.PAYLOAD_ROOT in earlier and system.PAYLOAD_DONE not in earlier) or await _sh(
                device, system.MALI_RUNNING
            ):
                raise _error("payload_running")
            raise _error("stock_update_busy")
        await _sh(device, system.STOP_MALI)
        await _sh(device, system.MALI_CLEAN)

        files: list[tuple[bytes, str, int]] = [
            (binary, system.MALI_BIN, len(binary)),
            (script.encode(), system.MALI_SCRIPT, 0),
        ]
        if apk is not None:
            files.insert(0, (apk, system.PAYLOAD_APK, len(apk)))
        total = sum(size for _, _, size in files)
        self._step("push", "running", bytes=total, command=" ".join(f"push {path}" for _, path, _ in files))
        self._phase = "pushing"
        for data, path, _ in files:
            await device.push(_stream(data), path, transport_timeout_s=120, read_timeout_s=PUSH_TIMEOUT)
        self._step("push", "done")

        # the helper patches the page cache and sets the update trigger itself, so from here the display
        # needs cleanup (the trigger cleared; the patched page is dropped by the reboot either way).
        self._step("swap", "running", command=system.mali_start_command(PAYLOAD_TIMEOUT))
        await _sh(device, system.mali_start_command(PAYLOAD_TIMEOUT))
        self._phase = "armed"
        rooted: bool | None = bool(
            await _poll(lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_ROOT), MALI_ROOT_TIMEOUT)
        )
        if not rooted:
            rooted = await self._mali_disarm(device)
        if rooted is None:
            self._step("swap", "failed", error="lost the display while rooting")
            raise _error("swap_unknown")
        if not rooted:
            self._phase = "idle"
            self._step("swap", "failed", error=_tail(await _sh(device, system.READ_MALI_OUT)))
            raise _error("mali_missed")
        self._phase = "rooted"
        self._step("swap", "done")

        self._step("root_install", "running", command=system.READ_PAYLOAD)
        payload_log = await _poll(
            lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_DONE), PAYLOAD_TIMEOUT, interval=2
        ) or await _sh(device, system.READ_PAYLOAD)
        if system.PAYLOAD_DONE not in payload_log:
            self._step("root_install", "failed", error=_tail(payload_log))
            raise _error("payload_timeout")
        self._step("root_install", "done", output=_tail(payload_log, 1500))
        # the helper restores the page cache and exits on its own once the payload is done
        await _poll(lambda: _empty(_sh(device, system.MALI_RUNNING)), STOCK_EXIT_TIMEOUT)
        await _sh(device, system.MALI_CLEANUP)
        self._phase = "idle"
        return payload_log

    async def _mali_disarm(self, device: AdbDevice) -> bool | None:
        """True when the payload runs as root, False when the display is clean again, None when unknown.

        the on-disk updater is never changed and a reboot drops the patched page, so a clean exit only
        needs to stop the helper and clear the trigger it set.
        """
        try:
            if system.PAYLOAD_ROOT in await _sh(device, system.READ_PAYLOAD):
                return True
            await _sh(device, system.STOP_MALI)
            await _sh(device, system.MALI_CLEAR_TRIGGER)
            busy = await _sh(device, system.STOCK_SCRIPT_RUNNING)
        except Exception:  # adb_shell raises many exception types
            _LOGGER.debug("Disarming the mali root on %s failed", self.adb.host, exc_info=True)
            return None
        if not busy:
            self._phase = "idle"
            with contextlib.suppress(Exception):
                await _sh(device, system.MALI_CLEANUP)
            return False
        return None

    async def _race(self, payload: bytes, official: Firmware, *, apk: bytes | None) -> str:
        """Win the watcher race and let the payload run as root; returns its log. Never reboots."""
        self._phase = "idle"
        task = asyncio.ensure_future(
            self.adb.async_session(lambda d: self._race_session(d, payload, official.path, apk), auth_timeout=30)
        )
        return await self._see_delivery(task)

    async def _probe_forge(self) -> bool:
        """Confirm PRIMITIVE 1 (the root dd) actually lands on this display with a quick self-test.

        getenforce and the flash_img factory service are read at route time; this proves the primitive
        on models not tested yet (like the XL), so the new primary path is only taken when it is safe.
        Nothing on the display is changed for good: a temp file is written and the props are cleared.
        """
        token = f"se_probe_{secrets.token_hex(6)}"
        self._step("probe", "running", command=system.forge_selftest_setup(token))

        async def _run(device: AdbDevice) -> bool:
            await _sh(device, system.forge_selftest_setup(token))
            landed = await _poll(lambda: _contains(_sh(device, system.FORGE_SELFTEST_READ), token), PROBE_TIMEOUT)
            await _sh(device, system.FORGE_SELFTEST_CLEAN)
            return bool(landed)

        try:
            ok = await self.adb.async_session(_run, auth_timeout=30)
        except AdbError:
            ok = False
        if ok:
            self._step("probe", "done")
        else:
            self._step("probe", "failed", error="the flash_img root dd did not land, using the firmware route")
        return ok

    async def _forge(self, route: system.Route, apk: bytes, *, device_owner: bool) -> str:
        """New primary path: forge the signature gates and let the payload run as root. Never reboots.

        reuses the same root payload as the old method (build_payload / payload_script); only the
        delivery differs and no genuine signed firmware zip is needed. undoable until the payload runs
        as root, like the old method.
        """
        manifest = system.forge_manifest(route)
        payload = system.build_payload(manifest, "install", device_owner=device_owner, adb_key=self.adb.public_key)
        self._phase = "idle"
        self._forging = True
        try:
            task = asyncio.ensure_future(
                self.adb.async_session(lambda d: self._forge_session(d, payload, apk), auth_timeout=30)
            )
            return await self._see_delivery(task)
        finally:
            self._forging = False

    async def _see_delivery(self, task: asyncio.Future[str]) -> str:
        """Wait for the race or forge, cleaning up the display on an error or a cancel (see _see_through)."""
        try:
            return await self._see_through(task)
        except AdbError as err:
            if self._armed():
                await self._abort_armed()
            elif self._pushing():
                await self._remove_pushed()
            elif self._rooted() and err.translation_key == "adb_command_failed":
                # the payload goes on as root without us
                raise _error("payload_running") from err
            raise
        except BaseException:
            if self._armed():
                await self._abort_armed()
            elif self._pushing():
                await self._remove_pushed()
            raise
        finally:
            self._phase = "idle"

    async def _see_through(self, task: asyncio.Future[str]) -> str:
        """Wait for the race. A cancel after the swap still waits for the payload to finish.

        A cancel (the panel closed, the websocket dropped) before the swap stops the race; after it the
        payload runs as root and a reboot or a second run would cut pm install or the owner swap.
        """
        cancelled = False
        while not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError:
                if not self._rooted():
                    task.cancel()
                    await asyncio.wait([task])
                    if not task.cancelled():
                        task.exception()
                    raise
                cancelled = True
        if cancelled:
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        return task.result()

    async def _remove_pushed(self) -> None:
        """A run that failed while pushing: no hundreds of MB left in /data/local/tmp."""

        if self._mali_run:
            cleanup = system.MALI_CLEANUP
        elif self._forging:
            cleanup = system.FORGE_CLEANUP
        else:
            cleanup = system.CLEANUP

        async def _run(device: AdbDevice) -> None:
            await _sh(device, cleanup)

        with contextlib.suppress(Exception):
            await _uncancellable(self.adb.async_session(_run, auth_timeout=10))

    def _armed(self) -> bool:
        """The zips and the watcher are on the display and the trigger may be set."""
        return self._phase == "armed"

    def _pushing(self) -> bool:
        """Files are being pushed, the trigger is not set yet."""
        return self._phase == "pushing"

    def _rooted(self) -> bool:
        """The swap happened and the payload runs as root."""
        return self._phase == "rooted"

    async def _abort_armed(self) -> None:
        """Clear the trigger and both zips after an error or a cancel; raise when that did not work."""
        # a cancelled run must still clean up the display
        swapped = await _uncancellable(self._disarm_in_new_session())
        if swapped is None:
            raise _error("swap_unknown")
        if swapped:
            raise _error("payload_unconfirmed")

    async def _race_session(self, device: AdbDevice, payload: bytes, official: str, apk: bytes | None) -> str:
        if await _sh(device, system.STOCK_SCRIPT_RUNNING):
            # an earlier run of ours may still be armed, swapped or installing as root
            earlier = await _sh(device, system.READ_PAYLOAD)
            if (
                (system.PAYLOAD_ROOT in earlier and system.PAYLOAD_DONE not in earlier)
                or system.SWAPPED in await _sh(device, system.READ_SWAP)
                or await _sh(device, system.WATCHER_RUNNING)
            ):
                raise _error("payload_running")
            raise _error("stock_update_busy")
        await _sh(device, system.STOP_WATCHER)
        await _sh(device, system.CLEAN_LOGS)

        marker = f"SE_ARM_{secrets.token_hex(6)}"
        official_size = await self.hass.async_add_executor_job(os.path.getsize, official)
        files: list[tuple[bytes | str, str, int]] = [
            (payload, system.PAYLOAD_ZIP, len(payload)),
            (official, system.OFFICIAL_ZIP, official_size),
            (system.watcher_script(marker), system.WATCHER_SH, 0),
        ]
        if apk is not None:
            files.insert(0, (apk, system.PAYLOAD_APK, len(apk)))
        total = sum(size for _, _, size in files)
        self._step("push", "running", bytes=total, command=" ".join(f"push {path}" for _, path, _ in files))
        self._phase = "pushing"
        for data, path, _ in files:
            # the firmware zip goes from its file, not through memory
            source = _stream(data) if isinstance(data, bytes) else data
            await device.push(source, path, transport_timeout_s=120, read_timeout_s=PUSH_TIMEOUT)
        self._step("push", "done")
        # from here on an abort has to clean up the display
        self._phase = "armed"

        self._step("stock_running", "running", command=system.STOCK_RUNNING)
        if not await _sh(device, system.STOCK_RUNNING):
            home = await _sh(device, system.STOCK_HOME)
            await _sh(
                device,
                f"am start -n {home}"
                if "/" in home
                else f"monkey -p {steps.STOCK_PACKAGE} -c android.intent.category.LAUNCHER --pct-syskeys 0 1",
            )
            if not await _poll(lambda: _sh(device, system.STOCK_RUNNING), STOCK_START_TIMEOUT):
                self._step("stock_running", "failed", error="the stock app is not running")
                await self._disarm(device)
                raise _error("stock_not_running")
        self._step("stock_running", "done")

        self._step("arm", "running", command=system.START_WATCHER)
        await _sh(device, system.CLEAR_LOGCAT)
        await _sh(device, system.START_WATCHER)
        armed = await _poll(lambda: _contains(_sh(device, system.arm_command(marker)), marker), ARM_TIMEOUT)
        if not armed:
            self._step("arm", "failed", error=await _watcher_error(device))
            await self._disarm(device)
            raise _error("watcher_failed")
        self._step("arm", "done")

        self._step("swap", "running", command=system.TRIGGER)
        await _sh(device, system.TRIGGER)
        swapped: bool | None = bool(
            await _poll(lambda: _contains(_sh(device, system.READ_SWAP), system.SWAPPED), SWAP_TIMEOUT)
        )
        if not swapped:
            swapped = await self._disarm(device)
        if swapped is None:
            self._step("swap", "failed", error="lost the display while waiting")
            raise _error("swap_unknown")
        if not swapped:
            self._phase = "idle"
            stock_log = await _sh(device, system.STOCK_LOG)
            self._step("swap", "failed", error=_tail(stock_log))
            if system.STOCK_VERIFIED in stock_log:
                raise _error("swap_verified_not_swapped")
            raise _error("swap_missed")
        self._phase = "rooted"
        self._step("swap", "done")

        self._step("root_install", "running", command=system.READ_PAYLOAD)
        payload_log = await _poll(
            lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_ROOT), ROOT_TIMEOUT
        )
        await _sh(device, system.STOP_WATCHER)
        if not payload_log:
            stock_log = await _sh(device, system.STOCK_LOG)
            self._step("root_install", "failed", error=_tail(stock_log))
            if system.STOCK_REFUSED.search(stock_log):
                raise _error("stock_refused")
            raise _error("payload_unconfirmed")
        # root is confirmed, so our script is the one running: let it finish
        payload_log = await _poll(
            lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_DONE), PAYLOAD_TIMEOUT, interval=2
        ) or await _sh(device, system.READ_PAYLOAD)
        if system.PAYLOAD_DONE not in payload_log:
            self._step("root_install", "failed", error=_tail(payload_log))
            raise _error("payload_timeout")
        self._step("root_install", "done", output=_tail(payload_log, 1500))
        # the stock script removes the zip and clears the trigger on its way out
        await _poll(lambda: _empty(_sh(device, system.STOCK_SCRIPT_RUNNING)), STOCK_EXIT_TIMEOUT)
        await _sh(device, system.CLEANUP)
        self._phase = "idle"
        return payload_log

    async def _forge_session(self, device: AdbDevice, payload: bytes, apk: bytes | None) -> str:
        if await _sh(device, system.STOCK_SCRIPT_RUNNING):
            # an earlier run of ours may still be forging or installing as root
            earlier = await _sh(device, system.READ_PAYLOAD)
            if (system.PAYLOAD_ROOT in earlier and system.PAYLOAD_DONE not in earlier) or await _sh(
                device, system.FORGE_RUNNING
            ):
                raise _error("payload_running")
            raise _error("stock_update_busy")
        await _sh(device, system.STOP_FORGE)
        await _sh(device, system.CLEAN_LOGS)

        files: list[tuple[bytes, str, int]] = [
            (payload, system.PAYLOAD_ZIP, len(payload)),
            (system.forge_loop_script(), system.FORGE_SH, 0),
        ]
        if apk is not None:
            files.insert(0, (apk, system.PAYLOAD_APK, len(apk)))
        total = sum(size for _, _, size in files)
        self._step("push", "running", bytes=total, command=" ".join(f"push {path}" for _, path, _ in files))
        self._phase = "pushing"
        for data, path, _ in files:
            await device.push(_stream(data), path, transport_timeout_s=120, read_timeout_s=PUSH_TIMEOUT)
        self._step("push", "done")

        # pm hide so the real verifier cannot write "0" and race the forge; reversible with pm unhide.
        # from here on an abort has to clean up the display (unhide, clear the trigger and the props).
        self._step("arm", "running", command=system.HIDE_STOCK)
        await _sh(device, system.HIDE_STOCK)
        self._phase = "armed"
        # PRIMITIVE 1: root-dd the payload zip into the root-only ota dir the stock updater reads
        await _sh(device, system.DELIVER_PAYLOAD)
        self._step("arm", "done")

        # PRIMITIVE 2: trigger the stock root updater and forge the whole-file gate until the payload
        # is sourced as root. the trigger is cleared first so setting it is always a change for init.
        self._step("swap", "running", command=system.FORGE_TRIGGER)
        await _sh(device, system.CLEAR_ARRIVED)
        await _sh(device, system.START_FORGE)
        await _sh(device, system.FORGE_TRIGGER)
        rooted: bool | None = bool(
            await _poll(lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_ROOT), FORGE_TIMEOUT)
        )
        if not rooted:
            rooted = await self._forge_disarm(device)
        if rooted is None:
            self._step("swap", "failed", error="lost the display while forging")
            raise _error("swap_unknown")
        if not rooted:
            self._phase = "idle"
            stock_log = await _sh(device, system.STOCK_LOG)
            self._step("swap", "failed", error=_tail(stock_log))
            if system.STOCK_REFUSED.search(stock_log):
                raise _error("stock_refused")
            raise _error("forge_missed")
        self._phase = "rooted"
        self._step("swap", "done")

        # root is confirmed, so our script is the one running: stop forging and let it finish
        self._step("root_install", "running", command=system.READ_PAYLOAD)
        await _sh(device, system.STOP_FORGE)
        payload_log = await _poll(
            lambda: _contains(_sh(device, system.READ_PAYLOAD), system.PAYLOAD_DONE), PAYLOAD_TIMEOUT, interval=2
        ) or await _sh(device, system.READ_PAYLOAD)
        if system.PAYLOAD_DONE not in payload_log:
            self._step("root_install", "failed", error=_tail(payload_log))
            raise _error("payload_timeout")
        self._step("root_install", "done", output=_tail(payload_log, 1500))
        # the stock script removes the root-only ota zip and clears the trigger on its way out
        await _poll(lambda: _empty(_sh(device, system.STOCK_SCRIPT_RUNNING)), STOCK_EXIT_TIMEOUT)
        await _sh(device, system.FORGE_CLEANUP)
        self._phase = "idle"
        return payload_log

    async def _forge_disarm(self, device: AdbDevice) -> bool | None:
        """True when the payload runs as root, False when the display is clean again, None when unknown."""
        try:
            await _sh(device, system.STOP_FORGE)
            if system.PAYLOAD_ROOT in await _sh(device, system.READ_PAYLOAD):
                return True
            # unhide the stock app and clear the trigger and props so nothing sources our zip
            await _sh(device, system.FORGE_DISARM)
            clean = await _sh(device, system.FORGE_DISARM_CHECK)
            busy = await _sh(device, system.STOCK_SCRIPT_RUNNING)
        except Exception:  # adb_shell raises many exception types
            _LOGGER.debug("Disarming the forge on %s failed", self.adb.host, exc_info=True)
            return None
        if clean.strip() == "" and not busy:
            self._phase = "idle"
            # nothing was sourced: the temp files and the stock hide can go too
            with contextlib.suppress(Exception):
                await _sh(device, system.FORGE_CLEANUP)
            return False
        return None

    async def _disarm(self, device: AdbDevice) -> bool | None:
        """True when the swap happened, False when the display is clean again, None when unknown."""
        try:
            await _sh(device, system.STOP_WATCHER)
            # the watcher can die between its mv and the SWAPPED line: a missing payload.zip means the mv happened
            if system.SWAPPED in await _sh(device, system.READ_SWAP):
                return True
            if await _sh(device, system.PAYLOAD_PRESENT) == "no":
                return True
            await _sh(device, system.DISARM)
            clean = await _sh(device, system.DISARM_CHECK)
        except Exception:  # adb_shell raises many exception types
            _LOGGER.debug("Disarming %s failed", self.adb.host, exc_info=True)
            return None
        if clean == "":
            self._phase = "idle"
            # the watcher is gone and nothing was swapped: the app and the watcher can go too
            with contextlib.suppress(Exception):
                await _sh(device, system.CLEANUP)
            return False
        return None

    async def _disarm_in_new_session(self) -> bool | None:
        if self._mali_run:
            disarm = self._mali_disarm
        elif self._forging:
            disarm = self._forge_disarm
        else:
            disarm = self._disarm
        try:
            swapped = await self.adb.async_session(disarm, auth_timeout=10)
        except AdbError:
            swapped = None
        if swapped is not False:
            # also logged here: after a cancel nobody sees the error
            _LOGGER.warning("Could not confirm that %s is clean after an aborted system install", self.adb.host)
        return swapped

    async def _reboot(self) -> None:
        boot_id = await self.adb.async_boot_id()
        self._step("reboot", "running", command="reboot")
        try:
            await self.adb.async_reboot()
        except AdbError as err:
            # the reboot often cuts the connection before adbd answers
            _LOGGER.debug("Reboot of %s: %s", self.adb.host, err)
        self._step("reboot", "done")
        self._step("wait_boot", "running")
        if not await self.adb.async_wait_for_boot(boot_id=boot_id, auth_timeout=BOOT_AUTH_TIMEOUT):
            self._step("wait_boot", "failed", error="the display did not come back on ADB")
            raise _error("boot_timeout")
        self._step("wait_boot", "done")


async def _uncancellable(aw: Any) -> Any:
    """Await a cleanup to its end even when cancelled meanwhile, then pass the cancel on."""
    task = asyncio.ensure_future(aw)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled() and task.exception():
            _LOGGER.debug("Cleanup after a cancel failed", exc_info=task.exception())
        raise asyncio.CancelledError
    return task.result()


def _stream(data: bytes) -> io.BytesIO:
    return io.BytesIO(data)


async def _watcher_error(device: AdbDevice) -> str:
    """Why the watcher did not arm, with what it printed."""
    error = "the watcher did not come up"
    with contextlib.suppress(Exception):  # only a hint, the disarm after it must still run
        if await _sh(device, system.WATCHER_RUNNING):
            error = "the watcher runs but did not see the arm marker"
        if out := await _sh(device, system.READ_WATCHER_OUT):
            error = f"{error}: {out}"
    return error


def _tail(text: str, size: int = 500) -> str:
    return text.strip()[-size:]


async def _contains(output: Any, needle: str) -> str:
    text = str(await output)
    return text if needle in text else ""


async def _empty(output: Any) -> bool:
    return not str(await output).strip()


async def _poll(check: Any, timeout: float, *, interval: float = 1) -> Any:
    """Call check() until it returns something truthy or the timeout passes."""
    deadline = time.monotonic() + timeout
    while True:
        value = await check()
        if value or time.monotonic() >= deadline:
            return value
        await asyncio.sleep(interval)
