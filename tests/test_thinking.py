"""Sounds of the voice assistant: generated with a Home Assistant voice, saved to displays and previewed."""

from __future__ import annotations

import base64
import io
import math
import re
import shutil
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import wave
import zipfile

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.shellyelevateintegration import thinking
from custom_components.shellyelevateintegration.api import (
    ShellyElevateIntegrationCommandError,
    ShellyElevateIntegrationConnectionError,
)
from custom_components.shellyelevateintegration.const import DOMAIN

from .common import FakeDisplay

EMPTY_ZIP = base64.b64encode(thinking._pack([])[0]).decode()
# the single wake sound an older app reads, previewed as a plain file
WAKE_FILE_KEY = "voiceWakeSoundFile"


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
            engine_id="tts.piper",
            language="de",
            phrases=["Ähmmm...", " Ähmmm... ", "bad", "", "Sekunde"],
        )
    assert response["success"], response
    generated = response["result"]
    assert mock.await_count == 3
    assert generated["failed"] == ["bad"]
    assert [clip["name"] for clip in generated["clips"]] == ["Ähmmm...", "Sekunde"]
    assert base64.b64decode(generated["clips"][1]["data_b64"]) == b"Sekunde"
    assert not any(action == "settings.file" for action, _ in display.commands)

    response = await ws(
        "thinking/save",
        entry_ids=[init_integration.entry_id, "missing"],
        kind="thinking",
        set_id=generated["set_id"],
        clips=[0, 1],
    )
    assert response["success"], response
    result = response["result"]
    assert result["count"] == 2
    assert result["results"][init_integration.entry_id] == {"ok": True}
    assert result["results"]["missing"]["ok"] is False
    action, params = display.commands[-1]
    assert (action, params["key"]) == ("settings.file", thinking.SPEECH_KEY)
    assert re.fullmatch(r"de_2_clips_[0-9a-f]{6}\.zip", params["name"])
    assert _clips(params["data_b64"]) == ["Ähmmm...".encode(), b"Sekunde"]
    assert display.writes[-1] == {"voiceThinkingSound": True, "voiceThinkingSoundSource": "speech"}


async def _generated(hass: HomeAssistant, *clips: bytes) -> str:
    """A generated set with the given clips."""
    with patch.object(thinking, "_speak", AsyncMock(side_effect=clips)):
        result = await thinking.async_generate(hass, [f"p{i}" for i in range(len(clips))], "tts.piper", None, None)
    return result["set_id"]


async def test_save_only_the_chosen_clips(
    hass: HomeAssistant, display: FakeDisplay, init_integration: MockConfigEntry, ws, tts_loaded: None
) -> None:
    """Unticked clips stay away from the display."""
    set_id = await _generated(hass, b"a", b"b", b"c")
    await ws("thinking/save", entry_ids=[init_integration.entry_id], kind="thinking", set_id=set_id, clips=[2, 0])
    assert _clips(display.commands[-1][1]["data_b64"]) == [b"a", b"c"]


async def test_save_a_wake_sound(
    hass: HomeAssistant, display: FakeDisplay, init_integration: MockConfigEntry, ws, tts_loaded: None
) -> None:
    """The chosen clips go as a zip the display picks one from at random and the wake sound is on."""
    set_id = await _generated(hass, b"yes", b"hm")
    response = await ws("thinking/save", entry_ids=[init_integration.entry_id], kind="wake", set_id=set_id, clips=[1])
    assert response["result"]["results"][init_integration.entry_id] == {"ok": True}
    action, params = display.commands[-1]
    assert (action, params["key"]) == ("settings.file", thinking.WAKE_KEY)
    assert re.fullmatch(r"voice_1_wake_[0-9a-f]{6}\.zip", params["name"])
    assert _clips(params["data_b64"]) == [b"hm"]
    assert display.writes[-1] == {"voiceWakeSoundEnabled": True}


async def test_only_wake_sounds_are_trimmed(hass: HomeAssistant, tts_loaded: None) -> None:
    """The display mutes the microphone while a wake sound plays, so it must not end with silence."""
    set_id = await _generated(hass, b"a", b"b")
    with patch.object(thinking, "_trim", AsyncMock(side_effect=lambda hass, clip: clip.upper())) as trim:
        wake = await thinking.async_build_file(hass, "wake", set_id, [0, 1])
        assert thinking._unpack(wake["data"]) == [b"A", b"B"]
        trim.reset_mock()
        fillers = await thinking.async_build_file(hass, "thinking", set_id, [0, 1])
        assert thinking._unpack(fillers["data"]) == [b"a", b"b"]
        trim.assert_not_called()


