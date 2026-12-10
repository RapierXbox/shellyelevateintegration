"""Who speaks to a display: the speaker of the current voice turn and per person profiles.

The display tells who said the wake word (wake stage) and later who said the whole command
(final stage). The turn keeps the newest of both so sensors, the speaker event, the
`shellyelevateintegration_voice_command` bus event and the Assist prompt agree on one speaker.

Profiles add what Home Assistant knows about a person (calendar, media player, language, notes).
They are keyed by the speaker id the displays share and live in `.storage/shellyelevateintegration.speakers`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api import ShellyElevateIntegrationCommandError, ShellyElevateIntegrationError
from .const import DOMAIN, is_panel_entry

if TYPE_CHECKING:
    from .device import ShellyElevateIntegrationDevice

_LOGGER = logging.getLogger(__name__)

EVENT_VOICE_COMMAND: Final = f"{DOMAIN}_voice_command"
"""Fired once the transcript of a voice command is known and again when a later stage changes the speaker."""

STAGE_NONE: Final = "none"
STAGE_WAKE: Final = "wake"
STAGE_FINAL: Final = "final"
STAGE_PREVIOUS: Final = "previous"
"""A follow up turn keeps the speaker of the turn before until its own final stage."""

TURN_KEY: Final = "speaker.turn"
"""Pseudo state key the device reports when the turn changes; never part of the display state."""

PROFILE_FIELDS: Final = ("calendar", "media_player", "language", "notes")
NOTES_MAX: Final = 200
# names come from the display so the prompt only takes one short line of them
NAME_MAX: Final = 64

SPEAKER_UNKNOWN: Final = "The person speaking could not be identified."

STORAGE_KEY = f"{DOMAIN}.speakers"
STORAGE_VERSION = 1
DATA_PROFILES: HassKey[SpeakerProfiles] = HassKey(f"{DOMAIN}_speaker_profiles")
_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_speaker_profiles_lock")


@dataclass(frozen=True, slots=True, kw_only=True)
class SpeakerTurn:
    """Who spoke in one voice session and what was said."""

    session: int | None = None
    stage: str = STAGE_NONE
    speaker_id: str | None = None
    name: str | None = None
    person: str | None = None
    score: float | None = None
    at: float | None = None
    conversation_id: str | None = None
    text: str | None = None
    # the speaker id the voice command event carried, set once it was fired
    announced: tuple[str | None] | None = None


def _clean(fields: dict[str, Any]) -> dict[str, str]:
    """Profile fields that are set, notes on one line and cut to NOTES_MAX."""
    out: dict[str, str] = {}
    for key in PROFILE_FIELDS:
        value = fields.get(key)
        if not isinstance(value, str):
            continue
        value = " ".join(value.split())
        if key == "notes":
            value = value[:NOTES_MAX].rstrip()
        if value:
            out[key] = value
    return out


def _one_line(value: str | None, limit: int = NAME_MAX) -> str:
    """A display supplied value as one short line for the prompt."""
    return " ".join(str(value or "").split())[:limit].rstrip()


class SpeakerProfiles:
    """What Home Assistant knows about each enrolled person, shared by all displays."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize."""
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True)
        self.profiles: dict[str, dict[str, str]] = {}

    async def async_load(self) -> None:
        """Load from storage."""
        data = await self._store.async_load() or {}
        self.profiles = data.get("profiles", {})

    @callback
    def _schedule_save(self) -> None:
        self._store.async_delay_save(lambda: {"profiles": self.profiles}, 2)

    def get(self, speaker_id: str | None) -> dict[str, str]:
        """Fields of a speaker, empty for an unknown one."""
        return self.profiles.get(speaker_id, {}) if speaker_id else {}

    @callback
    def put(self, speaker_id: str, fields: dict[str, Any]) -> dict[str, str]:
        """Replace the fields of a speaker; no fields removes the profile."""
        cleaned = _clean(fields)
        if cleaned:
            self.profiles[speaker_id] = cleaned
        else:
            self.profiles.pop(speaker_id, None)
        self._schedule_save()
        return cleaned

    @callback
    def prune(self, known: set[str]) -> list[str]:
        """Drop profiles of speakers no display has any more."""
        gone = [speaker_id for speaker_id in self.profiles if speaker_id not in known]
        for speaker_id in gone:
            del self.profiles[speaker_id]
        if gone:
            self._schedule_save()
        return gone


async def async_get_speaker_profiles(hass: HomeAssistant) -> SpeakerProfiles:
    """Return the (lazily loaded) speaker profiles."""
    if (profiles := hass.data.get(DATA_PROFILES)) is not None:
        return profiles
    lock = hass.data.setdefault(_LOCK, asyncio.Lock())
    async with lock:
        if (profiles := hass.data.get(DATA_PROFILES)) is None:
            profiles = SpeakerProfiles(hass)
            await profiles.async_load()
            hass.data[DATA_PROFILES] = profiles
    return profiles


async def async_prune_profiles(hass: HomeAssistant, profiles: SpeakerProfiles) -> list[str]:
    """Drop profiles once every display answered and none of them has the speaker.

    A display that is not loaded or not reachable could still have one, so nothing is dropped then.
    """
    devices: list[ShellyElevateIntegrationDevice] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if is_panel_entry(entry):
            continue
        if entry.state is not ConfigEntryState.LOADED:
            return []
        device: ShellyElevateIntegrationDevice = entry.runtime_data
        if not device.legacy and device.info.capabilities.voice:
            devices.append(device)

    async def _ids(device: ShellyElevateIntegrationDevice) -> set[str] | None:
        try:
            listing = await device.client.command("speaker.list")
        except ShellyElevateIntegrationError as err:
            if isinstance(err, ShellyElevateIntegrationCommandError) and err.code in ("unsupported", "unknown_action"):
                return set()  # an app without speaker recognition
            _LOGGER.debug("Keeping speaker profiles, %s did not list its speakers: %s", device.entry.title, err)
            return None
        return {s["id"] for s in listing.get("speakers", []) if isinstance(s, dict) and s.get("id")}

    # all at once so one slow display does not hold up the panel for each of the others
    known: set[str] = set()
    for ids in await asyncio.gather(*(_ids(device) for device in devices)):
        if ids is None:
            return []
        known |= ids
    return profiles.prune(known)


