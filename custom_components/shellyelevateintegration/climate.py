"""Thermostat: relays of the display and any other switches regulated on a temperature sensor.

The control loop runs in Home Assistant (like the generic thermostat). The temperature comes from
the display's own sensor unless another temperature sensor is selected in the options. Besides the
display's relays it can switch entities of any integration (switches, lights, fans, helpers).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityDescription
from homeassistant.components.climate.const import ATTR_HVAC_MODE, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback, split_entity_id
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    DEFAULT_THERMOSTAT_MAX_TEMP,
    DEFAULT_THERMOSTAT_MIN_TEMP,
    DEFAULT_THERMOSTAT_TOLERANCE,
    OPT_THERMOSTAT,
    OPT_THERMOSTAT_MAX_TEMP,
    OPT_THERMOSTAT_MIN_CYCLE,
    OPT_THERMOSTAT_MIN_TEMP,
    OPT_THERMOSTAT_MODE,
    OPT_THERMOSTAT_RELAY,
    OPT_THERMOSTAT_SENSOR,
    OPT_THERMOSTAT_SWITCHES,
    OPT_THERMOSTAT_TOLERANCE,
)
from .device import ShellyElevateIntegrationConfigEntry, ShellyElevateIntegrationDevice
from .entity import ShellyElevateIntegrationEntity, ShellyElevateIntegrationEntityDescription

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0
DEFAULT_TARGET = 21.0


@dataclass(frozen=True, kw_only=True)
class ShellyElevateIntegrationClimateDescription(ShellyElevateIntegrationEntityDescription, ClimateEntityDescription):
    """Climate description."""


async def async_setup_entry(
    hass: HomeAssistant, entry: ShellyElevateIntegrationConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the thermostat when it is enabled in the options."""
    device = entry.runtime_data
    relays = device.info.capabilities.relays
    if entry.options.get(OPT_THERMOSTAT) and relays:
        for relay in thermostat_relays(entry.options):
            if relay >= relays:
                _LOGGER.warning("%s: thermostat relay %s does not exist", entry.title, relay + 1)
    async_add_entities(create_entities(device))


def thermostat_relays(options: Mapping[str, Any]) -> list[int]:
    """Relay indexes of the thermostat, older entries hold a single one."""
    value = options.get(OPT_THERMOSTAT_RELAY, "0")
    values = value if isinstance(value, list) else [value]
    return sorted({int(item) for item in values})


def thermostat_switches(options: Mapping[str, Any]) -> list[str]:
    """Entity ids the thermostat switches besides the relays."""
    value = options.get(OPT_THERMOSTAT_SWITCHES) or []
    return list(dict.fromkeys(value if isinstance(value, list) else [value]))


def create_entities(device: ShellyElevateIntegrationDevice) -> list[ClimateEntity]:
    """The thermostat if it is enabled, has something to switch and a temperature source."""
    options = device.entry.options
    caps = device.info.capabilities
    relays = [relay for relay in thermostat_relays(options) if relay < caps.relays]
    switches = thermostat_switches(options)
    if not options.get(OPT_THERMOSTAT) or not (relays or switches):
        return []
    if not options.get(OPT_THERMOSTAT_SENSOR) and not caps.temperature:
        return []
    return [ShellyElevateIntegrationThermostat(device, relays, switches, dict(options))]