def _process(returncode: int | None, output: bytes = b"") -> MagicMock:
    """A finished ffmpeg, or one that hangs without a return code."""
    process = MagicMock(returncode=returncode, wait=AsyncMock())
    process.communicate = AsyncMock(
        return_value=(output, b""), side_effect=None if returncode is not None else TimeoutError
    )
    return process


@pytest.mark.parametrize(
    ("process", "result"),
    [
        (_process(0, b"short"), b"short"),
        (_process(0), b"clip"),
        (_process(1, b"half"), b"clip"),
        (_process(None), b"clip"),
        (FileNotFoundError("no ffmpeg"), b"clip"),
    ],
    ids=["trimmed", "only silence", "failed", "timeout", "no ffmpeg"],
)
async def test_trim_keeps_the_clip_when_it_fails(hass: HomeAssistant, process: Any, result: bytes) -> None:
    """A wake sound with silence is better than none."""
    with (
        patch("homeassistant.components.ffmpeg.get_ffmpeg_manager", return_value=MagicMock(binary="ffmpeg")),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[process])),
    ):
        assert await thinking._trim(hass, b"clip") == result
    if isinstance(process, MagicMock):
        assert process.kill.called is (process.returncode is None)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_trim_cuts_only_the_silence_around_the_voice(hass: HomeAssistant) -> None:
    """Half a second of silence, a tone with a pause in it and a second of silence."""
    rate = 22050

    def tone(seconds: float, level: int) -> bytes:
        samples = (int(level * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(rate * seconds)))
        return b"".join(sample.to_bytes(2, "little", signed=True) for sample in samples)

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes(tone(0.5, 0) + tone(0.3, 9000) + tone(0.4, 0) + tone(0.3, 9000) + tone(1, 0))
    with patch(
        "homeassistant.components.ffmpeg.get_ffmpeg_manager", return_value=MagicMock(binary=shutil.which("ffmpeg"))
    ):
        trimmed = await thinking._trim(hass, buffer.getvalue())
    # 64 kbit/s: 1 s of sound and at most 0.15 s of kept silence and mp3 padding
    assert 1.0 <= len(trimmed) / 8000 <= 1.15


@pytest.mark.parametrize("kind", ["thinking", "wake"])
async def test_save_too_large(hass: HomeAssistant, tts_loaded: None, kind: str) -> None:
    """A clip larger than what the display takes is refused."""
    set_id = await _generated(hass, b"x" * (thinking.MAX_FILE_BYTES + 1))
    with pytest.raises(HomeAssistantError) as err:
        await thinking.async_build_file(hass, kind, set_id, [0])
    assert err.value.translation_key == "thinking_too_large"


async def test_save_needs_a_kept_set(hass: HomeAssistant, tts_loaded: None) -> None:
    """Only the last sets are kept and at least one clip has to be chosen."""
    first = await _generated(hass, b"x")
    last = [await _generated(hass, b"x") for _ in range(thinking._MAX_SETS)][-1]
    with pytest.raises(HomeAssistantError) as err:
        await thinking.async_build_file(hass, "thinking", first, [0])
    assert err.value.translation_key == "thinking_expired"
    with pytest.raises(HomeAssistantError) as err:
        await thinking.async_build_file(hass, "thinking", last, [7])
    assert err.value.translation_key == "thinking_no_phrases"


@pytest.mark.parametrize(("kind", "key"), [("thinking", thinking.SPEECH_KEY), ("wake", thinking.WAKE_KEY)])
async def test_old_app_is_refused(
    hass: HomeAssistant,
    display: FakeDisplay,
    init_integration: MockConfigEntry,
    ws,
    tts_loaded: None,
    kind: str,
    key: str,
) -> None:
    """An app without the setting gets nothing."""
    display.schema = [item for item in display.schema if item["key"] != key]
    init_integration.runtime_data._schema = None
    set_id = await _generated(hass, b"x")
    response = await ws("thinking/save", entry_ids=[init_integration.entry_id], kind=kind, set_id=set_id, clips=[0])
    assert response["result"]["results"][init_integration.entry_id]["ok"] is False
    assert not any(action == "settings.file" for action, _ in display.commands)


