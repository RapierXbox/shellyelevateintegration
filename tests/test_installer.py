"""Installer: install and provision a display over ADB, then add it."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.shellyelevateintegration.adb.baseline import async_get_baseline_store
from custom_components.shellyelevateintegration.adb.manager import AdbError
from custom_components.shellyelevateintegration.adb.steps import HIDE_STOCK_BAR_COMMAND, Platform
from custom_components.shellyelevateintegration.adb.system import Route, parse_route
from custom_components.shellyelevateintegration.api import (
    ShellyElevateIntegrationAuthError,
    ShellyElevateIntegrationCertificateError,
    ShellyElevateIntegrationConnectionError,
)
from custom_components.shellyelevateintegration.const import (
    CONF_FEATURES_AUTO_HANDLED,
    CONF_FINGERPRINT,
    CONF_TOKEN,
    DOMAIN,
)
from custom_components.shellyelevateintegration.installer import (
    ProvisionOptions,
    UpgradeOptions,
    async_firmware_options,
    async_provision,
    async_upgrade,
    async_upgrade_check,
    default_dashboard_url,
)
from custom_components.shellyelevateintegration.settings.profiles import async_get_profile_manager

from .common import FakeDisplay
from .conftest import RELEASES
from .const import DEVICE_ID, FINGERPRINT, HOST, LEGACY_DEVICE_ID, OTHER_FINGERPRINT, TOKEN

INSTALLER = "custom_components.shellyelevateintegration.installer"


@pytest.fixture
def adb() -> Generator[MagicMock]:
    """ADB of a fresh display."""
    manager = MagicMock()
    manager.async_shell = AsyncMock(return_value="")
    manager.async_setup_adb = AsyncMock(return_value=Platform(sdk=27, serial="SER1", model="SAWD", root=True))
    manager.async_baseline = AsyncMock(return_value={"screen_brightness": "180"})
    manager.async_install_app = AsyncMock(return_value=RELEASES[1])
    manager.async_run_steps = AsyncMock(return_value={})
    manager.async_provision = AsyncMock(return_value=FINGERPRINT)
    with patch(f"{INSTALLER}.async_create_adb_manager", AsyncMock(return_value=manager)):
        yield manager


@pytest.fixture
def probe(display: FakeDisplay) -> Generator[AsyncMock]:
    """The app answering once it started."""
    mock = AsyncMock(side_effect=lambda *args, **kwargs: display.hello())
    with patch(f"{INSTALLER}.async_probe", mock):
        yield mock


def _recorder() -> tuple[list[tuple[str, dict[str, Any]]], Any]:
    events: list[tuple[str, dict[str, Any]]] = []
    return events, lambda step, data: events.append((step, data))


def _status(events: list[tuple[str, dict[str, Any]]], step: str) -> str:
    return [data["status"] for name, data in events if name == step][-1]


async def test_provision_new_display(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock
) -> None:
    """Install, hand over a token over ADB, replace it over TLS and add the display."""
    manager = await async_get_profile_manager(hass)
    await manager.async_save_profile("Quiet", {"mediaEnabled": False, "screenSaverDelay": 60}, profile_id="quiet")
    # the app took the profile over ADB
    display.settings |= {"mediaEnabled": False, "bleScannerEnabled": False}
    events, progress = _recorder()
    result = await async_provision(
        hass,
        ProvisionOptions(host=HOST, profile_id="quiet", dashboard_url="http://ha:8123/", disable_stock=True),
        progress,
    )
    await hass.async_block_till_done()
    assert result["display_id"] == DEVICE_ID
    assert result["legacy"] is False
    assert result["device_id"] is not None
    entry = hass.config_entries.async_get_entry(result["entry_id"])
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_TOKEN] == f"{TOKEN}-rotated"  # never the one that crossed ADB
    assert entry.data[CONF_FINGERPRINT] == FINGERPRINT
    # the profile decided media: only the Bluetooth proxy was turned on by the first setup
    assert display.writes == [{"bleScannerEnabled": True}]
    assert CONF_FEATURES_AUTO_HANDLED not in entry.data
    settings = adb.async_provision.await_args.args[3]
    assert settings == {
        "mediaEnabled": False,
        "screenSaverDelay": 60,
        "webviewUrl": "http://ha:8123/",
        "adbWifiEnabled": True,
    }
    adb.async_install_app.assert_awaited_once()
    assert adb.async_install_app.await_args.kwargs == {"progress": progress, "disable_stock": True, "sdk": 27}
    assert (await async_get_baseline_store(hass)).get("SER1") == {"screen_brightness": "180"}
    for step in ("adb_connect", "wait_app", "provision", "config_entry"):
        assert _status(events, step) == "done", step


async def test_provision_profile_files(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock
) -> None:
    """A profile file goes over TLS once the app is paired, never as a bare name over ADB."""
    manager = await async_get_profile_manager(hass)
    key = "voiceThinkingSoundFile"
    await manager.async_save_profile(
        "Voice", {"voiceThinkingSound": True}, profile_id="voice", files={key: ("hmm.mp3", b"ID3")}
    )
    display.command_errors["settings.file"] = ShellyElevateIntegrationConnectionError("gone")
    _events, progress = _recorder()
    # a failed upload does not fail the install
    await async_provision(hass, ProvisionOptions(host=HOST, profile_id="voice"), progress)
    await hass.async_block_till_done()
    settings = adb.async_provision.await_args.args[3]
    assert settings["voiceThinkingSound"] is True
    assert key not in settings
    assert ("settings.file", {"key": key, "name": "hmm.mp3", "data_b64": "SUQz"}) in display.commands


async def test_provision_existing_display(
    hass: HomeAssistant, init_integration: MockConfigEntry, display: FakeDisplay, adb: MagicMock, probe: AsyncMock
) -> None:
    """A display that was added already gets the new token; nothing is installed without asking."""
    await (await async_get_baseline_store(hass)).async_capture("SER1", {"screen_brightness": "1"})
    events, progress = _recorder()
    result = await async_provision(hass, ProvisionOptions(host=HOST, install_app=False), progress)
    await hass.async_block_till_done()
    assert result["entry_id"] == init_integration.entry_id
    assert events[-1] == ("config_entry", {"status": "done", "entry_id": init_integration.entry_id, "updated": True})
    adb.async_install_app.assert_not_awaited()
    adb.async_run_steps.assert_awaited_once()
    adb.async_baseline.assert_not_awaited()


async def test_provision_legacy_app(hass: HomeAssistant, legacy_display: FakeDisplay, adb: MagicMock) -> None:
    """A display that still runs the legacy app gets its settings over HTTP."""
    adb.async_setup_adb.return_value = Platform(sdk=27, serial=None, model=None, root=False)
    with patch(f"{INSTALLER}.async_probe", AsyncMock(return_value=legacy_display.hello())):
        result = await async_provision(hass, ProvisionOptions(host=HOST, version=RELEASES[0].version), lambda *_: None)
    await hass.async_block_till_done()
    assert result["legacy"] is True
    assert result["display_id"] == LEGACY_DEVICE_ID
    assert legacy_display.writes == [{"adbWifiEnabled": True}]
    adb.async_provision.assert_not_awaited()


async def test_adb_not_reachable(hass: HomeAssistant, adb: MagicMock) -> None:
    """Without ADB nothing happens."""
    adb.async_shell.side_effect = AdbError("refused")
    events, progress = _recorder()
    with pytest.raises(AdbError):
        await async_provision(hass, ProvisionOptions(host=HOST), progress)
    assert _status(events, "adb_connect") == "failed"


async def test_stock_values_unreadable(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock
) -> None:
    """Missing stock values do not stop the install."""
    adb.async_baseline.side_effect = AdbError("timeout")
    await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)
    await hass.async_block_till_done()
    assert (await async_get_baseline_store(hass)).get("SER1") is None


@pytest.mark.parametrize(
    ("options", "key"), [({"version": "0.0.1"}, "version_not_found"), ({"channel": "stable"}, "no_release")]
)
async def test_no_release(hass: HomeAssistant, adb: MagicMock, options: dict[str, Any], key: str) -> None:
    """The release to install must exist."""
    hass.data["shellyelevateintegration_release_cache"]["releases"] = [RELEASES[0]]
    with pytest.raises(HomeAssistantError) as err:
        await async_provision(hass, ProvisionOptions(host=HOST, **options), lambda *_: None)
    assert err.value.translation_key == key


async def test_app_starts_slowly(hass: HomeAssistant, display: FakeDisplay, adb: MagicMock) -> None:
    """The app is probed until it answers, or until the timeout."""
    probe = AsyncMock(side_effect=[ShellyElevateIntegrationConnectionError("starting"), display.hello()])
    with patch(f"{INSTALLER}.async_probe", probe), patch(f"{INSTALLER}.asyncio.sleep", AsyncMock()):
        await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)
    await hass.async_block_till_done()
    assert probe.await_count == 2

    probe = AsyncMock(side_effect=ShellyElevateIntegrationConnectionError("never"))
    with (
        patch(f"{INSTALLER}.async_probe", probe),
        patch(f"{INSTALLER}.asyncio.sleep", AsyncMock()),
        patch(f"{INSTALLER}.APP_START_TIMEOUT", -1),
        pytest.raises(ShellyElevateIntegrationConnectionError),
    ):
        await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)


@pytest.mark.parametrize("fingerprint", [None, OTHER_FINGERPRINT])
async def test_certificate_mismatch(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock, fingerprint: str | None
) -> None:
    """The certificate the app reports over ADB must be the one the network shows."""
    adb.async_provision.return_value = fingerprint
    events, progress = _recorder()
    with pytest.raises(HomeAssistantError) as err:
        await async_provision(hass, ProvisionOptions(host=HOST), progress)
    assert err.value.translation_key == "certificate_mismatch"
    assert _status(events, "provision") == "failed"


async def test_token_accepted_late(hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock) -> None:
    """The app takes a moment to accept the token; another certificate or never is an error."""
    display.info_errors = [ShellyElevateIntegrationAuthError("not yet"), ShellyElevateIntegrationConnectionError("x")]
    with patch(f"{INSTALLER}.asyncio.sleep", AsyncMock()):
        await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)
    await hass.async_block_till_done()

    display.info_errors = [ShellyElevateIntegrationCertificateError("other")]
    with pytest.raises(HomeAssistantError) as err:
        await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)
    assert err.value.translation_key == "certificate_mismatch"

    display.info_errors = [ShellyElevateIntegrationAuthError("never")] * 3
    with (
        patch(f"{INSTALLER}.TOKEN_TIMEOUT", -1),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_provision(hass, ProvisionOptions(host=HOST), lambda *_: None)
    assert err.value.translation_key == "token_not_accepted"


async def test_config_entry_refused(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock
) -> None:
    """A refused config flow is reported with its translated reason."""
    display.mocks["probe"].side_effect = None
    display.mocks["probe"].return_value = display.hello(fingerprint=OTHER_FINGERPRINT)
    events, progress = _recorder()
    with pytest.raises(HomeAssistantError) as err:
        await async_provision(hass, ProvisionOptions(host=HOST), progress)
    assert err.value.translation_key == "config_entry_failed"
    assert events[-1][1]["reason"] == "certificate_mismatch"
    assert events[-1][1]["error"] != "certificate_mismatch"
    assert not [e for e in hass.config_entries.async_entries(DOMAIN) if e.unique_id == DEVICE_ID]


async def test_default_dashboard_url(hass: HomeAssistant) -> None:
    """The URL of Home Assistant, if it has one."""
    with patch(f"{INSTALLER}.get_url", side_effect=NoURLAvailableError):
        assert default_dashboard_url(hass) is None
    hass.config.internal_url = "http://192.168.1.10:8123"
    assert default_dashboard_url(hass) == "http://192.168.1.10:8123"


def _route(output: str) -> Route:
    return parse_route(output)


GEN2_ROUTE = "sdk=30\ngen2_script=/system/bin/check_stargate_update.sh\nstock=package:/x\nstock_disabled=0\n"
GEN1_ROUTE = "sdk=24\ndebuggable=1\nstock=package:/x\n"


@pytest.fixture
def system_installer() -> Generator[MagicMock]:
    """The system install, without a display behind it."""
    installer = MagicMock()
    installer.async_route = AsyncMock(return_value=_route(GEN2_ROUTE))
    installer.async_install = AsyncMock()
    with patch(f"{INSTALLER}.SystemInstaller", return_value=installer):
        yield installer


@pytest.mark.parametrize(
    ("route", "disable_stock"),
    [
        (GEN2_ROUTE, False),
        (GEN2_ROUTE + "home=l.l/l.l.MainActivity\n", False),
        (GEN1_ROUTE, False),
        (GEN1_ROUTE + "home=cloud.shelly.stargate/.Main\n", False),
        (GEN1_ROUTE + "home=l.l/l.l.MainActivity\n", True),
    ],
)
async def test_provision_system_install(
    hass: HomeAssistant,
    display: FakeDisplay,
    adb: MagicMock,
    probe: AsyncMock,
    system_installer: MagicMock,
    route: str,
    disable_stock: bool,
) -> None:
    """The system install replaces the plain one; the home app is never changed.

    The older models get the stock app disabled only when another app is the home app.
    """
    system_installer.async_route.return_value = _route(route)
    adb.async_download_app = AsyncMock(return_value=b"apk")
    await async_provision(
        hass, ProvisionOptions(host=HOST, device_owner=False, allow_firmware_update=True), lambda *_: None
    )
    await hass.async_block_till_done()
    adb.async_install_app.assert_not_awaited()
    assert system_installer.async_install.await_args.args[1] == b"apk"
    assert system_installer.async_install.await_args.kwargs == {
        "device_owner": False,
        "allow_firmware_update": True,
        "firmware_version": None,
    }
    post = dict(adb.async_run_steps.await_args_list[0].args[0])
    assert ("disable_stock" in post) is disable_stock
    # newer models keep the stock app but lose its corner buttons
    assert ("hide_stock_bar" in post) is (route.startswith("sdk=30") and not disable_stock)


async def test_provision_system_install_fallback(
    hass: HomeAssistant, display: FakeDisplay, adb: MagicMock, probe: AsyncMock, system_installer: MagicMock
) -> None:
    """A display that takes no system install gets the plain one, with a warning step."""
    system_installer.async_route.return_value = _route("sdk=30\n")
    events, progress = _recorder()
    await async_provision(hass, ProvisionOptions(host=HOST), progress)
    await hass.async_block_till_done()
    system_installer.async_install.assert_not_awaited()
    adb.async_install_app.assert_awaited_once()
    assert _status(events, "system_install") == "failed"

    adb.async_install_app.reset_mock()
    system_installer.async_route.reset_mock()
    await async_provision(hass, ProvisionOptions(host=HOST, system_install=False), lambda *_: None)
    await hass.async_block_till_done()
    system_installer.async_route.assert_not_awaited()
    adb.async_install_app.assert_awaited_once()


@pytest.mark.parametrize(("key", "falls_back"), [("swap_missed", True), ("payload_install_failed", False)])
async def test_provision_system_install_failed(
    hass: HomeAssistant,
    display: FakeDisplay,
    adb: MagicMock,
    probe: AsyncMock,
    system_installer: MagicMock,
    key: str,
    falls_back: bool,
) -> None:
    """A system install that stopped before changing anything falls back; anything later is an error."""
    adb.async_download_app = AsyncMock(return_value=b"apk")
    system_installer.async_install.side_effect = AdbError(translation_domain=DOMAIN, translation_key=key)
    events, progress = _recorder()
    if falls_back:
        await async_provision(hass, ProvisionOptions(host=HOST), progress)
        await hass.async_block_till_done()
        adb.async_install_app.assert_awaited_once()
        assert _status(events, "system_install") == "failed"
        # the panel tells why and that the waiting update check needs a restart first
        fallback = next(data for step, data in events if step == "system_install")
        assert fallback["reason"] == "swap_missed"
        assert fallback["reboot_needed"] is True
    else:
        with pytest.raises(AdbError):
            await async_provision(hass, ProvisionOptions(host=HOST), progress)
        adb.async_install_app.assert_not_awaited()


async def test_upgrade(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    display: FakeDisplay,
    adb: MagicMock,
    probe: AsyncMock,
    system_installer: MagicMock,
) -> None:
    """An installed display moves to the system install without being paired again."""
    adb.async_download_app = AsyncMock(return_value=b"apk")
    events, progress = _recorder()
    # the installed version is a release and is installed again
    installed = replace(RELEASES[1], version=display.info["fw"])
    with patch(f"{INSTALLER}.async_get_releases", AsyncMock(return_value=[RELEASES[0], installed])):
        result = await async_upgrade(hass, UpgradeOptions(entry_id=init_integration.entry_id), progress)
    assert result["version"] == display.info["fw"]
    assert adb.async_download_app.await_args.args[0] == installed
    assert result["entry_id"] == init_integration.entry_id
    assert result["name"] == init_integration.title
    system_installer.async_install.assert_awaited_once()
    adb.async_provision.assert_not_awaited()
    assert _status(events, "wait_app") == "done"
    post = dict(adb.async_run_steps.await_args.args[0])
    assert "disable_stock" not in post
    assert post["hide_stock_bar"] == HIDE_STOCK_BAR_COMMAND

    check = await async_upgrade_check(hass, init_integration.entry_id)
    assert check["route"]["method"] == "gen2"
    assert check["host"] == HOST


async def test_upgrade_errors(
    hass: HomeAssistant, init_integration: MockConfigEntry, adb: MagicMock, system_installer: MagicMock
) -> None:
    """An unknown entry, or a display that takes no system install."""
    with pytest.raises(HomeAssistantError) as err:
        await async_upgrade(hass, UpgradeOptions(entry_id="nope"), lambda *_: None)
    assert err.value.translation_key == "device_not_found"
    system_installer.async_route.return_value = _route("sdk=30\n")
    installed = replace(RELEASES[1], version=init_integration.runtime_data.info.fw_version)
    with (
        patch(f"{INSTALLER}.async_get_releases", AsyncMock(return_value=[installed])),
        pytest.raises(AdbError) as err,
    ):
        await async_upgrade(hass, UpgradeOptions(entry_id=init_integration.entry_id), lambda *_: None)
    assert err.value.translation_key == "system_install_unavailable"
    adb.async_shell.side_effect = AdbError("refused")
    events, progress = _recorder()
    with pytest.raises(AdbError):
        await async_upgrade(hass, UpgradeOptions(entry_id=init_integration.entry_id), progress)
    assert _status(events, "adb_connect") == "failed"


async def test_upgrade_unknown_version(
    hass: HomeAssistant, init_integration: MockConfigEntry, adb: MagicMock, system_installer: MagicMock
) -> None:
    """An app version that is no release is refused instead of swapped for another version."""
    with pytest.raises(HomeAssistantError) as err:
        await async_upgrade(hass, UpgradeOptions(entry_id=init_integration.entry_id), lambda *_: None)
    assert err.value.translation_key == "upgrade_version_unknown"
    assert err.value.translation_placeholders == {"version": init_integration.runtime_data.info.fw_version}
    system_installer.async_install.assert_not_awaited()

    # an entry that is not loaded has no known version either
    await hass.config_entries.async_unload(init_integration.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await async_upgrade(hass, UpgradeOptions(entry_id=init_integration.entry_id), lambda *_: None)
    assert err.value.translation_placeholders == {"version": "?"}


async def test_firmware_options(hass: HomeAssistant) -> None:
    """Shelly's current firmware and the archive, each still shown when the other cannot be read."""
    archived = [MagicMock(version="2.8.2"), MagicMock(version="2.8.5")]
    current = MagicMock(version="2.8.5")
    with (
        patch(f"{INSTALLER}.async_archive_index", AsyncMock(return_value=archived)),
        patch(f"{INSTALLER}.async_firmware_info", AsyncMock(return_value=current)),
    ):
        assert await async_firmware_options(hass) == {
            "latest": "2.8.5",
            "default": "latest",
            "versions": ["2.8.2", "2.8.5"],
        }
    with (
        patch(f"{INSTALLER}.async_archive_index", AsyncMock(side_effect=AdbError("archive down"))),
        patch(f"{INSTALLER}.async_firmware_info", AsyncMock(return_value=current)),
    ):
        assert await async_firmware_options(hass) == {"latest": "2.8.5", "default": "latest", "versions": []}
    with (
        patch(f"{INSTALLER}.async_archive_index", AsyncMock(return_value=archived)),
        patch(f"{INSTALLER}.async_firmware_info", AsyncMock(side_effect=AdbError("shelly down"))),
    ):
        assert (await async_firmware_options(hass))["latest"] is None
