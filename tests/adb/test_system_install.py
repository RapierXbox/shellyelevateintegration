"""System install over a fake display (adb/system_install.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
import inspect
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
import zipfile

from homeassistant.core import HomeAssistant
import pytest

from custom_components.shellyelevateintegration.adb import system, system_install
from custom_components.shellyelevateintegration.adb.keys import AdbKey, generate_key
from custom_components.shellyelevateintegration.adb.manager import AdbError, AdbManager
from custom_components.shellyelevateintegration.adb.system_install import Firmware, FirmwareInfo, SystemInstaller

MANAGER = "custom_components.shellyelevateintegration.adb.manager"
SYSTEM_INSTALL = "custom_components.shellyelevateintegration.adb.system_install"
MANIFEST = {"name": "WallDisplayV2", "version": "2.8.5", "build_id": "20261108-215335/2.8.5-b566114e7"}
GEN2 = (
    "sdk=30\ndebuggable=0\nshell_uid=2000\ngen2_script=/system/bin/check_stargate_update.sh\n"
    "stock=package:/system/priv-app/Stargate/Stargate.apk\nstock_disabled=0\nstock_version=2.8.5-b566114e7\n"
    "display_id=20261108-215335/2.8.5-b566114e7\napp=\npriv_app=\nowner=0\n"
)
GEN1 = (
    "sdk=24\ndebuggable=1\nshell_uid=2000\ngen2_script=\nstock=package:/system/priv-app/Stargate.apk\napp=\nowner=0\n"
)
OWNER_DUMP = (
    "  Device Owner:\n    admin=ComponentInfo{me.rapierxbox.shellyelevatev2/x.ShellyDeviceAdminReceiver}\n"
    "  Enabled Device Admins (User 0):\n    me.rapierxbox.shellyelevatev2/.ShellyDeviceAdminReceiver:\n"
)
OWNER_ONLY_DUMP = OWNER_DUMP.split("  Enabled")[0] + "  Enabled Device Admins (User 0):\n\n"
ADMIN_ONLY_DUMP = "  Enabled Device Admins (User 0):\n    me.rapierxbox.shellyelevatev2/.ShellyDeviceAdminReceiver:\n"


def _zip(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


APK = _zip({"classes.dex": b"LShellyDeviceAdminReceiver;"})
OLD_APK = _zip({"classes.dex": b"nothing"})
FW_DATA = _zip({"manifest.json": json.dumps(MANIFEST)})
FW_INFO = FirmwareInfo(version="2.8.5", url="https://fwcdn.shelly.cloud/x", digest="0" * 64)


async def _yield() -> None:
    """One turn of the event loop (asyncio.sleep is patched away in these tests)."""
    future = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(lambda: future.done() or future.set_result(None))
    await future


class FakeDisplay:
    """adbd of a display that plays the stock update script."""

    def __init__(self, route: str) -> None:
        """Initialize."""
        self.route = route
        self.route_after = route
        self.commands: list[str] = []
        self.pushed: dict[str, bytes] = {}
        self.swap = True
        self.watcher_ok = True
        self.swapped = False
        self.payload_log = "payload uid: uid=0(root)\npm install rc=0\ndevice owner files ready: 1\npayload done\n"
        self.stock_log = ""
        self.rebooted = False
        self.drop_after_reboot = 1
        self.rooted = False
        self.hooks: dict[str, Callable[[], None]] = {}
        self.push_hooks: dict[str, Callable[[], Any]] = {}
        self.stock_script = ""
        # fragment -> output, before the usual answers
        self.answers: dict[str, str] = {}
        self.owner_dump = OWNER_DUMP
        self.refuse = False
        self.reboot_drops = False
        # every shell command gives the event loop a turn, as a real connection does
        self.slow = False
        # a transport that turns a cancel into a connection error
        self.cancel_as_error = False

    async def connect(self, rsa_keys: list[Any], auth_timeout_s: float) -> None:
        if self.refuse:
            raise ConnectionRefusedError
        if self.rebooted and self.drop_after_reboot:
            self.drop_after_reboot -= 1
            raise ConnectionRefusedError

    async def close(self) -> None:
        pass

    async def root(self, **kwargs: Any) -> str:
        self.rooted = True
        raise ConnectionResetError  # adbd restarts before it answers

    async def reboot(self, **kwargs: Any) -> None:
        self.rebooted = True
        if self.reboot_drops:
            raise ConnectionResetError

    async def push(self, source: io.BytesIO | str, path: str, **kwargs: Any) -> None:
        if path in self.push_hooks and inspect.isawaitable(result := self.push_hooks[path]()):
            await result
        self.pushed[path] = source.read() if isinstance(source, io.BytesIO) else Path(source).read_bytes()

    async def shell(self, command: str, **kwargs: Any) -> str:
        self.commands.append(command)
        if self.slow:
            try:
                await _yield()
            except asyncio.CancelledError:
                if not self.cancel_as_error:
                    raise
                raise ConnectionResetError from None
        for fragment, hook in list(self.hooks.items()):
            if fragment in command:
                hook()
        for fragment, output in list(self.answers.items()):
            if fragment in command:
                return output
        if command == system.ROUTE_CHECK:
            return self.route_after if self.rebooted else self.route
        if command.startswith("log -p E"):
            marker = command.split()[5].rstrip(";")
            return marker if self.watcher_ok else ""
        if command == system.TRIGGER:
            self.swapped = self.swap
            return ""
        answers = {
            system.STOCK_SCRIPT_RUNNING: self.stock_script,
            system.WATCHER_RUNNING: "",
            system.STOCK_RUNNING: "1234",
            "cat /proc/sys/kernel/random/boot_id": "boot-2" if self.rebooted else "boot-1",
            system.READ_SWAP: system.SWAPPED if self.swapped else "",
            system.READ_PAYLOAD: self.payload_log if self.swapped else "",
            system.PAYLOAD_PRESENT: "no" if self.swapped else "yes",
            system.STOCK_LOG: self.stock_log,
            system.OWNER_CHECK: self.owner_dump,
            system.GEN1_PREPARE: "ready",
            "id -u": "0" if self.rooted else "2000",
            "getprop sys.boot_completed": "1",
        }
        return next((out for key, out in answers.items() if command == key or command.startswith(key)), "")


@pytest.fixture(scope="module")
def adb_key() -> AdbKey:
    """One RSA key for all tests (generating one is slow)."""
    return generate_key()


@pytest.fixture(autouse=True)
def fast(tmp_path: Path) -> Generator[None]:
    """No real waiting; the firmware "download" is a zip in a temporary file."""
    zip_path = tmp_path / "fw.zip"
    zip_path.write_bytes(FW_DATA)
    firmware = Firmware(version="2.8.5", manifest=json.dumps(MANIFEST), path=str(zip_path), size=len(FW_DATA))
    with (
        patch(f"{SYSTEM_INSTALL}.asyncio.sleep", AsyncMock()),
        patch(f"{MANAGER}.asyncio.sleep", AsyncMock()),
        patch(f"{SYSTEM_INSTALL}.async_firmware_info", AsyncMock(return_value=FW_INFO)),
        patch(f"{SYSTEM_INSTALL}.async_archive_index", AsyncMock(return_value=[FW_INFO])),
        patch(f"{SYSTEM_INSTALL}.async_download_firmware", AsyncMock(return_value=firmware)),
    ):
        yield


def _setup(hass: HomeAssistant, key: AdbKey, display: FakeDisplay) -> tuple[SystemInstaller, list[tuple[str, str]]]:
    events: list[tuple[str, str]] = []
    adb = AdbManager(hass, "192.168.1.50", key)
    installer = SystemInstaller(hass, adb, lambda step, data: events.append((step, data["status"])))
    return installer, events


async def test_gen2_install_with_owner(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Push, arm, trigger, swap, root install, reboot, owner confirmed."""
    display = FakeDisplay(GEN2)
    display.route_after = GEN2.replace("app=", "app=package:/data/app/x").replace("owner=0", "owner=1")
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        route = await installer.async_route()
        result = await installer.async_install(route, APK, device_owner=True)
    assert result.method == "gen2"
    assert result.device_owner
    assert set(display.pushed) == {system.PAYLOAD_APK, system.PAYLOAD_ZIP, system.OFFICIAL_ZIP, system.WATCHER_SH}
    assert display.pushed[system.OFFICIAL_ZIP] == FW_DATA
    with zipfile.ZipFile(io.BytesIO(display.pushed[system.PAYLOAD_ZIP])) as zf:
        script = zf.read("META-INF/com/google/android/updater-script").decode()
    assert "ShellyDeviceAdminReceiver" in script
    # the payload trusts the key of Home Assistant so no prompt waits on the screen after the reboot
    assert adb_key.public.split()[0] in script
    # the watcher is proven before the trigger and the trigger is never cleared after a swap
    order = [c for c in display.commands if c in (system.START_WATCHER, system.TRIGGER, system.DISARM)]
    assert order == [system.START_WATCHER, system.TRIGGER]
    assert display.rebooted
    assert system.CLEANUP in display.commands
    statuses = dict(events)
    for step in ("route_check", "firmware", "push", "arm", "swap", "root_install", "reboot", "wait_boot", "owner"):
        assert statuses[step] == "done", step


