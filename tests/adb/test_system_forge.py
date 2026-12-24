"""The new primary gen2 delivery: the verified local-root forge (adb/system.py, system_install.py).

PRIMITIVE 1 (the flash_img root dd) and PRIMITIVE 2 (root command exec via the forged signature
gates) are hardware-verified on X2i; these tests mock the adb device, like test_system_install.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
import io
import json
from pathlib import Path
import re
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

# a modern Rockchip gen2 display: refuses adb root, has the stock update script AND the forge
# preconditions (permissive selinux and the flash_img factory service).
GEN2_FORGE = (
    "sdk=30\ndebuggable=0\nshell_uid=2000\ngen2_script=/system/bin/check_stargate_update.sh\n"
    "stock=package:/system/priv-app/Stargate/Stargate.apk\nstock_disabled=0\nstock_version=2.8.5-b566114e7\n"
    "display_id=20261108-215335/2.8.5-b566114e7\napp=\npriv_app=\nowner=0\n"
    "selinux=Permissive\nflash_img=/vendor/bin/flash_img.sh\nflash_img_if=1\nflash_img_service=1\n"
)
# the same display but without the forge preconditions (an older model, or one not permissive)
GEN2_PLAIN = GEN2_FORGE.replace("selinux=Permissive", "selinux=Enforcing")
OWNER_DUMP = (
    "  Device Owner:\n    admin=ComponentInfo{me.rapierxbox.shellyelevatev2/x.ShellyDeviceAdminReceiver}\n"
    "  Enabled Device Admins (User 0):\n    me.rapierxbox.shellyelevatev2/.ShellyDeviceAdminReceiver:\n"
)
GOOD_LOG = "payload uid: uid=0(root)\npm install rc=0\ndevice owner files ready: 1\npayload done\n"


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


class FakeForgeDisplay:
    """adbd of a display that lets PRIMITIVE 1 land and runs the stock root updater on the trigger."""

    def __init__(self, route: str) -> None:
        """Initialize."""
        self.route = route
        self.route_after = route.replace("app=", "app=package:/data/app/x").replace("owner=0", "owner=1")
        self.commands: list[str] = []
        self.pushed: dict[str, bytes] = {}
        self.selftest_ok = True
        self.forge_ok = True
        self.payload_log = GOOD_LOG
        self.stock_log = ""
        self.owner_dump = OWNER_DUMP
        self.rebooted = False
        self.drop_after_reboot = 1
        self.hidden = False
        self.unhidden = False
        self.triggered = False
        self.forging = False
        self.token: str | None = None
        self.stock_script = ""
        self.refuse = False
        self.slow = False
        self.cancel_as_error = False
        self.hooks: dict[str, Callable[[], None]] = {}
        self.answers: dict[str, str] = {}

    async def connect(self, rsa_keys: list[Any], auth_timeout_s: float) -> None:
        if self.refuse:
            raise ConnectionRefusedError
        if self.rebooted and self.drop_after_reboot:
            self.drop_after_reboot -= 1
            raise ConnectionRefusedError

    async def close(self) -> None:
        pass

    async def root(self, **kwargs: Any) -> str:
        raise ConnectionResetError

    async def reboot(self, **kwargs: Any) -> None:
        self.rebooted = True

    async def push(self, source: io.BytesIO | str, path: str, **kwargs: Any) -> None:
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
        if "pm unhide" in command:
            self.unhidden = True
        if command == system.ROUTE_CHECK:
            return self.route_after if self.rebooted else self.route
        if command == system.FORGE_SELFTEST_READ:
            return self.token if (self.selftest_ok and self.token) else ""
        if command.startswith("printf %s") and system.FORGE_SELFTEST_SRC in command:
            match = re.search(r"printf %s (\S+)", command)
            self.token = match.group(1) if match else None
            return ""
        if command == system.HIDE_STOCK:
            self.hidden = True
            return ""
        if command == system.FORGE_TRIGGER:
            self.triggered = True
            return ""
        if command == system.START_FORGE:
            self.forging = True
            return ""
        answers = {
            system.STOCK_SCRIPT_RUNNING: self.stock_script,
            system.FORGE_RUNNING: "",
            system.READ_PAYLOAD: self.payload_log if (self.triggered and self.forge_ok) else "",
            system.STOCK_LOG: self.stock_log,
            system.OWNER_CHECK: self.owner_dump,
            system.FORGE_DISARM_CHECK: "",
            "cat /proc/sys/kernel/random/boot_id": "boot-2" if self.rebooted else "boot-1",
            "id -u": "2000",
            "getprop sys.boot_completed": "1",
        }
        return next((out for key, out in answers.items() if command == key or command.startswith(key)), "")


@pytest.fixture(scope="module")
def adb_key() -> AdbKey:
    """One RSA key for all tests (generating one is slow)."""
    return generate_key()


@pytest.fixture(autouse=True)
def fast(tmp_path: Path) -> Generator[None]:
    """No real waiting; the firmware "download" (only the race fallback needs it) is a temp zip."""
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


def _setup(
    hass: HomeAssistant, key: AdbKey, display: FakeForgeDisplay
) -> tuple[SystemInstaller, list[tuple[str, str]]]:
    events: list[tuple[str, str]] = []
    adb = AdbManager(hass, "192.168.1.50", key)
    installer = SystemInstaller(hass, adb, lambda step, data: events.append((step, data["status"])))
    return installer, events


# ------------------------------------------------------------------ pure functions


def test_parse_route_forge() -> None:
    """The read-only preconditions for the new primary path: permissive selinux and flash_img."""
    route = system.parse_route(GEN2_FORGE)
    assert route.method == "gen2"
    assert route.selinux_permissive and route.flash_img and route.forge
    data = route.as_dict()
    assert data["forge"] is True and data["selinux_permissive"] is True and data["flash_img"] is True
    # any precondition missing turns the new path off (falls back to the old watcher race)
    assert system.parse_route(GEN2_PLAIN).forge is False
    assert system.parse_route(GEN2_FORGE.replace("flash_img_service=1", "flash_img_service=0")).forge is False
    assert system.parse_route(GEN2_FORGE.replace("flash_img_if=1", "flash_img_if=0")).forge is False
    # gen1 never forges even if the props happened to look right
    gen1 = "sdk=24\ndebuggable=1\nshell_uid=2000\ngen2_script=\nstock=package:/x\nselinux=Permissive\n"
    assert system.parse_route(gen1).forge is False


def test_forge_manifest_space_formatted() -> None:
    """The manifest is space-formatted so the stock mksh does not brace-expand it, and names WallDisplayV2."""
    route = system.parse_route(GEN2_FORGE)
    raw = system.forge_manifest(route)
    assert raw.startswith("{ ") and raw.endswith(" }") and ", " in raw
    assert json.loads(raw) == {
        "name": "WallDisplayV2",
        "build_id": "20261108-215335/2.8.5-b566114e7",
        "version": "2.8.5-b566114e7",
    }
    # compact json (no spaces) is exactly what triggers the brace expansion, so it must not be that
    assert '"name":"WallDisplayV2"' not in raw


def test_forge_primitives() -> None:
    """PRIMITIVE 1 (root dd), the self-test and the detached forge loop."""
    assert system.flash_dd_command("/a", "/b") == (
        "setprop vendor.flash_if_path /a; setprop vendor.flash_of_path /b; setprop ctl.start flash_img"
    )
    setup = system.forge_selftest_setup("TOKEN")
    assert "printf %s TOKEN >" in setup and "chmod 666" in setup and setup.endswith("setprop ctl.start flash_img")
    loop = system.forge_loop_script().decode()
    assert "/cache/.update_verified" in loop and system.FORGE_ONE in loop
    # it stops once the payload is root and iterates a fixed number of times
    assert "uid=0" in loop and "/data/local/tmp/se_payload.log" in loop and "lt 12" in loop
    # the delivery drops the payload zip into the root-only ota dir, and cleanup/disarm unhide the app
    assert system.DELIVER_PAYLOAD.endswith("setprop ctl.start flash_img") and "/data/ota_package/update.zip" in (
        system.DELIVER_PAYLOAD
    )
    assert "pm unhide cloud.shelly.stargate" in system.FORGE_CLEANUP
    assert "pm unhide cloud.shelly.stargate" in system.FORGE_DISARM
    # the payload zip omits otacert so gate A passes trivially; the body is the same as the old method
    data = system.build_payload(system.forge_manifest(system.parse_route(GEN2_FORGE)), "install", device_owner=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert "META-INF/com/android/otacert" not in zf.namelist()
        assert "device owner files ready" in zf.read("META-INF/com/google/android/updater-script").decode()


# ------------------------------------------------------------------ probe + selection


async def test_probe_selftest_lands_and_cleans(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """The dd self-test writes a known token, reads it back as shell, then clears the props."""
    display = FakeForgeDisplay(GEN2_FORGE)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        ok = await installer._probe_forge()
    assert ok is True
    assert ("probe", "done") in events
    assert any(c.startswith("printf %s") and system.FORGE_SELFTEST_SRC in c for c in display.commands)
    assert system.FORGE_SELFTEST_READ in display.commands
    assert system.FORGE_SELFTEST_CLEAN in display.commands


async def test_probe_fails_falls_back_to_race(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A display whose dd self-test does not land uses the old watcher race (which needs firmware)."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.selftest_ok = False
    log = "payload uid: uid=0(root)\npm install rc=0\npayload done\n"
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch(f"{SYSTEM_INSTALL}.PROBE_TIMEOUT", 0),
        patch.object(SystemInstaller, "_race", AsyncMock(return_value=log)) as race,
        patch.object(SystemInstaller, "_forge", AsyncMock()) as forge,
    ):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK)
    assert result.method == "gen2"
    race.assert_awaited_once()
    forge.assert_not_awaited()
    assert ("probe", "failed") in events
    assert system.HIDE_STOCK not in display.commands


async def test_not_forge_capable_uses_race(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Without the read-only preconditions the probe is never run and the race is used."""
    display = FakeForgeDisplay(GEN2_PLAIN)
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch.object(SystemInstaller, "_race", AsyncMock(return_value="pm install rc=0\npayload done\n")),
        patch.object(SystemInstaller, "_forge", AsyncMock()) as forge,
    ):
        installer, events = _setup(hass, adb_key, display)
        await installer.async_install(await installer.async_route(), APK)
    forge.assert_not_awaited()
    assert not any(step == "probe" for step, _ in events)
    assert system.FORGE_SELFTEST_READ not in display.commands


