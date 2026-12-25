"""The gen2 mali gpu page cache root (adb/system.py, system_install.py).

Ported from tools/install.py of the app repository. The exploit itself is UNTESTED ON HARDWARE; these
tests mock the adb device, like test_system_forge.py, and cover the payload, the route gate, the
delivery and the route preference (mali before forge before the watcher race).
"""

from __future__ import annotations

import base64
from collections.abc import Generator
import io
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
import zipfile

from homeassistant.core import HomeAssistant
import pytest

from custom_components.shellyelevateintegration.adb import system
from custom_components.shellyelevateintegration.adb.keys import AdbKey, generate_key
from custom_components.shellyelevateintegration.adb.manager import AdbError, AdbManager
from custom_components.shellyelevateintegration.adb.system_install import SystemInstaller

MANAGER = "custom_components.shellyelevateintegration.adb.manager"
SYSTEM_INSTALL = "custom_components.shellyelevateintegration.adb.system_install"
HELPER = b"\x7fELFmali"

# a modern Rockchip gen2 display: refuses adb root, has the stock update script, is permissive and
# exposes /dev/mali0 to the shell (mali=1). flash_img is also there, so it is forge-capable too: the
# installer must still prefer the mali path.
GEN2_MALI = (
    "sdk=30\ndebuggable=0\nshell_uid=2000\ngen2_script=/system/bin/check_stargate_update.sh\n"
    "stock=package:/system/priv-app/Stargate/Stargate.apk\nstock_disabled=0\nstock_version=2.8.7-ab12\n"
    "display_id=20261201-010101/2.8.7-ab12\napp=\npriv_app=\nowner=0\n"
    "selinux=Permissive\nmali=1\nflash_img=/vendor/bin/flash_img.sh\nflash_img_if=1\nflash_img_service=1\n"
)
# the same display without /dev/mali0: the mali path is off, the forge path is still on
GEN2_NO_MALI = GEN2_MALI.replace("mali=1", "mali=")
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


class FakeMaliDisplay:
    """adbd of a display whose gpu page cache helper roots and runs the payload on the trigger."""

    def __init__(self, route: str) -> None:
        """Initialize."""
        self.route = route
        self.route_after = route.replace("app=", "app=package:/data/app/x").replace("owner=0", "owner=1")
        self.commands: list[str] = []
        self.pushed: dict[str, bytes] = {}
        self.payload_log = GOOD_LOG
        self.root_ok = True
        self.owner_dump = OWNER_DUMP
        self.rebooted = False
        self.drop_after_reboot = 1
        self.started = False

    async def connect(self, rsa_keys: list[Any], auth_timeout_s: float) -> None:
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
        if command == system.ROUTE_CHECK:
            return self.route_after if self.rebooted else self.route
        if "setsid" in command and system.MALI_BIN in command:
            self.started = True
            return ""
        answers = {
            system.READ_PAYLOAD: self.payload_log if (self.started and self.root_ok) else "",
            system.MALI_RUNNING: "",
            system.STOCK_SCRIPT_RUNNING: "",
            system.READ_MALI_OUT: "[-] JOB_SUBMIT: Operation not permitted",
            system.OWNER_CHECK: self.owner_dump,
            "id -u": "2000",
            "getprop sys.boot_completed": "1",
            "cat /proc/sys/kernel/random/boot_id": "boot-2" if self.rebooted else "boot-1",
        }
        return next((out for key, out in answers.items() if command == key or command.startswith(key)), "")


@pytest.fixture(scope="module")
def adb_key() -> AdbKey:
    """One RSA key for all tests (generating one is slow)."""
    return generate_key()


@pytest.fixture(autouse=True)
def fast() -> Generator[None]:
    """No real waiting, and a small stand-in for the bundled helper binary."""
    with (
        patch(f"{SYSTEM_INSTALL}.asyncio.sleep", AsyncMock()),
        patch(f"{MANAGER}.asyncio.sleep", AsyncMock()),
        patch(f"{SYSTEM_INSTALL}._mali_helper_bytes", return_value=HELPER),
    ):
        yield


def _setup(hass: HomeAssistant, key: AdbKey) -> tuple[SystemInstaller, list[tuple[str, str]]]:
    events: list[tuple[str, str]] = []
    adb = AdbManager(hass, "192.168.1.50", key)
    installer = SystemInstaller(hass, adb, lambda step, data: events.append((step, data["status"])))
    return installer, events


# ------------------------------------------------------------------ pure functions


def test_parse_route_mali() -> None:
    """The read-only gate: gen2, permissive, the stock script and /dev/mali0 read-writable by shell."""
    route = system.parse_route(GEN2_MALI)
    assert route.method == "gen2"
    assert route.mali_dev and route.mali
    data = route.as_dict()
    assert data["mali"] is True and data["mali_dev"] is True
    # no /dev/mali0 turns it off; the forge path stays on
    assert system.parse_route(GEN2_NO_MALI).mali is False
    assert system.parse_route(GEN2_NO_MALI).forge is True
    # not permissive turns it off
    assert system.parse_route(GEN2_MALI.replace("selinux=Permissive", "selinux=Enforcing")).mali is False
    # gen1 never roots this way
    gen1 = "sdk=24\ndebuggable=1\nshell_uid=2000\ngen2_script=\nselinux=Permissive\nmali=1\n"
    assert system.parse_route(gen1).mali is False