async def test_gen2_old_app_skips_owner(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """An app version without the admin receiver is installed as root, without the owner swap."""
    display = FakeDisplay(GEN2)
    display.payload_log = "payload uid: uid=0\npm install rc=0\npayload done\n"
    display.route_after = GEN2.replace("app=", "app=package:/data/app/x")
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), OLD_APK, device_owner=True)
    assert not result.device_owner
    with zipfile.ZipFile(io.BytesIO(display.pushed[system.PAYLOAD_ZIP])) as zf:
        assert "device owner files ready" not in zf.read("META-INF/com/google/android/updater-script").decode()
    assert ("owner", "failed") in events


@pytest.mark.parametrize(
    ("stock_log", "key"),
    [("", "swap_missed"), ("Verification result: 1", "swap_verified_not_swapped")],
)
async def test_gen2_swap_missed(hass: HomeAssistant, adb_key: AdbKey, stock_log: str, key: str) -> None:
    """No swap in time: both zips are removed and the trigger cleared; nothing reboots."""
    display = FakeDisplay(GEN2)
    display.swap = False
    display.stock_log = stock_log
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.SWAP_TIMEOUT", 0):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == key
    assert system.DISARM in display.commands
    # a clean disarm also removes the app and the watcher
    assert display.commands.index(system.CLEANUP) > display.commands.index(system.DISARM)
    assert not display.rebooted


