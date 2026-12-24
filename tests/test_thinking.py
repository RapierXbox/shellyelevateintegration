"""Spoken thinking sounds: generated with a Home Assistant voice and sent to displays as one zip."""

from __future__ import annotations

import base64
import io
import re
from typing import Any
from unittest.mock import AsyncMock, patch
import zipfile

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.shellyelevateintegration import thinking
from custom_components.shellyelevateintegration.const import DOMAIN

from .common import FakeDisplay


@pytest.fixture
async def ws(hass: HomeAssistant, hass_ws_client: WebSocketGenerator):
    """Send a panel command and return its response."""
    client = await hass_ws_client(hass)

    async def send(command: str, **data: Any) -> dict[str, Any]:
        await client.send_json_auto_id({"type": f"{DOMAIN}/{command}", **data})
        return await client.receive_json()

    return send


@pytest.fixture
def tts_loaded(hass: HomeAssistant) -> None:
    """Home Assistant has text-to-speech."""
    hass.config.components.add("tts")


def _clips(data_b64: str) -> list[bytes]:
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(data_b64))) as archive:
        return [archive.read(name) for name in archive.namelist()]


async def test_generate_sends_the_clips_and_turns_them_on(
    hass: HomeAssistant, display: FakeDisplay, init_integration: MockConfigEntry, ws, tts_loaded: None
) -> None:
    """Every phrase is spoken once, a failing one is named and the display uses the clips."""

    async def speak(hass: HomeAssistant, phrase: str, *args: Any) -> bytes:
        if phrase == "bad":
            raise ValueError("no")
        return phrase.encode()

    with patch.object(thinking, "_speak", side_effect=speak) as mock:
        response = await ws(
            "thinking/generate",
            entry_ids=[init_integration.entry_id, "missing"],
            engine_id="tts.piper",
            language="de",
            phrases=["Ähmmm...", " Ähmmm... ", "bad", "", "Sekunde"],
        )
    assert response["success"], response
    result = response["result"]
    assert mock.await_count == 3
    assert result["count"] == 2
    assert result["failed"] == ["bad"]
    assert result["results"][init_integration.entry_id] == {"ok": True}
    assert result["results"]["missing"]["ok"] is False
    action, params = display.commands[-1]
    assert (action, params["key"]) == ("settings.file", thinking.SPEECH_KEY)
    assert re.fullmatch(r"de_2_clips_[0-9a-f]{6}\.zip", params["name"])
    assert _clips(params["data_b64"]) == ["Ähmmm...".encode(), b"Sekunde"]
    assert display.writes[-1] == {"voiceThinkingSound": True, "voiceThinkingSoundSource": "speech"}


async def test_old_app_is_refused(
    hass: HomeAssistant, display: FakeDisplay, init_integration: MockConfigEntry, ws, tts_loaded: None
) -> None:
    """An app without the setting gets nothing."""
    display.schema = [item for item in display.schema if item["key"] != thinking.SPEECH_KEY]
    init_integration.runtime_data._schema = None
    with patch.object(thinking, "_speak", AsyncMock(return_value=b"x")):
        response = await ws(
            "thinking/generate", entry_ids=[init_integration.entry_id], engine_id="tts.piper", phrases=["Hmm"]
        )
    assert response["result"]["results"][init_integration.entry_id]["ok"] is False
    assert not any(action == "settings.file" for action, _ in display.commands)


@pytest.mark.parametrize(
    ("phrases", "audio", "key"),
    [
        ([" "], b"x", "thinking_no_phrases"),
        (["Hmm"], b"", "thinking_tts_failed"),
        (["Hmm"], ValueError("offline"), "thinking_tts_failed"),
        (["Hmm"], b"x" * thinking.MAX_ZIP_BYTES, "thinking_too_large"),
    ],
)
async def test_generate_fails(hass: HomeAssistant, tts_loaded: None, phrases: list[str], audio: Any, key: str) -> None:
    """Nothing usable is an error with its reason."""
    with patch.object(thinking, "_speak", AsyncMock(side_effect=[audio])), pytest.raises(HomeAssistantError) as err:
        await thinking.async_generate(hass, phrases, "tts.piper", None, None)
    assert err.value.translation_key == key


async def test_generate_needs_tts(hass: HomeAssistant) -> None:
    """Without text-to-speech the error says so."""
    with pytest.raises(HomeAssistantError) as err:
        await thinking.async_generate(hass, ["Hmm"], "tts.piper", None, None)
    assert err.value.translation_key == "thinking_no_tts"


def test_pack_stays_below_the_limit() -> None:
    """Clips that do not fit are left out."""
    data, count = thinking._pack([b"x" * 200_000] * 4)
    assert count == 2
    assert len(data) <= thinking.MAX_ZIP_BYTES
    data, count = thinking._pack([b"x" * (thinking.MAX_ZIP_BYTES // 30)] * 30)
    assert len(data) <= thinking.MAX_ZIP_BYTES
    assert count >= 28


async def test_speak_asks_the_voice(hass: HomeAssistant) -> None:
    """The phrase goes to the engine with the voice, uncached and as mp3."""
    with (
        patch("homeassistant.components.tts.media_source.generate_media_source_id", return_value="id") as source,
        patch("homeassistant.components.tts.async_get_media_source_audio", AsyncMock(return_value=("mp3", b"ID3"))),
    ):
        assert await thinking._speak(hass, "Hmm", "tts.piper", "de", "thorsten") == b"ID3"
    assert source.call_args.args[1:4] == ("Hmm", "tts.piper", "de")
    assert source.call_args.args[4]["voice"] == "thorsten"
    assert source.call_args.args[4]["preferred_format"] == "mp3"
    assert source.call_args.kwargs == {"cache": False}


async def test_defaults(hass: HomeAssistant, init_integration: MockConfigEntry, ws) -> None:
    """The dialog starts with phrases in every language the integration knows."""
    result = (await ws("thinking/defaults", entry_id=init_integration.entry_id))["result"]
    assert {"en", "de"} <= set(result["phrases"])
    assert result["language"]
    for phrases in result["phrases"].values():
        assert 0 < len(phrases) <= thinking.MAX_PHRASES
        assert len(set(phrases)) == len(phrases)
        assert all(len(p) <= thinking.MAX_PHRASE_LENGTH for p in phrases)