def test_mali_root_script_obfuscated_and_decodes() -> None:
    """The pushed script is a base64 layer whose body is the same root payload, with no VERSION line."""
    wrapped = system.mali_root_script("install", device_owner=True, adb_key="ssh-rsa AAAAkey user@host")
    assert wrapped.startswith("#!/system/bin/sh\n")
    assert "right to repair" in wrapped and "base64 -d" in wrapped
    blob = wrapped.split("<<'SE_OBFUSCATED_BLOB_END'\n", 1)[1].split("\nSE_OBFUSCATED_BLOB_END", 1)[0]
    plain = base64.b64decode(blob).decode()
    assert plain == system.payload_script("", "install", device_owner=True, adb_key="ssh-rsa AAAAkey user@host")
    assert 'pm install -r -g -d "/data/local/tmp/ShellyElevateV2.apk"' in plain
    assert "device owner files ready: 1" in plain
    assert "VERSION=" not in plain
    for marker in ("TMPDIR", "PKGNAME", "ADMINCOMP", "OWNERFILES", "STOCKRE", "PORTNUM", "VERSIONLINE", "ADBKEYLINE"):
        assert marker not in plain
    # the installer key is trusted so Home Assistant reconnects after the reboot
    assert "AAAAkey" in plain
    restore = system.mali_root_script("restore")
    rblob = restore.split("<<'SE_OBFUSCATED_BLOB_END'\n", 1)[1].split("\nSE_OBFUSCATED_BLOB_END", 1)[0]
    assert "pm install" not in base64.b64decode(rblob).decode()
    assert "chattr -i" in base64.b64decode(rblob).decode()


def test_mali_commands() -> None:
    """The helper runs detached and the cleanup clears the trigger it set."""
    start = system.mali_start_command(300)
    assert "setsid" in start and start.endswith("sleep 1") and "-w 300" in start
    assert system.STOCK_UPDATE_SCRIPT in start and system.MALI_SCRIPT in start
    assert "setprop cloud.shelly.update_arrived ''" in system.MALI_CLEANUP
    assert "se_mali_root" in system.STOP_MALI


# ------------------------------------------------------------------ the mali delivery


async def test_mali_install_success(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Push the helper and the payload, root, install, reboot, owner; no firmware and no forge."""
    display = FakeMaliDisplay(GEN2_MALI)
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, events = _setup(hass, adb_key)
        result = await installer.async_install(await installer.async_route(), APK, device_owner=True)
    assert result.method == "gen2" and result.device_owner
    assert set(display.pushed) == {system.PAYLOAD_APK, system.MALI_BIN, system.MALI_SCRIPT}
    assert display.pushed[system.MALI_BIN] == HELPER
    # the payload zip / firmware / forge are never used on this path
    assert system.OFFICIAL_ZIP not in display.pushed and system.PAYLOAD_ZIP not in display.pushed
    assert not any(step in ("firmware", "download", "probe") for step, _ in events)
    assert system.HIDE_STOCK not in display.commands and system.FORGE_SELFTEST_READ not in display.commands
    # the pushed script decodes to the root payload
    script = display.pushed[system.MALI_SCRIPT].decode()
    blob = script.split("<<'SE_OBFUSCATED_BLOB_END'\n", 1)[1].split("\nSE_OBFUSCATED_BLOB_END", 1)[0]
    assert "device owner files ready" in base64.b64decode(blob).decode()
    assert display.rebooted
    assert ("root_install", "done") in events


async def test_mali_preferred_over_forge(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """A display that is both mali and forge capable takes the mali path, never the forge."""
    display = FakeMaliDisplay(GEN2_MALI)
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch.object(SystemInstaller, "_forge", AsyncMock()) as forge,
    ):
        installer, _ = _setup(hass, adb_key)
        await installer.async_install(await installer.async_route(), APK)
    forge.assert_not_awaited()
    assert system.MALI_BIN in display.pushed


async def test_mali_missed_reports_and_clears(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """When root never lands nothing is installed, the trigger is cleared and the display is clean."""
    display = FakeMaliDisplay(GEN2_MALI)
    display.root_ok = False
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch(f"{SYSTEM_INSTALL}.MALI_ROOT_TIMEOUT", 0),
    ):
        installer, _ = _setup(hass, adb_key)
        with pytest.raises(AdbError) as err:
            await installer.async_install(await installer.async_route(), APK)
    assert err.value.translation_key == "mali_missed"
    assert system.MALI_CLEAR_TRIGGER in display.commands
    assert not display.rebooted


async def test_no_helper_falls_back_to_forge(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """Without the bundled helper the mali path is skipped and the forge path is used."""
    display = FakeMaliDisplay(GEN2_MALI)
    with (
        patch(f"{MANAGER}.create_device", return_value=display),
        patch(f"{SYSTEM_INSTALL}.mali_helper_available", return_value=False),
        patch.object(SystemInstaller, "_probe_forge", AsyncMock(return_value=True)),
        patch.object(SystemInstaller, "_forge", AsyncMock(return_value=GOOD_LOG)) as forge,
    ):
        installer, _ = _setup(hass, adb_key)
        result = await installer.async_install(await installer.async_route(), APK)
    forge.assert_awaited_once()
    assert result.method == "gen2"
    assert system.MALI_BIN not in display.pushed


async def test_restore_uses_mali_without_firmware(hass: HomeAssistant, adb_key: AdbKey) -> None:
    """The owner restore roots through the helper too, so it needs no firmware on patched builds."""
    display = FakeMaliDisplay(GEN2_MALI)
    display.payload_log = "payload uid: uid=0(root)\nrestored /data/system/device_owner_2.xml\npayload done\n"
    display.owner_dump = ""  # the restore removed the owner, so dumpsys reports none afterwards
    display.route_after = display.route
    with patch(f"{MANAGER}.create_device", return_value=display):
        installer, _ = _setup(hass, adb_key)
        route = await installer.async_route()
        assert await installer.async_prepare_restore(route) is None
        await installer.async_restore_owner(route)
    assert system.MALI_SCRIPT in display.pushed
    assert system.OFFICIAL_ZIP not in display.pushed