@pytest.mark.parametrize(
    ("running", "out", "hook", "error"),
    [
        ("", "", None, "the watcher did not come up"),
        ("", "watcher.sh: not found", None, "the watcher did not come up: watcher.sh: not found"),
        ("4321", "", None, "the watcher runs but did not see the arm marker"),
        # a lost connection only loses the hint, the disarm still runs
        ("", "", system.WATCHER_RUNNING, "the watcher did not come up"),
    ],
)
async def test_gen2_watcher_fails(
    hass: HomeAssistant, adb_key: AdbKey, running: str, out: str, hook: str | None, error: str
) -> None:
    """A watcher that never arms means no trigger at all, and the step says why."""
    display = FakeDisplay(GEN2)
    display.watcher_ok = False
    display.answers[system.WATCHER_RUNNING] = running
    display.answers[system.READ_WATCHER_OUT] = out
    if hook:
        display.hooks[hook] = _fail
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.ARM_TIMEOUT", 0):
        details: list[dict[str, Any]] = []
        installer = SystemInstaller(
            hass, AdbManager(hass, "192.168.1.50", adb_key), lambda step, data: details.append({"step": step, **data})
        )
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "watcher_failed"
    assert {"step": "arm", "status": "failed", "error": error} in details
    assert system.TRIGGER not in display.commands
    assert system.DISARM in display.commands