# ------------------------------------------------------------------ the forge delivery


async def test_forge_install_success(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Probe, push, hide, deliver, trigger, forge, root install, reboot, owner; no firmware."""
    display = FakeForgeDisplay(GEN2_FORGE)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), APK, device_owner=True)
    assert result.method == "gen2"
    assert result.device_owner
    # no genuine firmware is needed on this path
    assert system.OFFICIAL_ZIP not in display.pushed
    assert not any(step == "firmware" for step, _ in events)
    assert set(display.pushed) == {system.PAYLOAD_APK, system.PAYLOAD_ZIP, system.FORGE_SH}
    # the stock app is hidden for the forge and shown again on the way out
    assert display.hidden and display.unhidden
    # the payload zip carries the space-formatted manifest and the reused root payload
    with zipfile.ZipFile(io.BytesIO(display.pushed[system.PAYLOAD_ZIP])) as zf:
        manifest = zf.read("manifest.json").decode()
        script = zf.read("META-INF/com/google/android/updater-script").decode()
    assert manifest.startswith("{ ") and '"name": "WallDisplayV2"' in manifest
    assert "ShellyDeviceAdminReceiver" in script
    assert adb_key.public.split()[0] in script
    # the forge is driven: hide, then the trigger, then the detached loop, and cleanup unhides
    order = [c for c in display.commands if c in (system.HIDE_STOCK, system.FORGE_TRIGGER, system.START_FORGE)]
    assert order == [system.HIDE_STOCK, system.START_FORGE, system.FORGE_TRIGGER]
    assert display.rebooted
    statuses = dict(events)
    for step in ("route_check", "probe", "push", "arm", "swap", "root_install", "reboot", "wait_boot", "owner"):
        assert statuses[step] == "done", step


async def test_forge_old_app_skips_owner(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """An app without the admin receiver is installed as root over the forge, without the owner swap."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.payload_log = "payload uid: uid=0(root)\npm install rc=0\npayload done\n"
    display.route_after = GEN2_FORGE.replace("app=", "app=package:/data/app/x")
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key, display)
        result = await installer.async_install(await installer.async_route(), OLD_APK, device_owner=True)
    assert not result.device_owner
    with zipfile.ZipFile(io.BytesIO(display.pushed[system.PAYLOAD_ZIP])) as zf:
        assert "device owner files ready" not in zf.read("META-INF/com/google/android/updater-script").decode()
    assert ("owner", "failed") in events
    assert display.unhidden


