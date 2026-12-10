"""Speaker recognition: entities, the Assist prompt and the panel commands."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable
from typing import Any
from unittest.mock import PropertyMock, patch

from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.shellyelevateintegration.api import (
    CHANNEL_AUDIO,
    ShellyElevateIntegrationCommandError,
    ShellyElevateIntegrationUnsupportedError,
)
from custom_components.shellyelevateintegration.assist_satellite import ShellyElevateIntegrationAssistSatellite
from custom_components.shellyelevateintegration.const import DOMAIN
from custom_components.shellyelevateintegration.device import ShellyElevateIntegrationDevice
from custom_components.shellyelevateintegration.speakers import (
    EVENT_VOICE_COMMAND,
    NAME_MAX,
    NOTES_MAX,
    SPEAKER_UNKNOWN,
    STORAGE_KEY,
    SpeakerTracker,
    async_get_speaker_profiles,
)

from .common import FakeDisplay, entity_id
from .conftest import setup_entry
from .const import DEVICE_ID

SATELLITE = "custom_components.shellyelevateintegration.assist_satellite"
SPEAKER_STATE = {
    "speaker.state": "ready",
    "speaker.last": "Martin",
    "speaker.last_id": "id-martin",
    "speaker.person": "person.martin",
    "speaker.score": 0.734,
    "speaker.at": 1760000000000,
}
MARTIN = {"status": "identified", "speaker_id": "id-martin", "name": "Martin", "person": "person.martin"}


@pytest.fixture
async def speaker_display(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> FakeDisplay:
    """A voice display with speaker recognition switched on."""
    display.settings["speakerIdEnabled"] = True
    display.state |= SPEAKER_STATE
    await setup_entry(hass, mock_config_entry)
    return display


def _satellite(hass: HomeAssistant) -> ShellyElevateIntegrationAssistSatellite:
    return hass.data["entity_components"]["assist_satellite"].get_entity(
        entity_id(hass, "assist_satellite", "assist_satellite")
    )


class _Accept:
    """Stands in for the pipeline and records the speaker prompt it was started with."""

    def __init__(self) -> None:
        self.prompts: list[str | None] = []
        self.started = asyncio.Event()

        async def accept(satellite: Any, stream: AsyncIterable[bytes], **kwargs: Any) -> None:
            self.prompts.append(satellite._extra_system_prompt)
            satellite._extra_system_prompt = None
            self.started.set()
            async for _chunk in stream:
                pass

        self.fn = accept


async def test_entities(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """The sensors, the event and the switch follow the display."""
    state = hass.states.get(entity_id(hass, "sensor", "last_speaker"))
    assert state.state == "Martin"
    assert state.attributes["person"] == "person.martin"
    assert state.attributes["speaker_id"] == "id-martin"
    assert state.attributes["at"].startswith("2025-10-09")
    assert hass.states.get(entity_id(hass, "sensor", "speaker_confidence")).state == "73"
    assert hass.states.get(entity_id(hass, "switch", "speaker_recognition")).state == "on"

    speaker_display.client.push_state({"speaker.last": "unknown", "speaker.score": None, "speaker.at": None})
    await hass.async_block_till_done()
    state = hass.states.get(entity_id(hass, "sensor", "last_speaker"))
    assert state.state == "unknown"
    assert state.attributes["at"] is None
    assert hass.states.get(entity_id(hass, "sensor", "speaker_confidence")).state == "unknown"

    event = entity_id(hass, "event", "speaker")
    speaker_display.client.push({"type": "event", "event": "speaker", "session": 3, **MARTIN})
    await hass.async_block_till_done()
    assert hass.states.get(event).attributes["event_type"] == "identified"
    assert hass.states.get(event).attributes["name"] == "Martin"
    speaker_display.client.push({"type": "event", "event": "speaker", "status": "odd"})
    speaker_display.client.push({"type": "event", "event": "swipe", "direction": "up"})
    await hass.async_block_till_done()
    assert hass.states.get(event).attributes["event_type"] == "identified"


async def test_no_entities_while_off(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Without speaker recognition there are no speaker entities and no prompt."""
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DEVICE_ID}_last_speaker") is None
    assert registry.async_get_entity_id("event", DOMAIN, f"{DEVICE_ID}_speaker") is None