async def test_preview(hass: HomeAssistant, display: FakeDisplay, init_integration: MockConfigEntry, ws) -> None:
    """Built in sounds, uploaded files and every clip of a set can be played in the panel."""
    entry_id = init_integration.entry_id
    display.command_results["sound.read"] = {"id": "sonar", "data_b64": "T2dn"}
    assert (await ws("thinking/preview", entry_id=entry_id, sound="sonar"))["result"] == {"clips": ["T2dn"]}
    assert display.commands[-1] == ("sound.read", {"id": "sonar"})

    display.command_results["settings.file_read"] = {"name": "yes.mp3", "data_b64": "SUQz"}
    assert (await ws("thinking/preview", entry_id=entry_id, key=WAKE_FILE_KEY))["result"] == {"clips": ["SUQz"]}

    zipped = base64.b64encode(thinking._pack([b"a", b"b"])[0]).decode()
    display.command_results["settings.file_read"] = {"name": "set.zip", "data_b64": zipped}
    for key in (thinking.SPEECH_KEY, thinking.WAKE_KEY):
        result = (await ws("thinking/preview", entry_id=entry_id, key=key))["result"]
        assert [base64.b64decode(clip) for clip in result["clips"]] == [b"a", b"b"]


@pytest.mark.parametrize(
    ("source", "answer", "text"),
    [
        ({"sound": "sonar"}, ShellyElevateIntegrationCommandError("unknown_action", "x"), "too old"),
        ({"sound": "sonar"}, ShellyElevateIntegrationCommandError("invalid", "no sound"), "no sound"),
        ({"sound": "sonar"}, ShellyElevateIntegrationConnectionError("gone"), "gone"),
        ({"key": thinking.WAKE_KEY}, {"name": "", "data_b64": None}, "no such sound"),
        ({"key": thinking.SPEECH_KEY}, {"name": "x", "data_b64": "SUQz"}, "Could not load"),
        ({"key": thinking.SPEECH_KEY}, {"name": "x", "data_b64": EMPTY_ZIP}, "no such sound"),
    ],
)
async def test_preview_fails(
    hass: HomeAssistant,
    display: FakeDisplay,
    init_integration: MockConfigEntry,
    ws,
    source: Any,
    answer: Any,
    text: str,
) -> None:
    """The panel gets a reason it can show."""
    action = "sound.read" if "sound" in source else "settings.file_read"
    if isinstance(answer, Exception):
        display.command_errors[action] = answer
    else:
        display.command_results[action] = answer
    response = await ws("thinking/preview", entry_id=init_integration.entry_id, **source)
    assert not response["success"]
    assert text in response["error"]["message"]


async def test_preview_legacy(hass: HomeAssistant) -> None:
    """The legacy app has no sounds to read."""
    device = MagicMock(legacy=True)
    device.entry.title = "Old"
    with pytest.raises(HomeAssistantError) as err:
        await thinking.async_preview(hass, device, "sonar", None)
    assert err.value.translation_key == "thinking_unsupported"


def test_unpack_stops_at_the_limit() -> None:
    """A zip never unpacks to more than the display takes."""
    data, _ = thinking._pack([b"x" * 1000] * 3)
    with patch.object(thinking, "MAX_UNPACKED_BYTES", 2500):
        assert len(thinking._unpack(data)) == 2


def test_unpack_skips_mac_and_hidden_junk() -> None:
    """A zip from macOS keeps only the real clip, not .DS_Store or __MACOSX/._ files."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("00.mp3", b"real")
        archive.writestr(".DS_Store", b"junk")
        archive.writestr("__MACOSX/", b"")
        archive.writestr("__MACOSX/._00.mp3", b"junk")
    assert thinking._unpack(buffer.getvalue()) == [b"real"]


@pytest.mark.parametrize(
    ("phrases", "audio", "key"),
    [
        ([" "], b"x", "thinking_no_phrases"),
        (["Hmm"], b"", "thinking_tts_failed"),
        (["Hmm"], ValueError("offline"), "thinking_tts_failed"),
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
    assert len(data) <= thinking.MAX_FILE_BYTES
    data, count = thinking._pack([b"x" * (thinking.MAX_FILE_BYTES // 30)] * 30)
    assert len(data) <= thinking.MAX_FILE_BYTES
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
    assert set(result["wake_phrases"]) == set(result["phrases"])
    for phrases in (*result["phrases"].values(), *result["wake_phrases"].values()):
        assert 0 < len(phrases) <= thinking.MAX_PHRASES
        assert len(set(phrases)) == len(phrases)
        assert all(len(p) <= thinking.MAX_PHRASE_LENGTH for p in phrases)
