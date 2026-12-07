"""Thermostat."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate import (
    ATTR_CURRENT_HUMIDITY,
    ATTR_CURRENT_TEMPERATURE,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.shellyelevateintegration.api import ShellyElevateIntegrationCommandError
from custom_components.shellyelevateintegration.const import (
    OPT_THERMOSTAT,
    OPT_THERMOSTAT_MIN_CYCLE,
    OPT_THERMOSTAT_MODE,
    OPT_THERMOSTAT_RELAY,
    OPT_THERMOSTAT_SENSOR,
    OPT_THERMOSTAT_SWITCHES,
    OPT_THERMOSTAT_TOLERANCE,
)

from .common import FakeDisplay, entity_id

SENSOR = "sensor.living_room_temperature"
HEATER = "switch.floor_heater"
BOOST = "input_boolean.boost"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> str | None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={OPT_THERMOSTAT: True, OPT_THERMOSTAT_RELAY: "0", OPT_THERMOSTAT_TOLERANCE: 0.3, **options}
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return er.async_get(hass).async_get_entity_id(
        CLIMATE_DOMAIN, "shellyelevateintegration", "shellyelevate-4a2f_thermostat"
    )


async def _call(hass: HomeAssistant, service: str, climate: str, **data: Any) -> None:
    await hass.services.async_call(CLIMATE_DOMAIN, service, {ATTR_ENTITY_ID: climate, **data}, blocking=True)
    await hass.async_block_till_done()


def _relay_commands(display: FakeDisplay) -> list[bool]:
    return [params["on"] for action, params in display.commands if action == "relay.set"]


def _relay_pairs(display: FakeDisplay) -> list[tuple[int, bool]]:
    return [(params["index"], params["on"]) for action, params in display.commands if action == "relay.set"]


async def test_heating(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """The relay heats until the target is reached."""
    climate = await _setup(hass, mock_config_entry)
    state = hass.states.get(climate)
    assert state.state == HVACMode.OFF
    assert state.attributes[ATTR_CURRENT_TEMPERATURE] == 21.4
    assert state.attributes[ATTR_CURRENT_HUMIDITY] == 45.2
    assert state.attributes[ATTR_HVAC_ACTION] == HVACAction.OFF
    assert state.attributes["temperature_sensor"] == "display"
    assert state.attributes["relays"] == [1]

    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 23, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_commands(display) == [True]
    assert hass.states.get(climate).attributes[ATTR_HVAC_ACTION] == HVACAction.IDLE
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING

    # inside the tolerance nothing happens
    display.client.push_state({"temperature": 23.1})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True]
    display.client.push_state({"temperature": 23.4})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]

    await _call(hass, "turn_off", climate)
    assert _relay_commands(display) == [True, False, False]
    assert hass.states.get(climate).state == HVACMode.OFF
    # off means hands off
    display.client.push_state({"temperature": 15.0})
    await hass.async_block_till_done()
    assert len(_relay_commands(display)) == 3

    display.client.push_state({"relay.0": False})
    await hass.async_block_till_done()
    await _call(hass, "turn_on", climate)
    assert hass.states.get(climate).state == HVACMode.HEAT
    assert _relay_commands(display)[-1] is True


async def test_multiple_relays(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """All picked relays switch together and only the ones that differ get a command."""
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_RELAY: ["0", "1"]})
    assert hass.states.get(climate).attributes["relays"] == [1, 2]
    display.client.push_state({"relay.1": False})
    await hass.async_block_till_done()

    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 23, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_pairs(display) == [(0, True), (1, True)]
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    # relay 2 still reports off so only it is switched again
    assert _relay_pairs(display)[2:] == [(1, True)]
    assert hass.states.get(climate).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING
    display.client.push_state({"relay.1": True})
    await hass.async_block_till_done()
    assert len(_relay_pairs(display)) == 3

    display.client.push_state({"temperature": 23.4})
    await hass.async_block_till_done()
    assert _relay_pairs(display)[3:] == [(0, False), (1, False)]
    await _call(hass, "turn_off", climate)
    assert _relay_pairs(display)[5:] == [(0, False), (1, False)]


async def test_multiple_relays_failsafe(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry
) -> None:
    """A lost reading switches off only the relays that are on."""
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_RELAY: ["0", "1"]})
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 25, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": False, "relay.1": True})
    await hass.async_block_till_done()
    display.client.push_state({"temperature": None})
    await hass.async_block_till_done()
    assert _relay_pairs(display)[-1] == (1, False)


async def test_cooling(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """In cool mode the relay runs above the target."""
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_MODE: "cool"})
    assert hass.states.get(climate).attributes["hvac_modes"] == [HVACMode.OFF, HVACMode.COOL]
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 20, ATTR_HVAC_MODE: HVACMode.COOL})
    assert _relay_commands(display) == [True]
    display.client.push_state({"relay.0": True, "temperature": 19.5})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]
    display.client.push_state({"temperature": 25.0, "relay.0": True})
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes[ATTR_HVAC_ACTION] == HVACAction.COOLING


async def test_external_sensor(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """Another temperature sensor can be the source, in any unit."""
    hass.states.async_set(SENSOR, "18.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SENSOR: SENSOR})
    state = hass.states.get(climate)
    assert state.attributes[ATTR_CURRENT_TEMPERATURE] == 18.0
    assert state.attributes["temperature_sensor"] == SENSOR

    hass.states.async_set(SENSOR, "77", {ATTR_UNIT_OF_MEASUREMENT: "°F"})
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes[ATTR_CURRENT_TEMPERATURE] == 25.0
    for value, attributes in (("warm", {ATTR_UNIT_OF_MEASUREMENT: "°C"}), ("20", {}), ("unavailable", {})):
        hass.states.async_set(SENSOR, value, attributes)
        await hass.async_block_till_done()
        assert hass.states.get(climate).attributes[ATTR_CURRENT_TEMPERATURE] is None
    await _call(hass, "set_hvac_mode", climate, **{ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_commands(display) == []
    # the display is away: the sensor still updates but nothing is switched
    display.client.set_available(False)
    hass.states.async_set(SENSOR, "10", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await hass.async_block_till_done()
    assert _relay_commands(display) == []


async def test_sensor_lost_switches_off(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """A running relay is switched off once when the temperature goes missing, ignoring the minimum cycle."""
    hass.states.async_set(SENSOR, "18.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SENSOR: SENSOR, OPT_THERMOSTAT_MIN_CYCLE: 300})
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 21, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True]

    hass.states.async_set(SENSOR, "unavailable", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]
    # once the relay reports off the failsafe is done while the reading stays missing
    display.client.push_state({"relay.0": False})
    hass.states.async_set(SENSOR, "unknown", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]
    # a relay switched on by hand afterwards is left alone
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]

    # regulation resumes with the next reading, after the minimum cycle
    display.client.push_state({"relay.0": False})
    hass.states.async_set(SENSOR, "18.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False, True]


async def test_sensor_lost_retries_until_off(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The failsafe tries again on every update until the relay reports off, also within the minimum cycle."""
    hass.states.async_set(SENSOR, "18.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SENSOR: SENSOR, OPT_THERMOSTAT_MIN_CYCLE: 300})
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 21, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()

    display.command_errors["relay.set"] = ShellyElevateIntegrationCommandError("busy")
    hass.states.async_set(SENSOR, "unavailable", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]
    assert "could not switch relay 1" in caplog.text

    # the command failed: the next update tries again
    del display.command_errors["relay.set"]
    hass.states.async_set(SENSOR, "unknown", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False, False]
    # the relay still reports on: the next update tries again
    hass.states.async_set(SENSOR, "unavailable", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False, False, False]

    display.client.push_state({"relay.0": False})
    hass.states.async_set(SENSOR, "unknown", {})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False, False, False]
    # warned once per lost reading, not on every retry
    assert caplog.text.count("no temperature from") == 1