class SpeakerTracker:
    """The speaker of the current voice turn of one display."""

    def __init__(self, device: ShellyElevateIntegrationDevice) -> None:
        """Initialize."""
        self._device = device
        self.profiles: SpeakerProfiles | None = None
        self.turn: SpeakerTurn | None = None

    # ---------------------------------------------------------------- turn

    @callback
    def start(self, session: int | None, *, continued: bool = False) -> None:
        """A pipeline starts. A follow up keeps who spoke last, anything else starts unknown."""
        last = self.turn
        if continued and last is not None:
            stage = STAGE_PREVIOUS if last.stage != STAGE_NONE else STAGE_NONE
            self.turn = replace(last, session=session, stage=stage, text=None, announced=None)
        else:
            self.turn = SpeakerTurn(session=session)

    @callback
    def set_session(self, session: int) -> None:
        """The display answered voice.start with the session of a turn started without one.

        A late result of the turn before may have taken the turn meanwhile; the new session still wins.
        """
        if self.turn is not None and (self.turn.session is None or self.turn.session < session):
            self.turn = replace(self.turn, session=session)

    @callback
    def on_result(self, message: dict[str, Any], stage: str) -> None:
        """A speaker result of the display (voice.speaker or the speaker event)."""
        status = message.get("status")
        if status not in ("identified", "unknown"):
            return
        session = message.get("session")
        session = session if isinstance(session, int) else None
        turn = self.turn
        if turn is not None and turn.session is not None and session != turn.session:
            if session is not None and session < turn.session:
                return  # a late result of an earlier turn
            turn = None  # a turn without pipeline here
        identified = status == "identified" and bool(message.get("speaker_id"))
        score = message.get("score")
        at = message.get("at")
        new = SpeakerTurn(
            session=session,
            stage=stage,
            speaker_id=message.get("speaker_id") if identified else None,
            name=message.get("name") if identified else None,
            person=(message.get("person") or None) if identified else None,
            score=float(score) if isinstance(score, int | float) else None,
            at=float(at) if isinstance(at, int | float) else None,
            conversation_id=turn.conversation_id if turn else None,
            text=turn.text if turn else None,
            announced=turn.announced if turn else None,
        )
        self.turn = new
        self._notify()
        if new.announced is not None and new.announced != (new.speaker_id,):
            # the command was already announced with another speaker
            self._announce()

    @callback
    def on_conversation(self, conversation_id: str | None) -> None:
        """The pipeline of the turn runs: from now on the sensors show this turn."""
        turn = self.turn or SpeakerTurn()
        self.turn = replace(turn, conversation_id=conversation_id)
        self._notify()

    @callback
    def on_transcript(self, text: str) -> None:
        """Speech to text finished: announce the voice command."""
        self.turn = replace(self.turn or SpeakerTurn(), text=text)
        self._announce()

    # ---------------------------------------------------------------- output

    def profile(self, speaker_id: str | None) -> dict[str, str]:
        """Home Assistant profile fields of a speaker."""
        return self.profiles.get(speaker_id) if self.profiles is not None else {}

    def payload(self) -> dict[str, Any]:
        """Who speaks now, as sensor attributes, speaker event and voice command event share it."""
        turn = self.turn or SpeakerTurn()
        profile = self.profile(turn.speaker_id)
        return {
            "status": "identified" if turn.speaker_id else "unknown",
            "speaker_id": turn.speaker_id,
            "name": turn.name,
            "person": turn.person,
            "score": turn.score,
            "stage": turn.stage,
            "display": self._device.entry.title,
            "conversation_id": turn.conversation_id,
            **{key: profile.get(key) for key in PROFILE_FIELDS},
        }

    def at(self) -> str | None:
        """When the display recognised the speaker, as ISO time."""
        at = self.turn.at if self.turn else None
        return dt_util.utc_from_timestamp(at / 1000).isoformat() if at is not None else None

    def prompt(self) -> str:
        """One line for the conversation agent about who speaks."""
        turn = self.turn
        name = _one_line(turn.name) if turn is not None else ""
        if turn is None or not turn.speaker_id or not name:
            return SPEAKER_UNKNOWN
        person = _one_line(turn.person)
        line = f"The person speaking is {name}" + (f" ({person})." if person else ".")
        profile = self.profile(turn.speaker_id)
        links = [
            f"their {label} is {profile[key]}"
            for key, label in (("calendar", "calendar"), ("media_player", "media player"))
            if profile.get(key)
        ]
        if links:
            joined = ", ".join(links)
            line += f" {joined[0].upper()}{joined[1:]}."
        if language := profile.get("language"):
            line += f" Their preferred language is {language}."
        if notes := profile.get("notes"):
            line += f" Notes: {notes}"
        return line

    @callback
    def _notify(self) -> None:
        self._device.async_speaker_changed()

    @callback
    def _announce(self) -> None:
        turn = self.turn
        assert turn is not None
        self.turn = replace(turn, announced=(turn.speaker_id,))
        self._device.hass.bus.async_fire(
            EVENT_VOICE_COMMAND,
            {"device_id": self._device.device_entry_id, "text": turn.text, **self.payload()},
        )