async def test_prompt_names_the_speaker(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """The pipeline waits for the wake word speaker and tells the agent who speaks."""
    accept = _Accept()
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        speaker_display.client.push({"type": "voice.wake", "session": 5, "speaker_pending": True})
        await asyncio.sleep(0)
        assert not accept.started.is_set()
        # another session's result does not count
        speaker_display.client.push({"type": "voice.speaker", "session": 4, "stage": "wake", **MARTIN})
        speaker_display.client.push({"type": "voice.speaker", "session": 5, "stage": "wake", **MARTIN})
        await accept.started.wait()
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()
    assert accept.prompts == ["The person speaking is Martin (person.martin)."]


async def test_prompt_is_appended(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """A prompt start_conversation set stays and an unknown speaker is said explicitly."""
    accept = _Accept()
    _satellite(hass)._extra_system_prompt = "Ask about dinner."
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        # a session the controller started has no wake word to recognise
        speaker_display.client.push({"type": "voice.wake", "session": 6})
        await accept.started.wait()
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()
    assert accept.prompts == [f"Ask about dinner.\n{SPEAKER_UNKNOWN}"]


async def test_wait_times_out(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """A display that never answers only delays the pipeline a moment."""
    accept = _Accept()
    with (
        patch(f"{SATELLITE}.SPEAKER_WAIT", 0.01),
        patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn),
    ):
        speaker_display.client.push({"type": "voice.wake", "session": 7, "speaker_pending": True})
        await accept.started.wait()
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()
    assert accept.prompts == [SPEAKER_UNKNOWN]


async def test_newer_wake_replaces_a_waiting_one(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """Only the newest wake word starts a pipeline, the replaced one gives up after its wait."""
    accept = _Accept()
    with (
        patch(f"{SATELLITE}.SPEAKER_WAIT", 0.05),
        patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn),
    ):
        speaker_display.client.push({"type": "voice.wake", "session": 8, "speaker_pending": True})
        await asyncio.sleep(0)
        speaker_display.client.push({"type": "voice.wake", "session": 9, "speaker_pending": True})
        speaker_display.client.push({"type": "voice.speaker", "session": 8, "stage": "wake", **MARTIN})
        speaker_display.client.push({"type": "voice.speaker", "session": 9, "stage": "wake", "status": "unknown"})
        await accept.started.wait()
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done(wait_background_tasks=True)
    assert accept.prompts == [SPEAKER_UNKNOWN]


async def test_transcript_labels_the_session(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """The recognised text goes back to the display for its recent voices."""
    accept = _Accept()
    satellite = _satellite(hass)
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        speaker_display.client.push({"type": "voice.wake", "session": 11})
        await accept.started.wait()
        satellite.on_pipeline_event(
            PipelineEvent(PipelineEventType.STT_END, {"stt_output": {"text": "turn on the light"}})
        )
        await hass.async_block_till_done()
    assert ("speaker.recent.label", {"session": 11, "text": "turn on the light"}) in speaker_display.commands


async def test_ws_subscribe(
    hass: HomeAssistant,
    speaker_display: FakeDisplay,
    mock_config_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Enrollment progress and recognised speakers reach the panel."""
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/speakers/subscribe", "entry_id": "nope"})
    assert (await client.receive_json())["error"]["code"] == "not_found"
    await client.send_json_auto_id({"type": f"{DOMAIN}/speakers/subscribe", "entry_id": mock_config_entry.entry_id})
    assert (await client.receive_json())["success"]

    speaker_display.client.push({"type": "event", "event": "swipe"})
    speaker_display.client.push({"type": "speaker.enroll", "step": 1, "total": 6, "status": "recording"})
    speaker_display.client.push({"type": "event", "event": "speaker", **MARTIN})
    first = await client.receive_json()
    second = await client.receive_json()
    assert first["event"]["type"] == "speaker.enroll"
    assert first["event"]["step"] == 1
    assert second["event"]["name"] == "Martin"


async def test_ws_copy(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    display: FakeDisplay,
    second_display: tuple[FakeDisplay, MockConfigEntry],
    hass_ws_client: WebSocketGenerator,
) -> None:
    """A speaker and its recorded samples go to other displays under the same id."""
    other, other_entry = second_display
    display.command_results["speaker.list"] = {
        "speakers": [
            {
                "id": "id-martin",
                "name": "Martin",
                "person": None,
                "samples": [
                    {"id": "s1", "kind": "wake", "audio": True},
                    {"id": "s2", "kind": "free", "audio": False},
                ],
            }
        ]
    }
    display.command_results["speaker.sample.get"] = {"pcm_b64": "AAAA"}
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/speakers/copy",
            "source": init_integration.entry_id,
            "speaker_id": "id-martin",
            "targets": [other_entry.entry_id, init_integration.entry_id, "nope"],
        }
    )
    result = (await client.receive_json())["result"]["results"]
    assert result[other_entry.entry_id] == {"ok": True}
    assert result["nope"]["ok"] is False
    assert ("speaker.sample.get", {"speaker_id": "id-martin", "sample_id": "s1"}) in display.commands
    assert other.commands == [
        ("speaker.upsert", {"id": "id-martin", "name": "Martin", "person": None}),
        ("speaker.sample.put", {"speaker_id": "id-martin", "sample_id": "s1", "kind": "wake", "pcm_b64": "AAAA"}),
    ]

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/speakers/copy",
            "source": init_integration.entry_id,
            "speaker_id": "someone",
            "targets": [other_entry.entry_id],
        }
    )
    assert (await client.receive_json())["error"]["message"].startswith("The speaker is not on the source display")


async def test_wait_follows_the_display(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """The wait is the display's last embedding time plus some slack, never more than the cap."""
    satellite = _satellite(hass)
    assert satellite._speaker_wait() == 3.0
    speaker_display.client.push_state({"speaker.latency_ms": 700})
    assert satellite._speaker_wait() == pytest.approx(1.7)
    speaker_display.client.push_state({"speaker.latency_ms": 9000})
    assert satellite._speaker_wait() == 3.0


async def test_audio_end_during_the_wait(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """A short command that ends before the speaker is known still runs with what was said."""
    accept = _Accept()
    received: list[bytes] = []

    async def collect(satellite: Any, stream: AsyncIterable[bytes], **kwargs: Any) -> None:
        accept.prompts.append(satellite._extra_system_prompt)
        satellite._extra_system_prompt = None
        async for chunk in stream:
            received.append(chunk)
        accept.started.set()

    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", collect):
        speaker_display.client.push({"type": "voice.wake", "session": 21, "speaker_pending": True})
        await asyncio.sleep(0)
        speaker_display.client.push_binary(CHANNEL_AUDIO, b"\x01\x02")
        speaker_display.client.push({"type": "voice.audio_end"})
        speaker_display.client.push({"type": "voice.speaker", "session": 21, "stage": "wake", **MARTIN})
        await accept.started.wait()
    assert received == [b"\x01\x02"]
    assert accept.prompts[0].startswith("The person speaking is Martin (person.martin).")


async def test_subscription_survives_a_reload(
    hass: HomeAssistant,
    speaker_display: FakeDisplay,
    mock_config_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Turning speaker recognition on reloads the entry and the panel keeps getting progress."""
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/speakers/subscribe", "entry_id": mock_config_entry.entry_id})
    assert (await client.receive_json())["success"]
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    speaker_display.clients[-1].push({"type": "speaker.enroll", "step": 2, "total": 6, "status": "recording"})
    assert (await client.receive_json())["event"]["step"] == 2


ANNA = {"status": "identified", "speaker_id": "id-anna", "name": "Anna", "person": None}


def _tracker(hass: HomeAssistant) -> SpeakerTracker:
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    device: ShellyElevateIntegrationDevice = entry.runtime_data
    return device.speaker


def _voice_commands(hass: HomeAssistant) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def listener(event: Event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_VOICE_COMMAND, listener)
    return events


async def test_speaker_known_at_the_wake_stage(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """The sensor and the voice command event name the speaker before the command finished."""
    commands = _voice_commands(hass)
    accept = _Accept()
    satellite = _satellite(hass)
    sensor = entity_id(hass, "sensor", "last_speaker")
    event = entity_id(hass, "event", "speaker")
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        speaker_display.client.push({"type": "voice.wake", "session": 30, "speaker_pending": True})
        speaker_display.client.push({"type": "voice.speaker", "session": 30, "stage": "wake", "score": 0.6, **MARTIN})
        await accept.started.wait()
        state = hass.states.get(sensor)
        assert state.state == "Martin"
        assert state.attributes["stage"] == "wake"
        assert state.attributes["score"] == 0.6
        assert state.attributes["display"] == hass.config_entries.async_entries(DOMAIN)[0].title
        assert hass.states.get(entity_id(hass, "sensor", "speaker_confidence")).state == "60"

        satellite.on_pipeline_event(PipelineEvent(PipelineEventType.RUN_START, {"conversation_id": "c1"}))
        assert hass.states.get(sensor).attributes["conversation_id"] == "c1"
        satellite.on_pipeline_event(PipelineEvent(PipelineEventType.STT_END, {"stt_output": {"text": "lights on"}}))
        await hass.async_block_till_done()
        assert commands == [
            {
                "device_id": _tracker(hass)._device.device_entry_id,
                "text": "lights on",
                "status": "identified",
                "speaker_id": "id-martin",
                "name": "Martin",
                "person": "person.martin",
                "score": 0.6,
                "stage": "wake",
                "display": state.attributes["display"],
                "conversation_id": "c1",
                "calendar": None,
                "media_player": None,
                "language": None,
                "notes": None,
            }
        ]

        # the final stage agrees so the command is not announced again
        speaker_display.client.push({"type": "event", "event": "speaker", "session": 30, "score": 0.7, **MARTIN})
        await hass.async_block_till_done()
        assert len(commands) == 1
        assert hass.states.get(sensor).attributes["stage"] == "final"
        attrs = hass.states.get(event).attributes
        assert (attrs["text"], attrs["conversation_id"], attrs["stage"]) == ("lights on", "c1", "final")

        # another speaker in the final stage is announced again
        speaker_display.client.push({"type": "event", "event": "speaker", "session": 30, "score": 0.5, **ANNA})
        await hass.async_block_till_done()
        assert [(c["name"], c["stage"]) for c in commands] == [("Martin", "wake"), ("Anna", "final")]
        assert hass.states.get(sensor).state == "Anna"
        assert hass.states.get(sensor).attributes["person"] is None

        # a late result of an older session changes nothing and the event keeps the display fields only
        speaker_display.client.push({"type": "event", "event": "speaker", "session": 29, **MARTIN})
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == "Anna"
        assert "stage" not in hass.states.get(event).attributes
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()


async def test_follow_up_keeps_the_speaker(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """A follow up is not told the speaker is unknown and its final stage finds the turn by session."""
    accept = _Accept()
    satellite = _satellite(hass)
    tracker = _tracker(hass)
    speaker_display.command_results["voice.start"] = {"session": 41}
    satellite._extra_system_prompt = "Ask about dinner."
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        await satellite._async_listen_without_wake_word()
        await accept.started.wait()
        assert tracker.turn is not None
        assert tracker.turn.session == 41
        speaker_display.client.push({"type": "voice.audio_end"})
        speaker_display.client.push({"type": "event", "event": "speaker", "session": 41, **MARTIN})
        await hass.async_block_till_done()

        accept.started.clear()
        speaker_display.command_results["voice.start"] = {"session": 42}
        await satellite._async_continue_conversation()
        await accept.started.wait()
        assert tracker.turn.stage == "previous"
        assert tracker.turn.speaker_id == "id-martin"
        speaker_display.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()

        # an app that does not answer with the session: the next result is taken for the turn
        accept.started.clear()
        speaker_display.command_results["voice.start"] = {}
        await satellite._async_continue_conversation()
        await accept.started.wait()
        speaker_display.client.push({"type": "voice.audio_end"})
        speaker_display.client.push({"type": "event", "event": "speaker", "session": 43, "status": "unknown"})
        await hass.async_block_till_done()
    assert accept.prompts == [
        f"Ask about dinner.\n{SPEAKER_UNKNOWN}",
        "Ask about dinner.\nThe person speaking is Martin (person.martin).",
        "Ask about dinner.\nThe person speaking is Martin (person.martin).",
    ]
    assert (tracker.turn.session, tracker.turn.stage, tracker.turn.speaker_id) == (43, "final", None)


async def test_follow_up_without_speaker_recognition(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Without speaker recognition a follow up sends the prompt of its conversation again."""
    accept = _Accept()
    satellite = _satellite(hass)
    commands = _voice_commands(hass)
    satellite._extra_system_prompt = "Ask about dinner."
    with patch.object(ShellyElevateIntegrationAssistSatellite, "async_accept_pipeline_from_satellite", accept.fn):
        await satellite._async_listen_without_wake_word()
        await accept.started.wait()
        satellite.on_pipeline_event(PipelineEvent(PipelineEventType.STT_END, {"stt_output": {"text": "pasta"}}))
        init_integration.runtime_data.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()
        accept.started.clear()
        await satellite._async_continue_conversation()
        await accept.started.wait()
        init_integration.runtime_data.client.push({"type": "voice.audio_end"})
        await hass.async_block_till_done()
    assert accept.prompts == ["Ask about dinner.", "Ask about dinner."]
    assert [(c["text"], c["status"], c["stage"]) for c in commands] == [("pasta", "unknown", "none")]


async def test_tracker_edges(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """Results without a status, newer sessions, and a transcript without a turn."""
    tracker = _tracker(hass)
    commands = _voice_commands(hass)
    tracker.turn = None
    assert tracker.at() is None
    assert tracker.prompt() == SPEAKER_UNKNOWN
    tracker.on_transcript("hello")
    await hass.async_block_till_done()
    assert commands[-1]["stage"] == "none"

    tracker.turn = None
    tracker.start(None, continued=True)
    assert tracker.turn.stage == "none"
    tracker.start(5, continued=True)
    assert tracker.turn.stage == "none"
    tracker.set_session(4)
    assert tracker.turn.session == 5
    tracker.on_result({"session": 5, "status": "none"}, "wake")
    assert tracker.turn.stage == "none"
    # a result of a newer session that had no pipeline here becomes the turn
    tracker.on_result({"session": 6, "at": 1760000000000, **MARTIN}, "final")
    assert (tracker.turn.session, tracker.turn.name) == (6, "Martin")
    assert tracker.at() is not None and tracker.at().startswith("2025-10-09")
    tracker.on_conversation("c9")
    assert tracker.turn.conversation_id == "c9"
    tracker.turn = None
    tracker.on_conversation("c10")
    assert tracker.turn.conversation_id == "c10"

    tracker.profiles = None
    tracker.on_result({"session": 7, **MARTIN}, "wake")
    assert tracker.payload()["calendar"] is None
    assert tracker.prompt() == "The person speaking is Martin (person.martin)."

    # names come from the display: one short line in the prompt
    tracker.on_result({"session": 8, **MARTIN, "name": "Mar\ntin " + "x" * 100, "person": " person.m\n"}, "wake")
    assert tracker.prompt() == f"The person speaking is Mar tin {'x' * (NAME_MAX - 8)} (person.m)."
    tracker.on_result({"session": 9, **MARTIN, "name": " \n "}, "wake")
    assert tracker.prompt() == SPEAKER_UNKNOWN


async def test_late_result_before_the_follow_up_session(hass: HomeAssistant, speaker_display: FakeDisplay) -> None:
    """A late final result of the turn before does not keep a follow up from its own session."""
    tracker = _tracker(hass)
    commands = _voice_commands(hass)
    tracker.start(10)
    tracker.on_result({"session": 10, **MARTIN}, "final")
    tracker.on_conversation("c1")
    tracker.start(None, continued=True)
    # the final of session 10 again before voice.start answered with 11
    tracker.on_result({"session": 10, **MARTIN}, "final")
    tracker.set_session(11)
    assert tracker.turn.session == 11
    tracker.on_transcript("and tomorrow")
    tracker.on_result({"session": 11, **ANNA}, "final")
    await hass.async_block_till_done()
    assert (tracker.turn.conversation_id, tracker.turn.text, tracker.turn.name) == ("c1", "and tomorrow", "Anna")
    assert [(c["name"], c["text"]) for c in commands] == [("Martin", "and tomorrow"), ("Anna", "and tomorrow")]


async def test_profiles(
    hass: HomeAssistant,
    speaker_display: FakeDisplay,
    mock_config_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Profiles go into the prompt and the attributes and are dropped once no display has the speaker."""
    client = await hass_ws_client(hass)
    tracker = _tracker(hass)
    sensor = entity_id(hass, "sensor", "last_speaker")

    async def set_profile(speaker_id: str, **fields: Any) -> dict[str, Any]:
        await client.send_json_auto_id({"type": f"{DOMAIN}/speakers/profile_set", "speaker_id": speaker_id, **fields})
        return await client.receive_json()

    async def profiles() -> dict[str, Any]:
        await client.send_json_auto_id({"type": f"{DOMAIN}/speakers/profiles"})
        return (await client.receive_json())["result"]["profiles"]

    speaker_display.client.push({"type": "event", "event": "speaker", "session": 50, **MARTIN})
    await hass.async_block_till_done()
    result = await set_profile(
        "id-martin",
        calendar="calendar.martin",
        media_player="media_player.kitchen",
        language="de",
        notes="  likes\n  jazz ",
    )
    assert result["result"]["profile"] == {
        "calendar": "calendar.martin",
        "media_player": "media_player.kitchen",
        "language": "de",
        "notes": "likes jazz",
    }
    assert hass.states.get(sensor).attributes["calendar"] == "calendar.martin"
    assert tracker.prompt() == (
        "The person speaking is Martin (person.martin). Their calendar is calendar.martin, their media player "
        "is media_player.kitchen. Their preferred language is de. Notes: likes jazz"
    )
    # a profile of someone else does not touch the sensor
    assert (await set_profile("id-anna", media_player="media_player.office"))["success"]
    assert (await set_profile("id-martin", notes="tea"))["result"]["profile"] == {"notes": "tea"}
    assert hass.states.get(sensor).attributes["calendar"] is None
    assert not (await set_profile("id-martin", calendar="light.kitchen"))["success"]
    assert not (await set_profile("id-martin", notes="x" * (NOTES_MAX + 1)))["success"]

    # the display has martin only
    speaker_display.command_results["speaker.list"] = {"speakers": [{"id": "id-martin"}]}
    assert set(await profiles()) == {"id-martin"}
    assert (await set_profile("id-anna", media_player="media_player.office"))["success"]

    # a display that does not answer keeps everything
    speaker_display.command_errors["speaker.list"] = ShellyElevateIntegrationCommandError("busy")
    assert set(await profiles()) == {"id-martin", "id-anna"}
    # a legacy or voiceless display has no speakers
    with patch.object(ShellyElevateIntegrationDevice, "legacy", new_callable=PropertyMock, return_value=True):
        assert await profiles() == {}
    assert (await set_profile("id-martin", notes="tea"))["success"]
    # an app without speaker recognition has none either
    speaker_display.command_errors["speaker.list"] = ShellyElevateIntegrationUnsupportedError("off")
    assert await profiles() == {}
    assert (await set_profile("id-martin", notes="tea"))["success"]
    speaker_display.command_errors["speaker.list"] = ShellyElevateIntegrationCommandError("unknown_action", "x")
    assert await profiles() == {}

    # no fields remove the profile
    assert (await set_profile("id-martin", notes="tea"))["success"]
    assert (await set_profile("id-martin", calendar=None, notes=""))["result"]["profile"] == {}
    # a display that is not loaded may still have the speaker
    assert (await set_profile("id-martin", notes="tea"))["success"]
    MockConfigEntry(domain=DOMAIN, title="Offline", unique_id="offline", data=dict(mock_config_entry.data)).add_to_hass(
        hass
    )
    assert set(await profiles()) == {"id-martin"}


async def test_profiles_storage(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    """Profiles load once from storage and their fields are cleaned."""
    hass_storage[STORAGE_KEY] = {"version": 1, "key": STORAGE_KEY, "data": {"profiles": {"a": {"notes": "x"}}}}
    store = await async_get_speaker_profiles(hass)
    assert await async_get_speaker_profiles(hass) is store
    assert store.get("a") == {"notes": "x"}
    assert store.get("b") == {}
    assert store.get(None) == {}
    assert store.put("a", {"notes": "y" * 300, "calendar": 5, "language": " "}) == {"notes": "y" * NOTES_MAX}
    assert store.prune({"a"}) == []
