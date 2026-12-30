"""Sounds of the voice assistant: spoken fillers and wake sounds from a Home Assistant voice, and previews.

Generated clips stay here until the user listened to them and saves some. A set of fillers like
"ähmm" or "one second" and a set of wake sounds like "yes?" both go to a display as a zip it picks
from at random, through `settings.file`, so profiles carry them like any other file setting.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import logging
from typing import Any
import uuid
import zipfile
import zlib

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .api import ShellyElevateIntegrationCommandError, ShellyElevateIntegrationError
from .const import DOMAIN
from .device import ShellyElevateIntegrationDevice

_LOGGER = logging.getLogger(__name__)

SPEECH_KEY = "voiceThinkingSpeechFile"
SPEECH_SETTINGS = {"voiceThinkingSound": True, "voiceThinkingSoundSource": "speech"}
WAKE_KEY = "voiceWakeSoundSet"
WAKE_SETTINGS = {"voiceWakeSoundEnabled": True}

KIND_THINKING = "thinking"
KIND_WAKE = "wake"
KINDS = (KIND_THINKING, KIND_WAKE)

MAX_PHRASES = 30
MAX_PHRASE_LENGTH = 120
# what the app takes for one file
MAX_FILE_BYTES = 512 * 1024
# what the app unpacks from a zip
MAX_CLIPS = 40
MAX_UNPACKED_BYTES = 8 * 1024 * 1024
_PARALLEL = 3
# one phrase; a voice that never answers must not block the dialog
_SPEAK_TIMEOUT = 60
_TRIM_TIMEOUT = 10
# cuts the silence before and after the voice but keeps the pauses in between
_TRIM_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.02,areverse,"
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.03,areverse"
)
# generated sets kept for saving; the oldest one goes first
_DATA_SETS = f"{DOMAIN}_generated_sounds"
_MAX_SETS = 4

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

WAKE_PHRASES: dict[str, list[str]] = {
    "en": ["Yes?", "Hm?", "I'm listening.", "What's up?", "How can I help?"],
    "de": ["Ja?", "Hm?", "Ich höre.", "Was gibt's?", "Wie kann ich helfen?"],
    "fr": ["Oui ?", "Hm ?", "Je t'écoute."],
    "es": ["¿Sí?", "¿Hm?", "Te escucho."],
    "it": ["Sì?", "Hm?", "Ti ascolto."],
    "nl": ["Ja?", "Hm?", "Ik luister."],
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
        "wake_phrases": WAKE_PHRASES,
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


async def _trim(hass: HomeAssistant, clip: bytes) -> bytes:
    """The mp3 without the silence around the voice, or as it was when ffmpeg cannot do it."""
    from homeassistant.components.ffmpeg import get_ffmpeg_manager

    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(hass).binary,
            *("-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-af", _TRIM_FILTER),
            # no headers in front, so the length of the file is the length of the sound
            *("-b:a", "64k", "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(_TRIM_TIMEOUT):
            trimmed, error = await process.communicate(clip)
    except (OSError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Could not trim a wake sound: %s", err or type(err).__name__)
        return clip
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode or not trimmed:
        _LOGGER.debug("Could not trim a wake sound: %s", error.decode(errors="replace").strip() or "only silence")
        return clip
    return trimmed


def _pack(clips: list[bytes]) -> tuple[bytes, int]:
    """Zip as many clips as the display takes; returns the zip and how many are in it."""
    out = io.BytesIO()
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for clip in clips:
            # room for the headers of this entry and the directory at the end
            if out.tell() + len(clip) + 200 * (count + 2) > MAX_FILE_BYTES:
                continue
            archive.writestr(f"{count:02d}.mp3", clip)
            count += 1
    return out.getvalue(), count


async def async_generate(
    hass: HomeAssistant, phrases: list[str], engine: str, language: str | None, voice: str | None
) -> dict[str, Any]:
    """Speak every phrase and keep the clips for `async_save`; phrases the voice cannot say are in `failed`."""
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
    spoken = [(p, r) for p, r in zip(phrases, results, strict=True) if isinstance(r, bytes)]
    failed = [p for p, r in zip(phrases, results, strict=True) if not isinstance(r, bytes)]
    if not spoken:
        reason = next(r for r in results if isinstance(r, Exception))
        raise _error("thinking_tts_failed", error=str(reason) or type(reason).__name__)
    sets: dict[str, dict[str, Any]] = hass.data.setdefault(_DATA_SETS, {})
    set_id = uuid.uuid4().hex
    sets[set_id] = {"language": language, "clips": [clip for _, clip in spoken]}
    while len(sets) > _MAX_SETS:
        del sets[next(iter(sets))]
    return {
        "set_id": set_id,
        "clips": [{"name": phrase, "data_b64": base64.b64encode(clip).decode()} for phrase, clip in spoken],
        "failed": failed,
    }


async def async_build_file(hass: HomeAssistant, kind: str, set_id: str, chosen: list[int]) -> dict[str, Any]:
    """The file for a display from the chosen clips of a generated set: a zip it picks from at random."""
    generated = hass.data.get(_DATA_SETS, {}).get(set_id)
    if generated is None:
        raise _error("thinking_expired")
    clips = [clip for index, clip in enumerate(generated["clips"]) if index in chosen]
    if not clips:
        raise _error("thinking_no_phrases")
    if kind == KIND_WAKE:
        # the display mutes the microphone for the whole file, and voices end with a second of silence
        clips = [await _trim(hass, clip) for clip in clips]
    language = generated["language"] or "voice"
    # profiles compare files by name, so other clips need another one
    digest = hashlib.sha256(b"".join(clips)).hexdigest()[:6]
    data, count = _pack(clips)
    if not count:
        raise _error("thinking_too_large")
    label = "wake" if kind == KIND_WAKE else "clips"
    return {
        "name": f"{language}_{count}_{label}_{digest}.zip",
        "data": data,
        "count": count,
        "skipped": len(clips) - count,
    }


async def async_send(device: ShellyElevateIntegrationDevice, kind: str, name: str, data: bytes) -> None:
    """Store the sound on a display and use it."""
    key, settings = (WAKE_KEY, WAKE_SETTINGS) if kind == KIND_WAKE else (SPEECH_KEY, SPEECH_SETTINGS)
    schema = None if device.legacy else await device.async_get_schema()
    if not any(item.key == key for item in schema or ()):
        raise _error("thinking_unsupported", device=device.entry.title)
    await device.async_command("settings.file", key=key, name=name, data_b64=base64.b64encode(data).decode())
    await device.async_set_settings(settings)


def _unpack(data: bytes) -> list[bytes]:
    """The clips of a zip as the display reads them."""
    clips: list[bytes] = []
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # skip folders and the hidden ._ files a macOS zip carries, as the display does
        for item in [
            i for i in archive.infolist() if not i.is_dir() and not i.filename.rsplit("/", 1)[-1].startswith(".")
        ][:MAX_CLIPS]:
            total += item.file_size
            if total > MAX_UNPACKED_BYTES:
                break
            clips.append(archive.read(item))
    return clips


async def async_preview(
    hass: HomeAssistant, device: ShellyElevateIntegrationDevice, sound: str | None, key: str | None
) -> list[str]:
    """Base64 audio of a built in sound (`sound`) or of the file of a file setting (`key`) of the display."""
    if device.legacy:
        raise _error("thinking_unsupported", device=device.entry.title)
    if key is not None:
        result = await device.async_command("settings.file_read", key=key)
    else:
        try:
            result = await device.client.command("sound.read", id=sound)
        except ShellyElevateIntegrationCommandError as err:
            if err.code != "unknown_action":
                raise _error("thinking_preview_failed", error=str(err)) from err
            raise _error("thinking_unsupported", device=device.entry.title) from err
        except ShellyElevateIntegrationError as err:
            raise _error("thinking_preview_failed", error=str(err)) from err
    encoded = result.get("data_b64")
    if not encoded:
        raise _error("thinking_no_file")
    if key not in (SPEECH_KEY, WAKE_KEY):
        return [encoded]
    try:
        clips = await hass.async_add_executor_job(_unpack, base64.b64decode(encoded))
    except (binascii.Error, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError) as err:
        raise _error("thinking_preview_failed", error=str(err)) from err
    if not clips:
        raise _error("thinking_no_file")
    return [base64.b64encode(clip).decode() for clip in clips]