async def test_forge_missed_unhides_and_falls_back(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """No root in time: the stock app is shown again, nothing is installed, and it is a safe fallback."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.forge_ok = False
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.FORGE_TIMEOUT", 0):
        installer, events = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "forge_missed"
    assert err.value.translation_key in system_install.SAFE_FALLBACK
    assert display.hidden and display.unhidden
    assert ("swap", "failed") in events
    assert not display.rebooted


async def test_forge_stock_refused(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """The stock updater refusing our zip is reported and the stock app is shown again."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.forge_ok = False
    display.stock_log = "Refusing to install"
    with patch(f"{MANAGER}.create_device", return_value=display), patch(f"{SYSTEM_INSTALL}.FORGE_TIMEOUT", 0):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "stock_refused"
    assert display.unhidden
    assert not display.rebooted


async def test_forge_pm_install_failed(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """pm install failing as root stops before the reboot, and the stock app is shown again."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.payload_log = "payload uid: uid=0(root)\npm install rc=1\npayload done\n"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "payload_install_failed"
    assert display.unhidden
    assert not display.rebooted


async def test_forge_earlier_run_still_rooting(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """An earlier forge of ours still installing as root makes the next run wait, and pushes nothing."""
    display = FakeForgeDisplay(GEN2_FORGE)
    display.stock_script = "999"
    display.answers[system.READ_PAYLOAD] = "payload uid: uid=0(root)\n"
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key, display)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "payload_running"
    assert not display.pushed
