"""The wake word catalog built from the GitHub repo trees and the download to a display."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.shellyelevateintegration import wake_words
from custom_components.shellyelevateintegration.const import DOMAIN

from .common import FakeDisplay

OFFICIAL = wake_words.SOURCES["official"]
COMMUNITY = wake_words.SOURCES["community"]
TFLITE = b"TFL3 fake model"
MANIFEST = b'{"wake_word": "Hey Glados"}'


def _blobs(*paths: str) -> list[dict[str, str]]:
    return [{"path": p, "type": "blob"} for p in paths]


class _GitHub:
    """What the local stand-in for the GitHub api and raw file host serves."""

    def __init__(self) -> None:
        self.trees: dict[str, list[dict[str, str]]] = {}
        self.files: dict[str, bytes] = {}
        self.tree_calls = 0
        self.down = False


@pytest.fixture
async def github(hass: HomeAssistant, socket_enabled: None) -> AsyncGenerator[_GitHub]:
    """GitHub served from a local server (no network in tests)."""
    fake = _GitHub()

    async def tree(request: web.Request) -> web.Response:
        fake.tree_calls += 1
        if fake.down:
            return web.Response(status=403)
        repo = f"{request.match_info['owner']}/{request.match_info['repo']}"
        return web.json_response({"tree": fake.trees.get(repo, []), "truncated": False})

    async def raw(request: web.Request) -> web.Response:
        key = f"{request.match_info['owner']}/{request.match_info['repo']}/{request.match_info['path']}"
        if key not in fake.files:
            return web.Response(status=404)
        return web.Response(body=fake.files[key])

    app = web.Application()
    app.router.add_get("/repos/{owner}/{repo}/git/trees/HEAD", tree)
    app.router.add_get("/raw/{owner}/{repo}/HEAD/{path:.+}", raw)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]
    with (
        patch.object(wake_words, "TREES_URL", base + "/repos/{repo}/git/trees/HEAD?recursive=1"),
        patch.object(wake_words, "RAW_URL", base + "/raw/{repo}/HEAD/{path}"),
    ):
        yield fake
    await runner.cleanup()


@pytest.fixture
async def ws(hass: HomeAssistant, hass_ws_client: WebSocketGenerator):
    """Send a panel command and return its response."""
    client = await hass_ws_client(hass)

    async def send(command: str, **data: Any) -> dict[str, Any]:
        await client.send_json_auto_id({"type": f"{DOMAIN}/{command}", **data})
        return await client.receive_json()

    return send


def test_phrase_drops_repo_folders() -> None:
    """Model ids named after their folder read as the spoken phrase."""
    assert wake_words.phrase_of("hey_glados_microWakeWordsV6") == "Hey Glados"
    assert wake_words.phrase_of("okay_nabu_models_v2") == "Okay Nabu"
    assert wake_words.phrase_of("alexa") == "Alexa"


def test_newest_version_per_word() -> None:
    """Every folder of a word is offered with its version, the highest marked latest; the vad never is."""
    tree = _blobs(
        "microWakeWordsV1/hey_glados.tflite",
        "microWakeWordsV6/hey_glados.tflite",
        "microWakeWordsV6/hey_glados.json",
        "microWakeWordsV3/hey_glados.tflite",
        "microWakeWordsV2/alexa.tflite",
        "models/v2/vad.tflite",
    )
    parsed = wake_words.parse_tree("community", tree)
    assert sorted((m.stem, m.version, m.latest) for m in parsed) == [
        ("alexa", 2, True),
        ("hey_glados", 1, False),
        ("hey_glados", 3, False),
        ("hey_glados", 6, True),
    ]
    models = {m.stem: m for m in parsed if m.latest}
    assert models["hey_glados"].path == "microWakeWordsV6/hey_glados.tflite"
    assert models["hey_glados"].has_json is True
    assert models["alexa"].has_json is False


def test_official_versions() -> None:
    """The esphome root folder is version 1 and experiments count as their parent version."""
    tree = _blobs("models/alexa.tflite", "models/v2/alexa.tflite", "models/v2/experiments/okay_computer.tflite")
    assert sorted((m.path, m.version, m.latest) for m in wake_words.parse_tree("official", tree)) == [
        ("models/alexa.tflite", 1, False),
        ("models/v2/alexa.tflite", 2, True),
        ("models/v2/experiments/okay_computer.tflite", 2, True),
    ]


def test_same_version_twice() -> None:
    """Two folders with the same number give one latest model."""
    tree = _blobs("a/v2/alexa.tflite", "b/v2/alexa.tflite")
    assert [m.path for m in wake_words.parse_tree("official", tree) if m.latest] == ["a/v2/alexa.tflite"]


def test_installed_by_phrase() -> None:
    """A model counts as installed when the display has one with the same phrase, whatever its file name."""
    models = wake_words.parse_tree("community", _blobs("microWakeWordsV6/hey_glados.tflite", "x/alexa.tflite"))
    listed = wake_words.catalog_as_list(models, [{"id": "hey_glados_microWakeWordsV6"}])
    assert {m["stem"]: m["installed"] for m in listed} == {"hey_glados": True, "alexa": False}


async def test_catalog(
    hass: HomeAssistant, init_integration: MockConfigEntry, display: FakeDisplay, github: _GitHub, ws
) -> None:
    """Both repos in one list sorted by phrase, marked installed by phrase and fetched once an hour."""
    github.trees = {
        OFFICIAL: _blobs("models/v2/okay_nabu.tflite", "models/v2/okay_nabu.json", "models/v2/vad.tflite"),
        COMMUNITY: [
            *_blobs("microWakeWordsV6/hey_glados.tflite", "microWakeWordsV6/okay_nabu.tflite"),
            {"path": "microWakeWordsV6", "type": "tree"},
        ],
    }
    display.client.voice_config = {"available": [{"id": "okay_nabu"}], "active": ["okay_nabu"]}
    result = await ws("wake_words/catalog", entry_id=init_integration.entry_id)
    assert result["success"]
    assert [(m["phrase"], m["source"], m["installed"], m["has_json"]) for m in result["result"]["models"]] == [
        ("Hey Glados", "community", False, False),
        ("Okay Nabu", "community", True, False),
        ("Okay Nabu", "official", True, True),
    ]
    assert github.tree_calls == 2

    # cached for an hour
    assert (await ws("wake_words/catalog", entry_id=init_integration.entry_id))["success"]
    assert github.tree_calls == 2

    # once it is stale a failing GitHub keeps the last list in use
    hass.data[wake_words._CACHE]["at"] -= wake_words.CACHE_SECONDS
    github.down = True
    result = await ws("wake_words/catalog", entry_id=init_integration.entry_id)
    assert len(result["result"]["models"]) == 3
    assert github.tree_calls == 3


async def test_catalog_unreachable(hass: HomeAssistant, init_integration: MockConfigEntry, github: _GitHub, ws) -> None:
    """Without a list from before a failing GitHub is an error."""
    github.down = True
    with pytest.raises(HomeAssistantError) as err:
        await wake_words.async_get_catalog(hass)
    assert err.value.translation_key == "wake_word_list_failed"
    result = await ws("wake_words/catalog", entry_id=init_integration.entry_id)
    assert not result["success"]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_install(
    hass: HomeAssistant, init_integration: MockConfigEntry, display: FakeDisplay, github: _GitHub, ws
) -> None:
    """The model and its manifest go to the display, which installs and selects it."""
    github.trees = {COMMUNITY: _blobs("microWakeWordsV6/hey_glados.tflite", "microWakeWordsV6/hey_glados.json")}
    github.trees[OFFICIAL] = _blobs("models/v2/alexa.tflite")
    github.files = {
        f"{COMMUNITY}/microWakeWordsV6/hey_glados.tflite": TFLITE,
        f"{COMMUNITY}/microWakeWordsV6/hey_glados.json": MANIFEST,
        f"{OFFICIAL}/models/v2/alexa.tflite": TFLITE,
    }
    display.command_results["voice.wake_word_upload"] = {"id": "hey_glados_microWakeWordsV6"}
    result = await ws(
        "wake_words/install",
        entry_id=init_integration.entry_id,
        source="community",
        path="microWakeWordsV6/hey_glados.tflite",
    )
    assert result["result"] == {"id": "hey_glados_microWakeWordsV6"}
    assert display.commands[-1] == (
        "voice.wake_word_upload",
        {"name": "hey_glados.tflite", "tflite_b64": _b64(TFLITE), "json_b64": _b64(MANIFEST), "activate": True},
    )

    # a model without a manifest, from a display that does not say which id it got
    del display.command_results["voice.wake_word_upload"]
    result = await ws(
        "wake_words/install", entry_id=init_integration.entry_id, source="official", path="models/v2/alexa.tflite"
    )
    assert result["result"] == {"id": "alexa"}
    assert display.commands[-1][1]["json_b64"] is None


async def test_install_only_from_the_catalog(
    hass: HomeAssistant, init_integration: MockConfigEntry, display: FakeDisplay, github: _GitHub
) -> None:
    """A path that is not in the catalog of that repo is never downloaded."""
    github.trees = {COMMUNITY: _blobs("microWakeWordsV6/hey_glados.tflite")}
    for source, path in (
        ("community", "https://example.org/evil.tflite"),
        ("official", "microWakeWordsV6/hey_glados.tflite"),
    ):
        with pytest.raises(HomeAssistantError) as err:
            await wake_words.async_install(hass, init_integration.runtime_data, source, path)
        assert err.value.translation_key == "wake_word_unknown"
    assert not any(action == "voice.wake_word_upload" for action, _ in display.commands)


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"microWakeWordsV6/hey_glados.tflite": b""},
        {"microWakeWordsV6/hey_glados.tflite": b"x" * (wake_words.MAX_FILE_BYTES + 1)},
        {"microWakeWordsV6/hey_glados.tflite": TFLITE},
    ],
    ids=["missing", "empty", "too_large", "manifest_missing"],
)
async def test_install_download_fails(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    display: FakeDisplay,
    github: _GitHub,
    files: dict[str, bytes],
) -> None:
    """Nothing reaches the display when a file of the model cannot be downloaded or is not a sane size."""
    github.trees = {COMMUNITY: _blobs("microWakeWordsV6/hey_glados.tflite", "microWakeWordsV6/hey_glados.json")}
    github.files = {f"{COMMUNITY}/{path}": data for path, data in files.items()}
    with pytest.raises(HomeAssistantError) as err:
        await wake_words.async_install(
            hass, init_integration.runtime_data, "community", "microWakeWordsV6/hey_glados.tflite"
        )
    assert err.value.translation_key == "wake_word_download_failed"
    assert err.value.translation_placeholders["model"] == "Hey Glados"
    assert not any(action == "voice.wake_word_upload" for action, _ in display.commands)