async def test_sensor_lost_one_command_at_a_time(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry
) -> None:
    """Updates while the off command is still on its way do not send another one."""
    hass.states.async_set(SENSOR, "18.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SENSOR: SENSOR})
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 21, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()

    answer = asyncio.Event()
    sent: list[bool] = []
    command = display.client.command

    async def slow(action: str, /, **params: Any) -> dict[str, Any]:
        if action == "relay.set":
            sent.append(params["on"])
            await answer.wait()
        return await command(action, **params)

    display.client.command = slow  # type: ignore[method-assign]
    for value in ("unavailable", "unknown", "unavailable"):
        hass.states.async_set(SENSOR, value, {})
        await asyncio.sleep(0)
    assert sent == [False]
    answer.set()
    await hass.async_block_till_done()
    display.client.push_state({"relay.0": False})
    hass.states.async_set(SENSOR, "unknown", {})
    await hass.async_block_till_done()
    assert sent == [False]


async def test_display_temperature_lost(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry
) -> None:
    """The display's own sensor going missing switches the relay off too."""
    climate = await _setup(hass, mock_config_entry)
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 25, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    display.client.push_state({"temperature": None})
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]


async def test_min_cycle(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """The relay does not switch again before the minimum cycle time."""
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_MIN_CYCLE: 300})
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 23, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    display.client.push_state({"temperature": 24.0})
    await hass.async_block_till_done()
    display.client.push_state({"temperature": 24.5})  # a pending retry is replaced
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True]
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True, False]