async def test_gen2_cancelled_while_armed(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A cancelled run still clears the trigger and both zips."""
    display = FakeDisplay(GEN2)
    display.swap = False

    def cancel() -> None:
        raise asyncio.CancelledError

    display.hooks[system.TRIGGER] = cancel
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(asyncio.CancelledError):
            await installer.async_install(await installer.async_route(), APK)
    assert system.DISARM in display.commands
    assert not display.rebooted


@pytest.mark.parametrize(("stock_log", "key"), [("Refusing to install", "stock_refused"), ("", "payload_unconfirmed")])
async def test_gen2_payload_not_root(hass: HomeAssistant, adb_key: AdbKey, stock_log: str, key: str) -> None:
    """A swap without a root payload: refused by the stock updater, or unknown (never reboot)."""
    display = FakeDisplay(GEN2)
    display.payload_log = "nothing"
    display.stock_log = stock_log
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.ROOT_TIMEOUT", 0):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == key
    assert not display.rebooted
    assert system.DISARM not in display.commands


async def test_gen2_lost_while_rooted(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A connection lost after the swap tells the user to keep the display on, and never disarms."""
    display = FakeDisplay(GEN2)
    display.payload_log = "payload uid: uid=0\n"

    def lost() -> None:
        if display.swapped:
            raise ConnectionResetError

    display.hooks[system.READ_PAYLOAD] = lost
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "payload_running"
    assert system.DISARM not in display.commands
    assert not display.rebooted


async def test_gen2_pm_install_failed(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """pm install failing as root stops before the reboot."""
    display = FakeDisplay(GEN2)
    display.payload_log = "payload uid: uid=0\npm install rc=1\npayload done\n"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "payload_install_failed"
    assert not display.rebooted


@pytest.mark.parametrize(
    ("installed", "allow", "key"),
    [
        ("2.8.2-x", False, "firmware_newer"),
        ("2.9.0-x", True, "firmware_older"),
        ("", True, "firmware_unknown"),
    ],
)
async def test_gen2_firmware_versions(
    hass: HomeAssistant, adb_key: AdbKey, installed: str, allow: bool, key: str
) -> None:
    """A lost race must not downgrade, and only updates when that was allowed."""
    display = FakeDisplay(GEN2.replace("stock_version=2.8.5-b566114e7", f"stock_version={installed}"))
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK, allow_firmware_update=allow)
    assert err.value.translation_key == key
    assert not display.pushed


async def test_gen2_pinned_firmware(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A pinned archive version is resolved from the index and installed."""
    display = FakeDisplay(GEN2)
    display.route_after = GEN2.replace("app=", "app=package:/data/app/x")
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        await installer.async_install(route, APK, firmware_version="2.8.5")
    assert display.pushed[system.OFFICIAL_ZIP] == FW_DATA


async def test_gen2_pinned_firmware_unknown(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A version that is not in the archive is refused before anything is pushed."""
    display = FakeDisplay(GEN2)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        with pytest.raises(AdbError) as err:
            await installer.async_install(route, APK, firmware_version="9.9.9")
    assert err.value.translation_key == "firmware_unavailable"
    assert not display.pushed


@pytest.mark.parametrize(
    ("swapped", "payload_log", "key"),
    [
        (False, "", "stock_update_busy"),
        (True, "payload uid: uid=0\n", "payload_running"),
        (True, "payload uid: uid=0\npayload done\n", "payload_running"),
        (False, "payload uid: uid=0\npayload done\n", "stock_update_busy"),
    ],
)
async def test_gen2_stock_busy(hass: HomeAssistant, adb_key: AdbKey, swapped: bool, payload_log: str, key: str) -> None:
    """An update check that still runs: an earlier run of ours says wait, anything else busy."""
    display = FakeDisplay(GEN2)
    display.stock_script = "999"
    display.swapped = swapped
    display.payload_log = payload_log
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == key
    assert not display.pushed


async def test_gen2_cancel_after_swap_waits(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A cancel after the swap lets the payload finish and never reboots or disarms."""
    display = FakeDisplay(GEN2)
    outer: list[asyncio.Task[Any]] = []

    def cancel_once() -> None:
        if display.swapped and outer and not outer[0].cancelling():
            outer[0].cancel()

    display.hooks[system.READ_PAYLOAD] = cancel_once
    # the cancel lands while the race still runs
    display.slow = True
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        route = await installer.async_route()
        task = asyncio.ensure_future(installer.async_install(route, APK))
        outer.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert ("root_install", "done") in events
    assert system.CLEANUP in display.commands
    assert system.DISARM not in display.commands
    assert not display.rebooted


async def test_gen2_push_failed_cleans_up(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A push that fails before the trigger removes what was pushed."""
    display = FakeDisplay(GEN2)

    def fail() -> None:
        raise ConnectionResetError

    display.push_hooks[system.OFFICIAL_ZIP] = fail
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError):
            await installer.async_install(await installer.async_route(), APK)
    assert system.CLEANUP in display.commands
    assert system.TRIGGER not in display.commands
    assert system.DISARM not in display.commands


async def test_one_run_per_display(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A second system install of the same display is refused."""
    display = FakeDisplay(GEN2)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        system_install._RUNNING.add("192.168.1.50")
        try:
            with pytest.raises(AdbError) as err:
                await installer.async_install(route, APK)
        finally:
            system_install._RUNNING.discard("192.168.1.50")
    assert err.value.translation_key == "system_install_running"
    assert not display.pushed


async def test_restore_owner(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """The restore payload runs the same race and reboots; a remaining owner is an error."""
    display = FakeDisplay(GEN2.replace("owner=0", "owner=1"))
    display.payload_log = "payload uid: uid=0\nrestored /data/system/device_owner_2.xml\npayload done\n"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        with pytest.raises(AdbError) as err:
            await installer.async_restore_owner(route)
    assert err.value.translation_key == "owner_restore_failed"
    with zipfile.ZipFile(io.BytesIO(display.pushed[system.PAYLOAD_ZIP])) as zf:
        assert ".sestock" in zf.read("META-INF/com/google/android/updater-script").decode()
    assert system.PAYLOAD_APK not in display.pushed
    assert display.rebooted


async def test_gen1_install(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """adb root, the APK into /system/priv-app, reboot."""
    display = FakeDisplay(GEN1)
    display.route_after = GEN1 + "priv_app=/system/priv-app/ShellyElevateV2\n"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK)
    assert result.method == "gen1"
    assert display.rooted
    assert display.pushed == {system.PRIV_APK: APK}
    assert display.rebooted
    assert any("chcon u:object_r:system_file:s0" in c for c in display.commands)
    # the key of Home Assistant is trusted for good while adbd runs as root
    assert any(adb_key.public.split()[0] in c and "adb_keys" in c for c in display.commands)
    statuses = dict(events)
    for step in ("adb_root", "priv_app_prepare", "push", "priv_app", "adb_key_root", "reboot", "wait_boot"):
        assert statuses[step] == "done", step


async def test_gen1_push_failed(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A failed push leaves no half written app in /system and remounts it read-only."""
    display = FakeDisplay(GEN1)

    def fail() -> None:
        raise ConnectionResetError

    display.push_hooks[system.PRIV_APK] = fail
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError):
            await installer.async_install(await installer.async_route(), APK)
    assert system.GEN1_UNDO_PUSH in display.commands
    assert not display.rebooted


async def test_gen1_root_refused(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """adbd that never comes back as root."""
    display = FakeDisplay(GEN1)

    async def root(**kwargs: Any) -> str:
        return "adbd cannot run as root in production builds\n"

    display.root = root  # type: ignore[method-assign]
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "adb_root_failed"
    assert not display.pushed


async def test_no_route(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Neither way works."""
    display = FakeDisplay("sdk=30\n")
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "system_install_unavailable"


def _fail() -> None:
    raise ConnectionResetError


def _installed(route: str) -> str:
    return route.replace("app=", "app=package:/data/app/x")


@pytest.mark.parametrize("cancel_as_error", [False, True])
async def test_gen2_cancel_during_cleanup(hass: HomeAssistant, adb_key: AdbKey, cancel_as_error: bool) -> None:
    """A cancel while armed stops the race; a second cancel during the cleanup still lets it finish."""
    display = FakeDisplay(GEN2)
    display.slow = True
    display.cancel_as_error = cancel_as_error
    display.swap = False
    outer: list[asyncio.Task[Any]] = []
    display.hooks[system.TRIGGER] = lambda: outer[0].cancel()
    display.hooks[system.DISARM] = lambda: outer[0].cancel()
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        task = asyncio.ensure_future(installer.async_install(route, APK))
        outer.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task
    # the cleanup ran to its end after the second cancel
    assert display.commands.index(system.DISARM_CHECK) > display.commands.index(system.DISARM)
    assert system.CLEANUP in display.commands
    assert not display.rebooted
    assert "192.168.1.50" not in system_install._RUNNING


@pytest.mark.parametrize("home", ["", "cloud.shelly.stargate/.MainActivity"])
async def test_gen2_starts_stock_app(hass: HomeAssistant, adb_key: AdbKey, home: str) -> None:
    """A stock app that is not running is started (its home activity or the launcher) before the trigger."""
    display = FakeDisplay(GEN2)
    display.route_after = _installed(GEN2)
    display.answers[system.STOCK_HOME] = home
    display.answers[system.STOCK_RUNNING] = ""
    checks: list[str] = []

    def running() -> None:
        # it shows up on the second check after the start
        checks.append("check")
        if len(checks) == 3:
            display.answers.pop(system.STOCK_RUNNING)

    display.hooks[system.STOCK_RUNNING] = running
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        await installer.async_install(await installer.async_route(), APK)
    started = [c for c in display.commands if c.startswith(("am start", "monkey"))]
    if home:
        assert started == [f"am start -n {home}"]
    else:
        assert started[0].startswith("monkey -p cloud.shelly.stargate")
    assert display.commands.index(started[0]) < display.commands.index(system.TRIGGER)
    assert ("stock_running", "done") in events


async def test_gen2_stock_app_does_not_start(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A stock app that never runs cannot check the zip: the display is cleaned up and nothing triggered."""
    display = FakeDisplay(GEN2)
    display.answers[system.STOCK_RUNNING] = ""
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.STOCK_START_TIMEOUT", 0):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "stock_not_running"
    assert err.value.translation_key in system_install.SAFE_FALLBACK
    assert ("stock_running", "failed") in events
    assert system.TRIGGER not in display.commands
    assert system.DISARM in display.commands
    assert system.CLEANUP in display.commands


@pytest.mark.parametrize(
    ("after", "key", "clean"),
    [
        # the new session finds the display clean: the original error stands
        ("clean", "adb_command_failed", True),
        ("refused", "swap_unknown", False),
        ("swapped", "payload_unconfirmed", False),
        # the watcher moved payload.zip but died before it wrote SWAPPED
        ("moved", "payload_unconfirmed", False),
        ("broken", "swap_unknown", False),
        ("zip_left", "swap_unknown", False),
    ],
)
async def test_gen2_lost_while_armed(
    hass: HomeAssistant, adb_key: AdbKey, caplog: pytest.LogCaptureFixture, after: str, key: str, clean: bool
) -> None:
    """A connection lost after the push is cleaned up in a new session; only a clean display counts as clean."""
    display = FakeDisplay(GEN2)

    def lost() -> None:
        if after == "refused":
            display.refuse = True
        elif after == "swapped":
            display.swapped = True
        elif after == "moved":
            display.answers[system.PAYLOAD_PRESENT] = "no"
        elif after == "broken":
            display.hooks[system.STOP_WATCHER] = _fail
        elif after == "zip_left":
            display.answers[system.DISARM_CHECK] = system.OFFICIAL_ZIP
        raise ConnectionResetError

    display.hooks[system.START_WATCHER] = lost
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == key
    assert system.TRIGGER not in display.commands
    assert (system.CLEANUP in display.commands) is clean
    assert ("Could not confirm" in caplog.text) is not clean
    assert not display.rebooted


async def test_gen2_swap_state_lost(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """No swap and a display that cannot be confirmed clean: unknown, never rebooted."""
    display = FakeDisplay(GEN2)
    display.swap = False
    display.answers[system.DISARM_CHECK] = system.OFFICIAL_ZIP
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.SWAP_TIMEOUT", 0):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "swap_unknown"
    assert ("swap", "failed") in events
    assert not display.rebooted


async def test_gen2_payload_timeout(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A root payload that does not finish in time is left alone: no reboot."""
    display = FakeDisplay(GEN2)
    display.payload_log = "payload uid: uid=0\ninstalling app\n"
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.PAYLOAD_TIMEOUT", 0):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "payload_timeout"
    assert ("root_install", "failed") in events
    assert not display.rebooted
    assert system.DISARM not in display.commands


async def test_gen2_reboot_drops_connection(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """adbd often drops the connection before it answers the reboot: that is no error."""
    display = FakeDisplay(GEN2)
    display.route_after = _installed(GEN2)
    display.reboot_drops = True
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK)
    assert result.method == "gen2"
    assert ("reboot", "done") in events


async def test_boot_timeout(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A display that does not come back after the reboot; the wait leaves time to allow the key again."""
    display = FakeDisplay(GEN2)
    wait = AsyncMock(return_value=False)
    with patch(f"{MANAGER}.create_device", return_value=display), patch.object(AdbManager, "async_wait_for_boot", wait):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "boot_timeout"
    assert ("wait_boot", "failed") in events
    assert wait.await_args.kwargs["auth_timeout"] == system_install.BOOT_AUTH_TIMEOUT


async def test_gen2_app_missing_after_reboot(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Android has no app after the reboot."""
    display = FakeDisplay(GEN2)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "system_install_missing"


@pytest.mark.parametrize(
    ("payload_log", "owner_dump"),
    [
        # the payload could not prepare the owner files: no owner check at all
        ("payload uid: uid=0\npm install rc=0\ndevice owner files ready: 0\npayload done\n", OWNER_DUMP),
        # prepared, but Android does not report the app as owner after the reboot
        ("payload uid: uid=0\npm install rc=0\ndevice owner files ready: 1\npayload done\n", ""),
    ],
)
async def test_gen2_owner_not_taken(hass: HomeAssistant, adb_key: AdbKey, payload_log: str, owner_dump: str) -> None:
    """The app is installed as root either way; the owner step only warns."""
    display = FakeDisplay(GEN2)
    display.route_after = _installed(GEN2)
    display.payload_log = payload_log
    display.owner_dump = owner_dump
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK, device_owner=True)
    assert result.method == "gen2"
    assert not result.device_owner
    assert ("owner", "failed") in events
    assert display.rebooted


async def test_gen2_firmware_download_failed(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A download that fails stops before anything is pushed."""
    display = FakeDisplay(GEN2)
    failed = AdbError(translation_domain="shellyelevateintegration", translation_key="firmware_download_failed")
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch(f"{SYSTEM_INSTALL}.async_download_firmware", AsyncMock(side_effect=failed)),
    ):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "firmware_download_failed"
    assert ("firmware", "failed") in events
    assert not display.pushed


async def test_gen2_downloaded_zip_too_old(hass: HomeAssistant, adb_key: AdbKey, tmp_path: Path) -> None:
    """The version in the downloaded zip is checked again; a zip that does not fit is deleted."""
    display = FakeDisplay(GEN2)
    zip_path = tmp_path / "old.zip"
    zip_path.write_bytes(FW_DATA)
    old = Firmware(version="2.8.2", manifest=None, path=str(zip_path), size=len(FW_DATA))
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch(f"{SYSTEM_INSTALL}.async_download_firmware", AsyncMock(return_value=old)),
    ):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "firmware_older"
    assert not zip_path.exists()
    assert not display.pushed


async def test_prepare_restore_needs_gen2(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Only the newer models have the firmware route that gives the owner role back."""
    display = FakeDisplay(GEN1)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_prepare_restore(await installer.async_route())
    assert err.value.translation_key == "system_install_unavailable"


async def test_restore_owner_only_unlocked(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """No stock copy to put back is a warning; the owner being gone afterwards is what counts."""
    display = FakeDisplay(GEN2.replace("owner=0", "owner=1"))
    display.payload_log = "payload uid: uid=0\nunlocked /data/system/device_owner_2.xml\npayload done\n"
    display.owner_dump = ""
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        await installer.async_restore_owner(await installer.async_route())
    assert ("restore_owner", "failed") in events
    assert display.rebooted


@pytest.mark.parametrize("sticks", [True, False])
async def test_gen2_owner_without_active_admin(hass: HomeAssistant, adb_key: AdbKey, sticks: bool) -> None:
    """An owner without an active admin gets one dpm retry; still missing it only warns."""
    display = FakeDisplay(GEN2)
    display.route_after = _installed(GEN2)
    display.owner_dump = OWNER_ONLY_DUMP
    if sticks:
        display.hooks[system.SET_ACTIVE_ADMIN] = lambda: setattr(display, "owner_dump", OWNER_DUMP)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK, device_owner=True)
    assert display.commands.count(system.SET_ACTIVE_ADMIN) == 1
    # the owner role is what counts, like on stock
    assert result.device_owner
    assert (("owner", "done") in events) is sticks
    assert (("owner", "failed") in events) is not sticks


async def test_gen2_owner_retry_error_only_warns(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A dpm retry that fails on ADB does not fail the install."""
    display = FakeDisplay(GEN2)
    display.route_after = _installed(GEN2)
    display.owner_dump = OWNER_ONLY_DUMP

    def _drop() -> None:
        raise ConnectionResetError

    display.hooks[system.SET_ACTIVE_ADMIN] = _drop
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK, device_owner=True)
    assert result.device_owner
    assert ("owner", "failed") in events


async def test_restore_owner_admin_left(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """An active admin record left after the restore warns; only a remaining owner is an error."""
    display = FakeDisplay(GEN2.replace("owner=0", "owner=1"))
    display.payload_log = (
        "payload uid: uid=0\nrestored /data/system/device_owner_2.xml\n"
        f"warn: {system.ADMIN_REMOVE_FAILED} of me.rapierxbox.shellyelevatev2\npayload done\n"
    )
    display.owner_dump = ADMIN_ONLY_DUMP
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        await installer.async_restore_owner(await installer.async_route())
    assert events.count(("restore_owner", "failed")) == 2
    assert display.rebooted


async def test_restore_owner_clean(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Stock copies back and the admin record gone: no warning."""
    display = FakeDisplay(GEN2.replace("owner=0", "owner=1"))
    display.payload_log = (
        "payload uid: uid=0\nrestored /data/system/device_owner_2.xml\n"
        "removed the active admin record of me.rapierxbox.shellyelevatev2\npayload done\n"
    )
    display.owner_dump = ""
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        await installer.async_restore_owner(await installer.async_route())
    assert ("restore_owner", "failed") not in events
    assert display.rebooted


async def test_gen1_not_writable(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """/system that stays read-only even as root."""
    display = FakeDisplay(GEN1)
    display.answers[system.GEN1_PREPARE] = "Error: /system is not writable even as root"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "system_not_writable"
    assert ("priv_app_prepare", "failed") in events
    assert not display.pushed


async def test_gen1_not_labelled(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """An app in /system that cannot be labelled would not start: no reboot."""
    display = FakeDisplay(GEN1)
    display.answers["chcon u:object_r:system_file:s0 /system/priv-app"] = "Error: the app could not be labelled"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "system_not_writable"
    assert not display.rebooted


async def test_gen1_missing_after_reboot(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Android did not pick the app up from /system."""
    display = FakeDisplay(GEN1)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "system_install_missing"


async def test_gen1_key_not_written(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A key that cannot be written does not fail the install."""
    display = FakeDisplay(GEN1)
    display.route_after = GEN1 + "priv_app=/system/priv-app/ShellyElevateV2\n"
    display.hooks["/data/misc/adb/adb_keys"] = _fail
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK)
    assert result.method == "gen1"
    assert ("adb_key_root", "failed") in events
    assert display.rebooted


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_gen1_cancelled_while_pushing(hass: HomeAssistant, adb_key: AdbKey, cleanup_fails: bool) -> None:
    """A cancel during the push still removes the half written app and makes /system read-only again.

    A second cancel during that cleanup lets it finish too, also when it fails.
    """
    display = FakeDisplay(GEN1)
    outer: list[asyncio.Task[Any]] = []

    def cancel_again() -> None:
        outer[0].cancel()
        if cleanup_fails:
            raise ConnectionResetError

    display.hooks[system.GEN1_UNDO_PUSH] = cancel_again

    async def stall() -> None:
        outer[0].cancel()
        await asyncio.Event().wait()

    display.push_hooks[system.PRIV_APK] = stall
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        task = asyncio.ensure_future(installer.async_install(route, APK))
        outer.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert system.GEN1_UNDO_PUSH in display.commands
    assert not display.rebooted
    assert "192.168.1.50" not in system_install._RUNNING


async def test_gen2_cancelled_while_pushing(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A cancel during the push removes what was pushed; nothing was triggered."""
    display = FakeDisplay(GEN2)
    outer: list[asyncio.Task[Any]] = []

    async def stall() -> None:
        outer[0].cancel()
        await asyncio.Event().wait()

    display.push_hooks[system.OFFICIAL_ZIP] = stall
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        route = await installer.async_route()
        task = asyncio.ensure_future(installer.async_install(route, APK))
        outer.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert system.CLEANUP in display.commands
    assert system.TRIGGER not in display.commands
    assert system.DISARM not in display.commands