class ShellyElevateIntegrationThermostat(ShellyElevateIntegrationEntity, ClimateEntity, RestoreEntity):
    """Switches display relays and other switches to keep the target temperature."""

    entity_description: ShellyElevateIntegrationClimateDescription

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
    )

    def __init__(
        self, device: ShellyElevateIntegrationDevice, relays: list[int], switches: list[str], options: dict[str, Any]
    ) -> None:
        """Initialize."""
        super().__init__(
            device,
            ShellyElevateIntegrationClimateDescription(
                key="thermostat",
                translation_key="thermostat",
                state_keys=("temperature", "humidity", *(f"relay.{relay}" for relay in relays)),
            ),
        )
        self._relays = relays
        self._relay_keys = [f"relay.{relay}" for relay in relays]
        self._switches = switches
        self._sensor: str | None = options.get(OPT_THERMOSTAT_SENSOR) or None
        self._active_mode = HVACMode.COOL if options.get(OPT_THERMOSTAT_MODE) == HVACMode.COOL else HVACMode.HEAT
        self._tolerance = float(options.get(OPT_THERMOSTAT_TOLERANCE, DEFAULT_THERMOSTAT_TOLERANCE))
        self._min_cycle = timedelta(seconds=float(options.get(OPT_THERMOSTAT_MIN_CYCLE, 0)))
        self._attr_min_temp = float(options.get(OPT_THERMOSTAT_MIN_TEMP, DEFAULT_THERMOSTAT_MIN_TEMP))
        self._attr_max_temp = float(options.get(OPT_THERMOSTAT_MAX_TEMP, DEFAULT_THERMOSTAT_MAX_TEMP))
        self._attr_hvac_modes = [HVACMode.OFF, self._active_mode]
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_native_target_temperature = DEFAULT_TARGET
        self._external_temp: float | None = None
        self._last_switch: datetime | None = None
        # relay off command of the failsafe while the temperature is missing
        self._failsafe_task: asyncio.Task[None] | None = None
        # the relay reported off after the failsafe so it is done until the next reading
        self._failsafe_off = False
        self._cancel_retry: Any = None

    # ---------------------------------------------------------------- lifecycle

    async def async_added_to_hass(self) -> None:
        """Restore target/mode and follow the temperature source."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            if last.state in self._attr_hvac_modes:
                self._attr_hvac_mode = HVACMode(last.state)
            if (target := last.attributes.get(ATTR_TEMPERATURE)) is not None:
                # the state holds it in the unit of the system
                self._attr_native_target_temperature = TemperatureConverter.convert(
                    float(target), self.hass.config.units.temperature_unit, UnitOfTemperature.CELSIUS
                )
        if self._sensor is not None:
            self._external_temp = self._read_sensor()
            self.async_on_remove(async_track_state_change_event(self.hass, self._sensor, self._on_sensor))
        if self._switches:
            self.async_on_remove(async_track_state_change_event(self.hass, self._switches, self._on_switch))
            self.async_on_remove(self.device.async_add_availability_listener(self._on_availability))
        self.async_on_remove(self._cancel_pending_retry)
        self._control()

    @callback
    def _cancel_pending_retry(self) -> None:
        if self._cancel_retry is not None:
            self._cancel_retry()
            self._cancel_retry = None

    # ---------------------------------------------------------------- state

    @property
    def native_current_temperature(self) -> float | None:
        """Temperature of the selected source."""
        if self._sensor is not None:
            return self._external_temp
        if not self.device.available:
            # the last reading of a display that is gone is stale
            return None
        value = self.device.state.get("temperature")
        return None if value is None else float(value)

    @property
    def current_humidity(self) -> float | None:
        """Humidity measured by the display."""
        value = self.device.state.get("humidity")
        return None if value is None else float(value)

    @property
    def hvac_action(self) -> HVACAction:
        """What the relay is doing."""
        if self._attr_hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        if not self._any_on:
            return HVACAction.IDLE
        return HVACAction.COOLING if self._active_mode == HVACMode.COOL else HVACAction.HEATING

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Which sensor, relays and switches are used."""
        return {
            "temperature_sensor": self._sensor or "display",
            "relays": [relay + 1 for relay in self._relays],
            "switches": self._switches,
        }

    def _relay_on(self, relay: int) -> bool:
        return bool(self.device.state.get(f"relay.{relay}"))

    def _switch_on(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_ON

    @property
    def _states(self) -> list[bool]:
        # relays of a display that is gone are left out as their state is stale and they cannot be switched
        relays = [self._relay_on(relay) for relay in self._relays] if self.device.available else []
        return relays + [self._switch_on(entity_id) for entity_id in self._switches]

    @property
    def _any_on(self) -> bool:
        return any(self._states)

    @property
    def _all_on(self) -> bool:
        return all(self._states)

    # ---------------------------------------------------------------- inputs

    def _read_sensor(self) -> float | None:
        assert self._sensor is not None
        state = self.hass.states.get(self._sensor)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            value = float(state.state)
        except ValueError:
            _LOGGER.warning("%s is not a number: %s", self._sensor, state.state)
            return None
        # The loop works in °C; a °F sensor (or HA on US units) must be converted.
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit not in TemperatureConverter.VALID_UNITS:
            _LOGGER.warning("%s has no temperature unit (%s); ignoring it", self._sensor, unit)
            return None
        return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)

    @callback
    def _on_sensor(self, event: Event[EventStateChangedData]) -> None:
        self._external_temp = self._read_sensor()
        self._control()
        self.async_write_ha_state()

    @callback
    def _on_availability(self) -> None:
        # the switches keep running without the display so a lost display reading must stop them
        if not self.device.available:
            self._control()

    @callback
    def _on_switch(self, event: Event[EventStateChangedData]) -> None:
        self._control()
        self.async_write_ha_state()

    @callback
    def _handle_state(self, changes: dict[str, Any]) -> None:
        if not changes or "temperature" in changes or any(key in changes for key in self._relay_keys):
            self._control()
        super()._handle_state(changes)

    # ---------------------------------------------------------------- actions

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the target temperature (and optionally the mode)."""
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            self._set_mode(HVACMode(mode))
        if (target := kwargs.get(ATTR_TEMPERATURE)) is not None:
            self._attr_native_target_temperature = float(target)
        self._control(force=True)
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Turn regulation on or off (off also switches the relay off)."""
        self._set_mode(hvac_mode)
        self._control(force=True)
        self.async_write_ha_state()

    @callback
    def _set_mode(self, mode: HVACMode) -> None:
        """Change the mode; turning regulation off switches everything off once."""
        previous, self._attr_hvac_mode = self._attr_hvac_mode, mode
        # Unconditionally: the state may not show yet that our last command switched it on.
        if mode == HVACMode.OFF and previous != HVACMode.OFF:
            self._switch(False)

    async def async_turn_on(self) -> None:
        """Start regulating."""
        await self.async_set_hvac_mode(self._active_mode)

    async def async_turn_off(self) -> None:
        """Stop regulating."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    # ---------------------------------------------------------------- control loop

    @callback
    def _control(self, *, force: bool = False) -> None:
        """Decide whether the relays and switches should be on and switch them if needed."""
        if not self.device.available and not self._switches:
            return
        if self._attr_hvac_mode == HVACMode.OFF:
            # Off means hands off: the relay stays usable as a normal switch.
            return
        temp, target = self.native_current_temperature, self._attr_native_target_temperature
        if temp is None:
            self._failsafe()
            return
        self._failsafe_task = None
        self._failsafe_off = False
        # only ever set from a float
        assert target is not None
        if self._active_mode == HVACMode.HEAT:
            want = True if temp <= target - self._tolerance else False if temp >= target + self._tolerance else None
        else:
            want = True if temp >= target + self._tolerance else False if temp <= target - self._tolerance else None
        if want is None or (self._all_on if want else not self._any_on):
            return
        if not force and self._last_switch is not None and self._min_cycle:
            wait = (self._last_switch + self._min_cycle - dt_util.utcnow()).total_seconds()
            if wait > 0:
                # respect the minimum cycle time, then re-evaluate
                self._cancel_pending_retry()
                self._cancel_retry = async_call_later(self.hass, wait, self._retry)
                return
        self._switch(want, changed_only=True)

    @callback
    def _failsafe(self) -> None:
        # without a reading the relay must not keep heating or cooling
        # it is switched off ignoring the minimum cycle and every update retries until it reports off
        if self._failsafe_off:
            return
        if not self._any_on:
            # done only when the failsafe itself switched them off
            self._failsafe_off = self._failsafe_task is not None
            return
        if self._failsafe_task is not None and not self._failsafe_task.done():
            return
        if self._failsafe_task is None:
            _LOGGER.warning(
                "%s: no temperature from %s, switching %s off",
                self.device.entry.title,
                self._sensor or "the display",
                ", ".join([*(f"relay {relay + 1}" for relay in self._relays), *self._switches]),
            )
        self._cancel_pending_retry()
        self._failsafe_task = self._switch(False, changed_only=True)

    @callback
    def _retry(self, _now: datetime) -> None:
        self._cancel_retry = None
        self._control()

    @callback
    def _switch(self, on: bool, *, changed_only: bool = False) -> asyncio.Task[None]:
        self._last_switch = dt_util.utcnow()
        # changed_only skips what already reports the wanted state
        relays = [r for r in self._relays if not changed_only or self._relay_on(r) != on]
        if not self.device.available:
            relays = []
        switches = [e for e in self._switches if not changed_only or self._switch_on(e) != on]

        async def _run() -> None:
            for relay in relays:
                try:
                    await self.device.async_command("relay.set", index=relay, on=on)
                except Exception:
                    _LOGGER.warning("%s: could not switch relay %s", self.device.entry.title, relay + 1)
            for entity_id in switches:
                try:
                    await self.hass.services.async_call(
                        split_entity_id(entity_id)[0],
                        SERVICE_TURN_ON if on else SERVICE_TURN_OFF,
                        {ATTR_ENTITY_ID: entity_id},
                        blocking=True,
                    )
                except Exception:
                    _LOGGER.warning("%s: could not switch %s", self.device.entry.title, entity_id)

        return self.device.entry.async_create_background_task(self.hass, _run(), "thermostat switches")
