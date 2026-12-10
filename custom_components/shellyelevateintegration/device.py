"""Runtime object for one Shelly Wall Display."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo as HADeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .api import DEFAULT_NAME, ShellyElevateIntegrationApi, ShellyElevateIntegrationError
from .api.app_schema import app_schema
from .api.base import base_url
from .api.legacy_schema import LEGACY_CAPS, LEGACY_SCHEMA
from .api.models import DeviceInfo, SettingDef, SettingsWrite
from .api.visibility import VisibilityEvaluator, condition_holds
from .const import CONF_NAME, DOMAIN, EVENT_SHELLY_ELEVATE, MANUFACTURER, SIGNAL_SETTINGS_CHANGED, SIGNAL_SPEAKER
from .features import FEATURE_KEYS, SCHEMA_LOADED
from .speakers import STAGE_FINAL, STAGE_WAKE, TURN_KEY, SpeakerTracker

if TYPE_CHECKING:
    from .adb.manager import AdbManager
    from .ha_login import DisplayLogin
    from .image import ShellyElevateIntegrationScreenshot
    from .permissions import PermissionGuard
    from .settings.backups import BackupManager

_LOGGER = logging.getLogger(__name__)

type ShellyElevateIntegrationConfigEntry = ConfigEntry[ShellyElevateIntegrationDevice]


@dataclass
class _Listeners:
    state: set[Callable[[dict[str, Any]], None]] = field(default_factory=set)
    message: set[Callable[[dict[str, Any]], None]] = field(default_factory=set)
    availability: set[Callable[[], None]] = field(default_factory=set)


class ShellyElevateIntegrationDevice:
    """Glue between an API client and the Home Assistant entities."""

    def __init__(
        self, hass: HomeAssistant, entry: ShellyElevateIntegrationConfigEntry, client: ShellyElevateIntegrationApi
    ) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self.client = client
        self._listeners = _Listeners()
        self._unsubs: list[Callable[[], None]] = []
        self.backups: BackupManager | None = None
        self.adb: AdbManager | None = None
        self.permissions: PermissionGuard | None = None
        self.ha_login: DisplayLogin | None = None
        self.screenshot_entity: ShellyElevateIntegrationScreenshot | None = None
        self.voice_enabled = False
        """Voice can run through this integration (microphone and the Assist pipeline stack)."""
        self.device_entry_id: str | None = None
        self._schema: list[SettingDef] | None = None
        self.speaker = SpeakerTracker(self)
        """Who speaks in the current voice turn."""

    # ---------------------------------------------------------------- properties

    @property
    def info(self) -> DeviceInfo:
        """Device info (only valid after setup)."""
        assert self.client.info is not None
        return self.client.info

    @property
    def device_id(self) -> str:
        """Stable device id: the id the entry was paired with."""
        return self.entry.unique_id or self.info.device_id

    @property
    def available(self) -> bool:
        """Whether the display is reachable."""
        return self.client.connected

    @property
    def state(self) -> dict[str, Any]:
        """Current flat state."""
        return self.client.state

    @property
    def settings(self) -> dict[str, Any]:
        """Cached settings."""
        return self.client.settings

    @property
    def legacy(self) -> bool:
        """Whether this is a legacy (pre-v1) app."""
        return self.client.legacy

    @property
    def schema(self) -> list[SettingDef] | None:
        """The cached settings schema (fetched with async_get_schema)."""
        return self._schema

    @property
    def capabilities(self) -> dict[str, Any]:
        """Capabilities as `requires` of the schema refers to them (with keys this version does not know)."""
        caps = self.info.capabilities.as_dict()
        caps.pop("optional_relays_from", None)
        if not self.legacy:
            caps.update(self.info.reported_capabilities)
        return caps

    @property
    def known_caps(self) -> frozenset[str]:
        """Capabilities the display reports; `requires` on any other one counts as met.

        Every key a v1 display sends is known, also one this version does not know, so a capability
        it reports as false fails like on the display. The legacy client derives a few from the model.
        """
        return LEGACY_CAPS if self.legacy else frozenset(self.info.reported_capabilities)

    def visibility(self) -> VisibilityEvaluator:
        """Visibility of the settings with the current values (build a new one after changes)."""
        schema = self._schema
        if not schema:
            # not fetched yet or the display had none: the rules the app itself uses
            schema = (
                [SettingDef.from_dict(item) for item in LEGACY_SCHEMA]
                if self.legacy
                else app_schema(set(self.settings))
            )
        # legacy displays may report values as strings
        return VisibilityEvaluator(schema, self.settings, self.capabilities, self.known_caps, loose=self.legacy)

    def setting_visible(self, key: str) -> bool:
        """Whether the display has the setting and it can take effect right now (as the panel shows it).

        Entities of a setting are available while this holds.
        """
        if key not in self.settings:
            return False
        evaluator = self.visibility()
        # a key the schema does not describe has no rules
        return evaluator.definition(key) is None or evaluator.visible(key)

    def setting_exists(self, key: str) -> bool:
        """Whether entities of the setting exist: like setting_visible on the feature toggles only.

        See features.py: a condition on a setting outside FEATURE_KEYS makes the entity unavailable
        instead, so a side effect of a command never adds or removes entities.
        """
        if key not in self.settings:
            return False
        evaluator = self.visibility()
        return evaluator.definition(key) is None or evaluator.visible_on(key, FEATURE_KEYS)

    def setting_on(self, key: str) -> bool:
        """Whether a feature toggle exists and is on."""
        return self.setting_exists(key) and condition_holds({"eq": True}, self.settings.get(key), loose=self.legacy)

    @property
    def voice_active(self) -> bool:
        """Voice runs through this integration: possible and switched on on the display."""
        return self.voice_enabled and not self.legacy and self.setting_on("haVoiceEnabled")

    @property
    def speaker_active(self) -> bool:
        """Speaker recognition is switched on on a voice display."""
        return self.voice_active and self.setting_on("speakerIdEnabled")

    @property
    def media_active(self) -> bool:
        """Media playback is switched on (the legacy app plays without the setting)."""
        if not self.info.capabilities.speaker:
            return False
        if self.legacy:
            value = self.settings.get("mediaEnabled")
            return value is None or condition_holds({"eq": True}, value, loose=True)
        return self.setting_on("mediaEnabled")

    @property
    def bluetooth_active(self) -> bool:
        """The display forwards BLE advertisements to this integration."""
        return not self.legacy and self.info.capabilities.bluetooth and self.setting_on("bleScannerEnabled")

    @property
    def device_info(self) -> HADeviceInfo:
        """Device registry info."""
        info = self.info
        device = HADeviceInfo(
            identifiers={(DOMAIN, self.device_id)},
            manufacturer=MANUFACTURER,
            model=info.model_name,
            model_id=info.model,
            # the live name the display reports, which is unique per device; the
            # config title is only the fallback for a device that never connected
            name=info.name or self.entry.title,
            sw_version=info.fw_version,
            configuration_url=base_url(self.client.host, self.client.port, tls=not self.client.legacy),
        )
        if info.mac:
            device.connections = {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(info.mac))}
        if info.android:
            device.hw_version = f"Android {info.android}"
        return device

    # ---------------------------------------------------------------- lifecycle

    async def async_setup(self) -> None:
        """Connect the client callbacks. The client must already be connected."""
        self._unsubs += [
            self.client.subscribe_state(self._on_state),
            self.client.subscribe_events(self._on_message),
            self.client.subscribe_connection(self._on_connection),
        ]
        registry = dr.async_get(self.hass)
        device = registry.async_get_or_create_from_info(
            config_entry_id=self.entry.entry_id, device_info=self.device_info
        )
        self.device_entry_id = device.id
        self._async_sync_title()
        if self.client.upgrade_available:
            self.entry.async_start_reauth(self.hass)

    async def async_shutdown(self) -> None:
        """Unsubscribe from the client and disconnect."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self.client.disconnect()

    # ---------------------------------------------------------------- listeners

    @callback
    def async_add_state_listener(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Listen for state changes (called with the changed keys)."""
        self._listeners.state.add(cb)
        return lambda: self._listeners.state.discard(cb)

    @callback
    def async_add_message_listener(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Listen for events / media_status / voice / settings messages."""
        self._listeners.message.add(cb)
        return lambda: self._listeners.message.discard(cb)

    @callback
    def async_add_availability_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Listen for availability changes."""
        self._listeners.availability.add(cb)
        return lambda: self._listeners.availability.discard(cb)

    @callback
    def _on_state(self, changes: dict[str, Any]) -> None:
        for cb in list(self._listeners.state):
            _safe_call(cb, changes)

    @callback
    def async_speaker_changed(self) -> None:
        """The speaker of the current turn changed: entities that show it write their state."""
        self._on_state({TURN_KEY: True})

    @callback
    def _on_message(self, message: dict[str, Any]) -> None:
        # before the listeners so the speaker event and the satellite see the updated turn
        if message.get("type") == "voice.speaker":
            self.speaker.on_result(message, STAGE_WAKE)
        elif message.get("type") == "event" and message.get("event") == "speaker":
            self.speaker.on_result(message, STAGE_FINAL)
        if message.get("type") == "event":
            self.hass.bus.async_fire(
                EVENT_SHELLY_ELEVATE,
                {"device_id": self.device_entry_id, "entry_id": self.entry.entry_id, **message},
            )
        if message.get("type") == "speaker.enroll" or message.get("event") == "speaker":
            async_dispatcher_send(self.hass, SIGNAL_SPEAKER.format(self.entry.entry_id), message)
        elif message.get("type") in ("_auth_failed", "_upgrade_available"):
            # The upgrade from the legacy app reuses the reauth flow: pair, then switch to v1.
            self.entry.async_start_reauth(self.hass)
            return
        elif message.get("type") == "_incompatible":
            # Setup then fails with the incompatible_api error the user can see.
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            return
        elif message.get("type") == "_info_changed":
            self._async_refresh_device_registry()
        elif message.get("type") == "settings_changed":
            async_dispatcher_send(
                self.hass, SIGNAL_SETTINGS_CHANGED.format(self.entry.entry_id), dict(message.get("changes") or {})
            )
        for cb in list(self._listeners.message):
            _safe_call(cb, message)

    @callback
    def _on_connection(self, connected: bool) -> None:
        if connected:
            self._schema = None  # the app may have been updated while it was away
            if not self.legacy and self.entry.unique_id and self.info.device_id != self.entry.unique_id:
                # another display took over the address: setup then fails with a clear error
                _LOGGER.error(
                    "%s now reports the id %s instead of %s",
                    self.entry.title,
                    self.info.device_id,
                    self.entry.unique_id,
                )
                self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
                return
            _LOGGER.info("%s is available again", self.entry.title)
            self._async_refresh_device_registry()
        else:
            _LOGGER.info("%s is unavailable", self.entry.title)
        for cb in list(self._listeners.availability):
            _safe_call(cb)

    @callback
    def _async_refresh_device_registry(self) -> None:
        if self.device_entry_id is None:
            return
        registry = dr.async_get(self.hass)
        registry.async_update_device(
            self.device_entry_id, name=self.info.name or self.entry.title, sw_version=self.info.fw_version
        )
        self._async_sync_title()

    @callback
    def _async_sync_title(self) -> None:
        """Follow the name set on the display unless the entry was renamed in Home Assistant."""
        name = self.info.name
        if self.legacy or not name or name == self.entry.title:
            return
        if (synced := self.entry.data.get(CONF_NAME)) is not None:
            renamed = self.entry.title != synced
        else:
            # older entries were titled with the model name the app reported
            renamed = not self.entry.title.startswith(DEFAULT_NAME)
        if renamed:
            return
        self.hass.config_entries.async_update_entry(self.entry, title=name, data={**self.entry.data, CONF_NAME: name})

    # ---------------------------------------------------------------- actions

    async def async_get_schema(self) -> list[SettingDef] | None:
        """The display's settings schema (cached), or None if it cannot be fetched.

        None makes the schema helpers fall back to the built-in legacy schema plus the
        always-secret and always-per-device keys.
        """
        if self._schema is None:
            try:
                self._schema = await self.client.get_settings_schema()
            except ShellyElevateIntegrationError as err:
                _LOGGER.debug("Could not fetch the settings schema of %s: %s", self.entry.title, err)
            else:
                if self._schema:
                    # a check that waited for the schema runs now
                    self._on_message({"type": SCHEMA_LOADED})
        return self._schema

    async def async_known_keys(self) -> set[str]:
        """Setting keys the display accepts: the cached settings narrowed to its schema on v1."""
        keys = set(self.settings)
        if not self.legacy and (schema := await self.async_get_schema()):
            keys &= {item.key for item in schema}
        return keys

    async def async_command(self, action: str, /, **params: Any) -> dict[str, Any]:
        """Run a command and translate API errors."""
        try:
            return await self.client.command(action, **params)
        except ShellyElevateIntegrationError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"action": action, "error": str(err)},
            ) from err

    async def async_refresh_settings(self) -> None:
        """Re-read the settings from the display; errors become HomeAssistantError."""
        try:
            await self.client.get_settings()
        except ShellyElevateIntegrationError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="settings_read_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_set_settings(self, changes: dict[str, Any]) -> SettingsWrite:
        """Write settings and translate API errors; keys the display does not know are not written."""
        changes = dict(changes)
        skipped: list[str] = []
        if not self.legacy and (schema := await self.async_get_schema()):
            # apps before `ignored` reject a whole patch with one unknown key
            known = {item.key for item in schema}
            skipped = [key for key in changes if key not in known]
            for key in skipped:
                del changes[key]
        if changes:
            try:
                result = await self.client.set_settings(changes)
            except ShellyElevateIntegrationError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="settings_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        else:
            result = SettingsWrite(self.settings)
        result.ignored = sorted({*skipped, *result.ignored})
        if result.ignored:
            _LOGGER.warning(
                "%s does not know these settings so they were not written: %s",
                self.entry.title,
                ", ".join(result.ignored),
            )
        if result.applied and not self.legacy:
            # the legacy client reports its writes itself
            self._on_message({"type": "settings_changed", "changes": dict(result.applied)})
        return result


def _safe_call(cb: Callable[..., None], *args: Any) -> None:
    """Call a listener; one failing entity must not keep the others from updating."""
    try:
        cb(*args)
    except Exception:
        _LOGGER.exception("Error in Shelly Elevate listener %s", cb)
