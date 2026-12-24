"""Spoken thinking sounds: short fillers like "ähmm" or "one second" from a Home Assistant voice.

The clips of one voice go to a display as a single zip through `settings.file`, so profiles carry
them like any other file setting.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
from typing import Any
import zipfile

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .device import ShellyElevateIntegrationDevice

_LOGGER = logging.getLogger(__name__)

SPEECH_KEY = "voiceThinkingSpeechFile"
SPEECH_SETTINGS = {"voiceThinkingSound": True, "voiceThinkingSoundSource": "speech"}

MAX_PHRASES = 30
MAX_PHRASE_LENGTH = 120
# what the app takes for one file
MAX_ZIP_BYTES = 512 * 1024
_PARALLEL = 3
# one phrase; a voice that never answers must not block the dialog
_SPEAK_TIMEOUT = 60

DEFAULT_LANGUAGE = "en"
PHRASES: dict[str, list[str]] = {
    "en": [
        "Hmmm...",
        "Uhmmm...",
        "Uhhh...",
        "One second.",
        "Ooone second...",
        "Just a moment.",
        "Let me think...",
        "Let me see...",
        "Hold on...",
        "Okay, so...",
        "Hmm, good question.",
        "Give me a second...",
    ],
    "de": [
        "Ähmmm...",
        "Ähhh...",
        "Hmmm...",
        "Eine Sekunde.",
        "Eiiine Sekunde...",
        "Einen Moment.",
        "Moment mal...",
        "Mal sehen...",
        "Lass mich kurz überlegen...",
        "Also...",
        "Hmm, gute Frage.",
        "Ich schau mal...",
    ],
    "fr": [
        "Euhhh...",
        "Hmmm...",
        "Une seconde.",
        "Un instant...",
        "Voyons voir...",
        "Laisse-moi réfléchir...",
        "Alors...",
    ],
    "es": ["Ehhh...", "Hmmm...", "Un segundo.", "Un momento...", "A ver...", "Déjame pensar...", "Pues..."],
    "it": ["Ehmmm...", "Hmmm...", "Un secondo.", "Un attimo...", "Vediamo...", "Fammi pensare...", "Allora..."],
    "nl": ["Ehmmm...", "Hmmm...", "Eén seconde.", "Een momentje...", "Even kijken...", "Even denken...", "Nou..."],
}


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders)


def speech_defaults(hass: HomeAssistant, device: ShellyElevateIntegrationDevice) -> dict[str, Any]:
    """The voice the display answers with and the phrases per language, to start the dialog with."""
    engine = language = voice = None
    if "assist_pipeline" in hass.config.components:
        from homeassistant.components.assist_pipeline import async_get_pipeline
        from homeassistant.components.assist_pipeline.select import get_chosen_pipeline

        try:
            pipeline = async_get_pipeline(hass, get_chosen_pipeline(hass, DOMAIN, device.device_id))
        except HomeAssistantError as err:
            _LOGGER.debug("No pipeline for %s: %s", device.entry.title, err)
        else:
            engine, language, voice = pipeline.tts_engine, pipeline.tts_language, pipeline.tts_voice
    if engine is None and "tts" in hass.config.components:
        from homeassistant.components.tts import async_default_engine

        engine = async_default_engine(hass)
    return {
        "engine_id": engine,
        "language": language or hass.config.language,
        "voice": voice,
        "phrases": PHRASES,
        "max_phrases": MAX_PHRASES,
    }


async def _speak(hass: HomeAssistant, phrase: str, engine: str, language: str | None, voice: str | None) -> bytes:
    from homeassistant.components import tts
    from homeassistant.components.tts.media_source import generate_media_source_id

    options: dict[str, Any] = {"preferred_format": "mp3", "preferred_sample_rate": 22050}
    if voice:
        options["voice"] = voice
    # not cached: the same word said again may sound different
    source = generate_media_source_id(hass, phrase, engine, language, options, cache=False)
    _, data = await tts.async_get_media_source_audio(hass, source)
    return data


def _pack(clips: list[bytes]) -> tuple[bytes, int]:
    """Zip as many clips as the display takes; returns the zip and how many are in it."""
    out = io.BytesIO()
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for clip in clips:
            # room for the headers of this entry and the directory at the end
            if out.tell() + len(clip) + 200 * (count + 2) > MAX_ZIP_BYTES:
                continue
            archive.writestr(f"{count:02d}.mp3", clip)
            count += 1
    return out.getvalue(), count


async def async_generate(
    hass: HomeAssistant, phrases: list[str], engine: str, language: str | None, voice: str | None
) -> dict[str, Any]:
    """Speak every phrase; one the voice cannot say is left out and named in `failed`."""
    if "tts" not in hass.config.components:
        raise _error("thinking_no_tts")
    phrases = list(dict.fromkeys(p.strip() for p in phrases if p.strip()))
    if not phrases:
        raise _error("thinking_no_phrases")
    limit = asyncio.Semaphore(_PARALLEL)

    async def speak(phrase: str) -> bytes | Exception:
        async with limit:
            try:
                async with asyncio.timeout(_SPEAK_TIMEOUT):
                    return await _speak(hass, phrase, engine, language, voice) or HomeAssistantError("no audio")
            except Exception as err:
                _LOGGER.debug("Could not speak %s: %s", phrase, err)
                return err

    results = await asyncio.gather(*(speak(p) for p in phrases))
    clips = [r for r in results if isinstance(r, bytes)]
    failed = [p for p, r in zip(phrases, results, strict=True) if not isinstance(r, bytes)]
    if not clips:
        reason = next(r for r in results if isinstance(r, Exception))
        raise _error("thinking_tts_failed", error=str(reason) or type(reason).__name__)
    data, count = _pack(clips)
    if not count:
        raise _error("thinking_too_large")
    # profiles compare files by name, so other clips need another one
    name = f"{language or 'voice'}_{count}_clips_{hashlib.sha256(b''.join(clips)).hexdigest()[:6]}.zip"
    return {"name": name, "data": data, "count": count, "skipped": len(clips) - count, "failed": failed}


async def async_send(device: ShellyElevateIntegrationDevice, name: str, data: bytes) -> None:
    """Store the clips on a display and use them as its thinking sound."""
    schema = None if device.legacy else await device.async_get_schema()
    if not any(item.key == SPEECH_KEY for item in schema or ()):
        raise _error("thinking_unsupported", device=device.entry.title)
    await device.async_command("settings.file", key=SPEECH_KEY, name=name, data_b64=base64.b64encode(data).decode())
    await device.async_set_settings(SPEECH_SETTINGS)
