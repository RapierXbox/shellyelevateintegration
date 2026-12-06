"""Download of the official Shelly firmware for the newer models."""

from __future__ import annotations

from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from unittest.mock import MagicMock, patch
import zipfile

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.shellyelevateintegration.adb.manager import AdbError
from custom_components.shellyelevateintegration.adb.system_install import (
    FIRMWARE_INDEX_URL,
    FIRMWARE_MANIFEST_URL,
    FIRMWARE_STALE_S,
    FIRMWARE_TIMEOUT,
    FirmwareInfo,
    async_archive_index,
    async_default_firmware,
    async_download_firmware,
    async_firmware_info,
)

SYSTEM_INSTALL = "custom_components.shellyelevateintegration.adb.system_install"
BASE = "https://github.com/RapierXbox/ShellyElevate/releases/download/walldisplay-firmware/"


def _zip(version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        # a fixed date so the same version is the same bytes (and hash) every time
        entry = zipfile.ZipInfo("manifest.json", date_time=(2026, 1, 1, 0, 0, 0))
        zf.writestr(entry, json.dumps({"name": "WallDisplayV2", "version": version}))
    return buffer.getvalue()


DATA = _zip("2.8.5")
URL = f"https://fwcdn.shelly.cloud/gen2-ntest/WallDisplayV2/{sha256(DATA).hexdigest()}"
INFO = FirmwareInfo(version="2.8.5", url=URL, digest=sha256(DATA).hexdigest())


async def test_firmware_info(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The update server names the current version and its address."""
    aioclient_mock.get(FIRMWARE_MANIFEST_URL, json={"stable": {"version": "2.8.5", "url": URL}})
    assert await async_firmware_info(hass) == INFO


@pytest.mark.parametrize(
    "stable",
    [
        {"version": "2.8.5", "url": "https://evil.example/" + "a" * 64},
        {"version": "2.8.5", "url": "http://fwcdn.shelly.cloud/" + "a" * 64},
        {"version": "2.8.5", "url": "https://fwcdn.shelly.cloud/short"},
        {"url": URL},
        None,
    ],
)
async def test_firmware_info_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, stable: dict[str, str] | None
) -> None:
    """Another host, no https, no hash in the address or no stable release."""
    aioclient_mock.get(FIRMWARE_MANIFEST_URL, json={"stable": stable} if stable else {})
    with pytest.raises(AdbError) as err:
        await async_firmware_info(hass)
    assert err.value.translation_key == "firmware_download_failed"


async def test_firmware_info_unreachable(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The update server answering with an error."""
    aioclient_mock.get(FIRMWARE_MANIFEST_URL, status=503)
    with pytest.raises(AdbError):
        await async_firmware_info(hass)


async def test_download_firmware(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The zip goes to a temporary file, with the version from its own manifest."""
    aioclient_mock.get(URL, content=DATA)
    firmware = await async_download_firmware(hass, INFO)
    try:
        assert firmware.version == "2.8.5"
        assert firmware.size == len(DATA)
        assert Path(firmware.path).read_bytes() == DATA
    finally:
        Path(firmware.path).unlink()


@pytest.mark.parametrize(
    ("content", "info"),
    [
        (b"tampered", INFO),
        # a genuine older zip behind a label of the current version
        (_zip("2.7.4"), FirmwareInfo(version="2.8.5", url=URL, digest=sha256(_zip("2.7.4")).hexdigest())),
        (b"not a zip", FirmwareInfo(version="2.8.5", url=URL, digest=sha256(b"not a zip").hexdigest())),
    ],
    ids=["tampered", "older_zip", "not_a_zip"],
)
async def test_download_firmware_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, content: bytes, info: FirmwareInfo, tmp_path: Path
) -> None:
    """A changed file or a zip of another version than offered; nothing is left behind."""
    aioclient_mock.get(URL, content=content)
    before = set(Path(__import__("tempfile").gettempdir()).glob("shellyelevate-fw-*"))
    with pytest.raises(AdbError) as err:
        await async_download_firmware(hass, info)
    assert err.value.translation_key == "firmware_download_failed"
    assert set(Path(__import__("tempfile").gettempdir()).glob("shellyelevate-fw-*")) == before


async def test_archive_index(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The archive index is parsed and bad entries (wrong host, short hash) dropped."""
    base = BASE
    good = f"{base}WallDisplayV2-2.8.5.zip"
    aioclient_mock.get(
        FIRMWARE_INDEX_URL,
        json={
            "firmware": [
                {"name": "WallDisplayV2", "version": "2.8.5", "url": good, "sha256": "a" * 64},
                # the legacy channel is in the archive too but the root route does not use it
                {"name": "WallDisplay", "version": "2.8.5", "url": f"{base}WallDisplay-2.8.5.zip", "sha256": "c" * 64},
                {"name": "WallDisplayV2", "version": "2.8.2", "url": "https://evil.example/x", "sha256": "b" * 64},
                {"name": "WallDisplayV2", "version": "bad", "url": good, "sha256": "short"},
                # junk in a hand edited index is skipped, not fatal
                "WallDisplayV2-2.8.1.zip",
                None,
                ["2.8.0"],
            ]
        },
    )
    index = await async_archive_index(hass)
    assert [i.version for i in index] == ["2.8.5"]
    assert index[0].url == good



@pytest.mark.parametrize("data", [{"firmware": {"version": "2.8.5"}}, {"firmware": "x"}, [1, 2], "junk"])
async def test_archive_index_malformed(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, data: object) -> None:
    """An index of another shape has no versions instead of failing."""
    aioclient_mock.get(FIRMWARE_INDEX_URL, json=data)
    assert await async_archive_index(hass) == []


async def test_archive_index_unreachable(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The archive answering with an error."""
    aioclient_mock.get(FIRMWARE_INDEX_URL, status=404)
    with pytest.raises(AdbError) as err:
        await async_archive_index(hass)
    assert err.value.translation_key == "firmware_download_failed"


@pytest.mark.parametrize(
    ("installed", "expected"),
    [("2.8.5-b566114e7", "2.8.5"), ("2.8.5", "2.8.5"), ("2.9.0-x", "latest"), (None, "latest")],
)
async def test_default_firmware(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, installed: str | None, expected: str
) -> None:
    """The display stays on its own firmware when the archive has it, else Shelly's current one."""
    entry = {"name": "WallDisplayV2", "version": "2.8.5", "url": f"{BASE}WallDisplayV2-2.8.5.zip", "sha256": "a" * 64}
    aioclient_mock.get(FIRMWARE_INDEX_URL, json={"firmware": [entry]})
    assert await async_default_firmware(hass, installed) == expected


async def test_default_firmware_archive_down(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """An unreachable archive falls back to Shelly's current firmware."""
    aioclient_mock.get(FIRMWARE_INDEX_URL, status=503)
    assert await async_default_firmware(hass, "2.8.5-x") == "latest"


async def test_download_firmware_timeout(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The download gets its own long timeout, not the 300 s default of the shared session."""
    aioclient_mock.get(URL, content=DATA)
    real = async_get_clientsession(hass, verify_ssl=False)
    calls: list[dict[str, Any]] = []

    def get(url: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real.get(url, **kwargs)

    with patch(f"{SYSTEM_INSTALL}.async_get_clientsession", return_value=MagicMock(get=get)):
        firmware = await async_download_firmware(hass, INFO)
    Path(firmware.path).unlink()
    timeout = calls[0]["timeout"]
    assert isinstance(timeout, aiohttp.ClientTimeout)
    assert timeout.total == FIRMWARE_TIMEOUT
    assert timeout.sock_read == 60


async def test_download_sweeps_stale_zips(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Zips a restart of Home Assistant left behind are deleted; one of a run that may still be going is kept."""
    aioclient_mock.get(URL, content=DATA)
    folder = Path(tempfile.gettempdir())
    stale = folder / "shellyelevate-fw-stale-test.zip"
    fresh = folder / "shellyelevate-fw-fresh-test.zip"
    for path in (stale, fresh):
        path.write_bytes(b"x")
    old = time.time() - FIRMWARE_STALE_S - 60
    os.utime(stale, (old, old))
    try:
        firmware = await async_download_firmware(hass, INFO)
        Path(firmware.path).unlink()
        assert not stale.exists()
        assert fresh.exists()
    finally:
        stale.unlink(missing_ok=True)
        fresh.unlink(missing_ok=True)


@pytest.mark.parametrize(("status", "max_bytes"), [(500, 1 << 30), (200, 4)])
async def test_download_firmware_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, status: int, max_bytes: int
) -> None:
    """A server error or a file larger than any firmware; nothing is left behind."""
    aioclient_mock.get(URL, content=DATA, status=status)
    before = set(Path(tempfile.gettempdir()).glob("shellyelevate-fw-*"))
    with patch(f"{SYSTEM_INSTALL}.FIRMWARE_MAX_BYTES", max_bytes), pytest.raises(AdbError) as err:
        await async_download_firmware(hass, INFO)
    assert err.value.translation_key == "firmware_download_failed"
    assert set(Path(tempfile.gettempdir()).glob("shellyelevate-fw-*")) == before