async def test_unavailable_display(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry
) -> None:
    """Nothing is switched while the display is away; a failing switch is only logged."""
    climate = await _setup(hass, mock_config_entry)
    display.command_errors["relay.set"] = ShellyElevateIntegrationCommandError("busy")
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 25, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_commands(display) == [True]
    display.client.set_available(False)
    await hass.async_block_till_done()
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 26})
    await hass.services.async_call(
        CLIMATE_DOMAIN, "set_hvac_mode", {ATTR_ENTITY_ID: climate, ATTR_HVAC_MODE: HVACMode.OFF}, blocking=False
    )
    await hass.async_block_till_done()
    assert _relay_commands(display) == [True]


async def test_restore(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """Mode and target survive a restart."""
    mock_restore_cache(
        hass, [State("climate.shelly_wall_display_x2_thermostat", HVACMode.HEAT, {ATTR_TEMPERATURE: 19.5})]
    )
    climate = await _setup(hass, mock_config_entry)
    state = hass.states.get(climate)
    assert state.state == HVACMode.HEAT
    assert state.attributes[ATTR_TEMPERATURE] == 19.5


@pytest.mark.parametrize(
    ("options", "capabilities"),
    [
        ({OPT_THERMOSTAT_RELAY: "3"}, {}),
        ({OPT_THERMOSTAT_RELAY: ["2", "3"]}, {}),
        ({}, {"temperature": False}),
        ({OPT_THERMOSTAT: False}, {}),
    ],
)
async def test_no_thermostat(
    hass: HomeAssistant,
    display: FakeDisplay,
    mock_config_entry: MockConfigEntry,
    options: dict[str, Any],
    capabilities: dict[str, Any],
) -> None:
    """No thermostat without its relay, without a temperature source or when it is off."""
    display.info["capabilities"] |= capabilities
    assert await _setup(hass, mock_config_entry, **options) is None


async def test_humidity_unknown(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """Missing readings are unknown."""
    del display.state["humidity"]
    del display.state["temperature"]
    climate = await _setup(hass, mock_config_entry)
    state = hass.states.get(climate)
    assert state.attributes.get(ATTR_CURRENT_HUMIDITY) is None
    assert state.attributes.get(ATTR_CURRENT_TEMPERATURE) is None
    await _call(hass, "set_hvac_mode", climate, **{ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_commands(display) == []
    assert entity_id(hass, CLIMATE_DOMAIN, "thermostat") == climate


def _mock_switches(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Turn on and off of the switch and input_boolean domains, recorded as (service, entity)."""
    recorded: list[tuple[str, str]] = []

    async def record(call: Any) -> None:
        recorded.append((call.service, call.data[ATTR_ENTITY_ID]))

    for domain in ("switch", "input_boolean"):
        for service in ("turn_on", "turn_off"):
            hass.services.async_register(domain, service, record)
    return recorded


async def test_switches(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """Entities of any integration switch along with the relays and only the ones that differ get a call."""
    hass.states.async_set(HEATER, "off")
    hass.states.async_set(BOOST, "on")
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SWITCHES: [HEATER, BOOST]})
    calls = _mock_switches(hass)
    assert hass.states.get(climate).attributes["switches"] == [HEATER, BOOST]

    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 23, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert _relay_commands(display) == [True]
    assert calls == [("turn_on", HEATER)]
    display.client.push_state({"relay.0": True})
    await hass.async_block_till_done()
    # the heater does not report on yet so the thermostat is not fully on and asks again
    assert calls == [("turn_on", HEATER), ("turn_on", HEATER)]
    hass.states.async_set(HEATER, "on")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING
    assert len(calls) == 2

    display.client.push_state({"temperature": 23.4})
    await hass.async_block_till_done()
    assert calls[2:] == [("turn_off", HEATER), ("turn_off", BOOST)]
    await _call(hass, "turn_off", climate)
    # off switches everything off once whatever it reports
    assert calls[4:] == [("turn_off", HEATER), ("turn_off", BOOST)]


async def test_switches_only(hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry) -> None:
    """A display without relays (the D1) can still be a thermostat for other switches."""
    display.info["capabilities"] |= {"relays": 0, "inputs": 0, "optional_relays_from": None}
    hass.states.async_set(HEATER, "off")
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_RELAY: [], OPT_THERMOSTAT_SWITCHES: [HEATER]})
    calls = _mock_switches(hass)
    assert hass.states.get(climate).attributes["relays"] == []
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 23, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert calls == [("turn_on", HEATER)]
    assert _relay_commands(display) == []


async def test_switches_display_lost(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry
) -> None:
    """Without the display its reading is gone so the switches go off and its relays are left alone."""
    hass.states.async_set(HEATER, "off")
    climate = await _setup(hass, mock_config_entry, **{OPT_THERMOSTAT_SWITCHES: [HEATER]})
    calls = _mock_switches(hass)
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 25, ATTR_HVAC_MODE: HVACMode.HEAT})
    display.client.push_state({"relay.0": True})
    hass.states.async_set(HEATER, "on")
    await hass.async_block_till_done()
    relays, switched = len(_relay_commands(display)), len(calls)
    assert calls[-1] == ("turn_on", HEATER)

    display.client.set_available(False)
    await hass.async_block_till_done()
    assert calls[switched:] == [("turn_off", HEATER)]
    assert len(_relay_commands(display)) == relays
    hass.states.async_set(HEATER, "off")
    await hass.async_block_till_done()
    assert len(calls) == switched + 1


async def test_switches_external_sensor_without_display(
    hass: HomeAssistant, display: FakeDisplay, mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """With another sensor the switches keep regulating while the display is away, a failing call is only logged."""
    hass.states.async_set(SENSOR, "22.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    hass.states.async_set(HEATER, "off")
    climate = await _setup(
        hass,
        mock_config_entry,
        **{OPT_THERMOSTAT_SENSOR: SENSOR, OPT_THERMOSTAT_SWITCHES: [HEATER, "fan.missing"]},
    )
    calls = _mock_switches(hass)
    await _call(hass, "set_temperature", climate, **{ATTR_TEMPERATURE: 21, ATTR_HVAC_MODE: HVACMode.HEAT})
    assert calls == []
    display.client.set_available(False)
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "19.0", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await hass.async_block_till_done()
    assert calls == [("turn_on", HEATER)]
    assert _relay_commands(display) == []
    assert "could not switch fan.missing" in caplog.text
