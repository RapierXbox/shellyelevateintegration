"""Websocket API for the Shelly Elevate panel (admin only)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import functools
from typing import Any

from homeassistant.components import websocket_api
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.const import WebSocketCommandHandler
from homeassistant.components.websocket_api.decorators import async_response, require_admin, websocket_command
from homeassistant.components.websocket_api.messages import event_message
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_connect
import voluptuous as vol

from . import thinking, wake_words
from .adb.apk import async_get_releases
from .api import SettingDef, ShellyElevateIntegrationError
from .api.app_schema import APP_RULES, app_schema
from .const import DOMAIN, SIGNAL_SETTINGS_CHANGED, SIGNAL_SPEAKER, is_panel_entry
from .device import ShellyElevateIntegrationConfigEntry, ShellyElevateIntegrationDevice
from .ha_login import async_get_ha_login_manager
from .installer import (
    ProvisionOptions,
    UpgradeOptions,
    async_firmware_options,
    async_provision,
    async_upgrade,
    async_upgrade_check,
    default_dashboard_url,
)
from .revert import RevertOptions, async_revert, async_revert_check
from .services import (
    async_apply_profile,
    async_copy_settings,
    async_export_payload,
    async_profile_diff,
    async_read_display_files,
)
from .settings import schema as schema_util
from .settings.backups import async_get_backup_store
from .settings.profiles import async_get_profile_manager
from .speakers import NOTES_MAX, async_get_speaker_profiles, async_prune_profiles


def _device(hass: HomeAssistant, entry_id: str) -> ShellyElevateIntegrationDevice:
    entry: ShellyElevateIntegrationConfigEntry | None = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or is_panel_entry(entry) or entry.state is not ConfigEntryState.LOADED:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_not_loaded",
            translation_placeholders={"device": entry.title if entry is not None else entry_id},
        )
    return entry.runtime_data


def _device_summary(device: ShellyElevateIntegrationDevice) -> dict[str, Any]:
    info = device.info
    return {
        "entry_id": device.entry.entry_id,
        "device_id": device.device_entry_id,
        "display_id": info.device_id,
        "name": device.entry.title,
        "model": info.model_name,
        "sku": info.model,
        "fw_version": info.fw_version,
        "api_version": info.api_version,
        "host": device.client.host,
        "legacy": device.legacy,
        "available": device.available,
        "adb": device.adb is not None,
        "capabilities": info.capabilities.as_dict(),
        "ha_login": device.ha_login.status if device.ha_login is not None else None,
    }


def _guess_type(value: Any) -> str:
    """Setting type for a value the schema does not describe."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, list):
        return "string_list"
    return "string"


REMOVED_KEYS = frozenset(
    {
        "bluetoothProxyEnabled",
        "bluetoothProxyName",
        "voiceAssistantEnabled",
        "voiceAssistantToken",
        "voiceAssistantPipelineId",
        "deprecatedMigrationPrompted",
    }
)
"""Keys of features the app removed (RemovedSettings.java); never listed as undescribed settings."""


def _managed_settings(device: ShellyElevateIntegrationDevice, keys: set[str]) -> dict[str, str]:
    """Settings the integration controls itself (key -> reason), shown read-only in the panel."""
    managed: dict[str, str] = {}
    if device.legacy:
        # older apps use the mqtt id as the display id
        managed["mqttDeviceId"] = "Identifies the display in Home Assistant"
        managed["httpServer"] = "Home Assistant connects to this display through the legacy HTTP server"
    else:
        managed["integrationApiEnabled"] = "Turning it off disconnects this display from Home Assistant"
    if device.voice_enabled:
        # the wake word itself stays editable: the panel offers the installed ones and the display reports a change back
        managed["voiceWakeEnabled"] = "Set by the wake word of the Assist satellite in Home Assistant"
    return {key: reason for key, reason in managed.items() if key in keys}


def _wake_word_choices(device: ShellyElevateIntegrationDevice, schema: list[dict[str, Any]]) -> None:
    """Turn the wake word model into a dropdown of the models installed on the display."""
    available = (device.client.voice_config or {}).get("available") or []
    if not available:
        return
    options = [{"value": ww["id"], "label": ww.get("phrase") or ww["id"]} for ww in available if ww.get("id")]
    current = device.settings.get("voiceWakeModelName")
    if current and all(opt["value"] != current for opt in options):
        options.append({"value": current, "label": f"{current} (not installed)"})
    for item in schema:
        if item.get("key") == "voiceWakeModelName":
            item.update(type="enum", options=options)


def _command(schema: dict[Any, Any]) -> Callable[[WebSocketCommandHandler], WebSocketCommandHandler]:
    """Websocket_command for a voluptuous schema."""
    # core types the schema keys as probatio markers but voluptuous markers work too
    return websocket_command(schema)


type _CommandFn = Callable[[HomeAssistant, ActiveConnection, dict[str, Any]], Awaitable[dict[str, Any]]]


def _cmd(schema: dict[Any, Any]) -> Callable[[_CommandFn], WebSocketCommandHandler]:
    """Admin-only async command; the return value is the result, HomeAssistantError an error."""

    def decorator(fn: _CommandFn) -> WebSocketCommandHandler:
        @functools.wraps(fn)
        async def handler(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
            try:
                result = await fn(hass, connection, msg)
            except (HomeAssistantError, ShellyElevateIntegrationError) as err:
                connection.send_error(msg["id"], "failed", str(err))
                return
            connection.send_result(msg["id"], result)

        return websocket_command(schema)(require_admin(async_response(handler)))

    return decorator


async def _each(
    hass: HomeAssistant,
    entry_ids: list[str],
    fn: Callable[[ShellyElevateIntegrationDevice], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Run fn on every display; one failing display does not stop the others."""
    results: dict[str, Any] = {}
    for entry_id in entry_ids:
        try:
            results[entry_id] = await fn(_device(hass, entry_id))
        except HomeAssistantError as err:
            results[entry_id] = {"ok": False, "error": str(err)}
    return {"results": results}


# --------------------------------------------------------------------------- devices / settings


@_cmd({vol.Required("type"): f"{DOMAIN}/devices"})
async def ws_devices(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """List displays (including not loaded ones)."""
    out = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if is_panel_entry(entry):
            continue
        if entry.state is ConfigEntryState.LOADED:
            out.append(_device_summary(entry.runtime_data))
        else:
            out.append(
                {"entry_id": entry.entry_id, "name": entry.title, "available": False, "state": entry.state.value}
            )
    return {"devices": out}


@_cmd({vol.Required("type"): f"{DOMAIN}/settings/get", vol.Required("entry_id"): str})
async def ws_settings_get(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Settings + schema of a display."""
    device = _device(hass, msg["entry_id"])
    await device.async_refresh_settings()
    schema = await device.async_get_schema()
    rules = schema
    if not schema and not device.legacy:
        # without the schema of the display the rules of the app (like device.visibility)
        rules = app_schema(set(device.settings), undescribed=False)
    known = {item.key for item in rules or ()}
    # undescribed keys stay editable as raw values in a collapsed section of the panel
    extra = [
        {"key": k, "type": _guess_type(v), "category": "other", "label": k}
        for k, v in device.settings.items()
        if k not in known and k not in REMOVED_KEYS
    ]
    schema_out = [item.as_dict() for item in rules or ()] + extra
    _wake_word_choices(device, schema_out)
    return {
        "settings": device.settings,
        "schema": schema_out,
        "per_device": sorted(schema_util.per_device_keys(schema)),
        "secret": sorted(schema_util.secret_keys(schema)),
        "capabilities": device.capabilities,
        # requires on a capability outside this list counts as met
        "known_caps": sorted(device.known_caps),
        # legacy displays may report values as strings so the panel compares loosely
        "legacy": device.legacy,
        "managed": _managed_settings(device, known | set(device.settings)),
    }


@_cmd({vol.Required("type"): f"{DOMAIN}/settings/set", vol.Required("entry_id"): str, vol.Required("changes"): dict})
async def ws_settings_set(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Write settings; `ignored` lists the keys the display does not know (not written)."""
    device = _device(hass, msg["entry_id"])
    result = await device.async_set_settings(msg["changes"])
    return {"settings": result.settings, "ignored": result.ignored}


@_command({vol.Required("type"): f"{DOMAIN}/settings/subscribe", vol.Required("entry_id"): str})
@require_admin
@callback
def ws_settings_subscribe(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Forward the setting changes of one display (from Home Assistant or the display itself).

    Keeps working while the entry reloads (the panel reads all settings again after a reconnect).
    """
    msg_id = msg["id"]
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN or is_panel_entry(entry):
        connection.send_error(msg_id, "not_found", f"Display {msg['entry_id']} not found")
        return

    @callback
    def forward(changes: dict[str, Any]) -> None:
        if changes:
            connection.send_message(event_message(msg_id, {"changes": changes}))

    connection.subscriptions[msg_id] = async_dispatcher_connect(
        hass, SIGNAL_SETTINGS_CHANGED.format(entry.entry_id), forward
    )
    connection.send_result(msg_id)


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/settings/export",
        vol.Required("entry_id"): str,
        vol.Optional("include_secrets", default=False): bool,
    }
)
async def ws_export(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Export settings."""
    device = _device(hass, msg["entry_id"])
    return await async_export_payload(device, msg["include_secrets"])


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/settings/copy",
        vol.Required("source"): str,
        vol.Required("targets"): [str],
        vol.Optional("keys"): [str],
    }
)
async def ws_copy(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Copy settings between displays."""
    source = _device(hass, msg["source"])
    targets = [_device(hass, entry_id) for entry_id in msg["targets"]]
    return await async_copy_settings(source, targets, msg.get("keys"))


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/command",
        vol.Required("entry_ids"): [str],
        vol.Required("action"): str,
        vol.Optional("params", default={}): dict,
    }
)
async def ws_command(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Run a command on one or more displays (fleet actions)."""

    async def run(device: ShellyElevateIntegrationDevice) -> dict[str, Any]:
        return {"ok": True, "data": await device.async_command(msg["action"], **msg["params"])}

    return await _each(hass, msg["entry_ids"], run)


# --------------------------------------------------------------------------- wake words


@_cmd({vol.Required("type"): f"{DOMAIN}/wake_words/catalog", vol.Required("entry_id"): str})
async def ws_wake_words_catalog(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Wake words the display can download, marked when it already has one with the same phrase."""
    device = _device(hass, msg["entry_id"])
    installed = (device.client.voice_config or {}).get("available") or []
    return {"models": wake_words.catalog_as_list(await wake_words.async_get_catalog(hass), installed)}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/wake_words/install",
        vol.Required("entry_id"): str,
        vol.Required("source"): vol.In(list(wake_words.SOURCES)),
        vol.Required("path"): str,
    }
)
async def ws_wake_words_install(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Download a wake word from the catalog to the display and use it."""
    device = _device(hass, msg["entry_id"])
    return {"id": await wake_words.async_install(hass, device, msg["source"], msg["path"])}


# --------------------------------------------------------------------------- sounds of the voice assistant


@_cmd({vol.Required("type"): f"{DOMAIN}/thinking/defaults", vol.Required("entry_id"): str})
async def ws_thinking_defaults(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Voice of the display and phrases per language for the generate dialog."""
    return thinking.speech_defaults(hass, _device(hass, msg["entry_id"]))


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/thinking/generate",
        vol.Required("engine_id"): str,
        vol.Optional("language"): vol.Any(None, str),
        vol.Optional("voice"): vol.Any(None, str),
        vol.Required("phrases"): vol.All(
            [vol.All(str, vol.Length(max=thinking.MAX_PHRASE_LENGTH))],
            vol.Length(min=1, max=thinking.MAX_PHRASES),
        ),
    }
)
async def ws_thinking_generate(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Speak the phrases; the panel plays the clips and saves the ones the user keeps."""
    return await thinking.async_generate(
        hass, msg["phrases"], msg["engine_id"], msg.get("language") or None, msg.get("voice") or None
    )


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/thinking/save",
        vol.Required("entry_ids"): vol.All([str], vol.Length(min=1)),
        vol.Required("kind"): vol.In(thinking.KINDS),
        vol.Required("set_id"): str,
        vol.Required("clips"): vol.All([int], vol.Length(min=1)),
    }
)
async def ws_thinking_save(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Use generated clips as the thinking sound or the wake sound of every given display."""
    kind = msg["kind"]
    file = await thinking.async_build_file(hass, kind, msg["set_id"], msg["clips"])

    async def send(device: ShellyElevateIntegrationDevice) -> dict[str, Any]:
        await thinking.async_send(device, kind, file["name"], file["data"])
        return {"ok": True}

    sent = await _each(hass, msg["entry_ids"], send)
    return {**sent, "count": file["count"], "skipped": file["skipped"]}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/thinking/preview",
        vol.Required("entry_id"): str,
        vol.Exclusive("sound", "source"): str,
        vol.Exclusive("key", "source"): str,
    }
)
async def ws_thinking_preview(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Audio of a sound of the display, for the play buttons of the panel."""
    device = _device(hass, msg["entry_id"])
    return {"clips": await thinking.async_preview(hass, device, msg.get("sound"), msg.get("key"))}


# --------------------------------------------------------------------------- speakers
# the panel runs the speaker.* commands of a display through ws_command; these two need HA


@_command({vol.Required("type"): f"{DOMAIN}/speakers/subscribe", vol.Required("entry_id"): str})
@require_admin
@callback
def ws_speakers_subscribe(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Forward enrollment progress and recognised speakers of one display."""
    msg_id = msg["id"]
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN or is_panel_entry(entry):
        connection.send_error(msg_id, "not_found", f"Display {msg['entry_id']} not found")
        return

    @callback
    def forward(message: dict[str, Any]) -> None:
        connection.send_message(event_message(msg_id, message))

    # a dispatcher signal so turning speaker recognition on (which reloads the entry) keeps it
    connection.subscriptions[msg_id] = async_dispatcher_connect(hass, SIGNAL_SPEAKER.format(entry.entry_id), forward)
    connection.send_result(msg_id)


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/speakers/copy",
        vol.Required("source"): str,
        vol.Required("speaker_id"): str,
        vol.Required("targets"): [str],
    }
)
async def ws_speakers_copy(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Copy a speaker with its recorded samples to other displays under the same id."""
    source = _device(hass, msg["source"])
    listing = await source.async_command("speaker.list")
    speaker = next((s for s in listing.get("speakers", []) if s["id"] == msg["speaker_id"]), None)
    if speaker is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unknown_speaker")
    samples = []
    for sample in speaker["samples"]:
        if sample.get("audio"):
            data = await source.async_command("speaker.sample.get", speaker_id=speaker["id"], sample_id=sample["id"])
            samples.append((sample, data["pcm_b64"]))

    async def put(target: ShellyElevateIntegrationDevice) -> dict[str, Any]:
        await target.async_command("speaker.upsert", id=speaker["id"], name=speaker["name"], person=speaker["person"])
        for sample, pcm in samples:
            await target.async_command(
                "speaker.sample.put", speaker_id=speaker["id"], sample_id=sample["id"], kind=sample["kind"], pcm_b64=pcm
            )
        return {"ok": True}

    return await _each(hass, [t for t in msg["targets"] if t != msg["source"]], put)


@_cmd({vol.Required("type"): f"{DOMAIN}/speakers/profiles"})
async def ws_speakers_profiles(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Home Assistant profiles of all speakers, without those no display has any more."""
    profiles = await async_get_speaker_profiles(hass)
    await async_prune_profiles(hass, profiles)
    return {"profiles": profiles.profiles}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/speakers/profile_set",
        vol.Required("speaker_id"): str,
        vol.Optional("calendar"): vol.Any(None, "", cv.entity_domain("calendar")),
        vol.Optional("media_player"): vol.Any(None, "", cv.entity_domain("media_player")),
        vol.Optional("language"): vol.Any(None, vol.All(str, vol.Length(max=35))),
        vol.Optional("notes"): vol.Any(None, vol.All(str, vol.Length(max=NOTES_MAX))),
    }
)
async def ws_speakers_profile_set(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Replace the Home Assistant profile of a speaker (shared by every display with that speaker)."""
    profiles = await async_get_speaker_profiles(hass)
    profile = profiles.put(msg["speaker_id"], msg)
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if is_panel_entry(entry):
            continue
        device: ShellyElevateIntegrationDevice = entry.runtime_data
        if device.speaker.turn is not None and device.speaker.turn.speaker_id == msg["speaker_id"]:
            device.async_speaker_changed()
    return {"profile": profile}


# --------------------------------------------------------------------------- dashboard login


@_cmd({vol.Required("type"): f"{DOMAIN}/ha_login/config"})
async def ws_ha_login_config(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """The default login user and the users a dashboard can log in as."""
    manager = await async_get_ha_login_manager(hass)
    return {
        "default_user_id": manager.default_user_id,
        "dedicated_user_id": manager.dedicated_user_id,
        "users": await manager.async_users(),
    }


@_cmd({vol.Required("type"): f"{DOMAIN}/ha_login/set_default", vol.Required("user_id"): vol.Any(str, None)})
async def ws_ha_login_set_default(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> dict[str, Any]:
    """Set the user all displays without their own pick log in as (None = the dedicated user)."""
    manager = await async_get_ha_login_manager(hass)
    await manager.async_set_default_user(msg["user_id"])
    # displays without their own pick switch to the new user now
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if is_panel_entry(entry) or (login := entry.runtime_data.ha_login) is None:
            continue
        if login.enabled:
            entry.async_create_background_task(hass, login.async_check(force=True), f"{DOMAIN} dashboard login")
    return {"default_user_id": manager.default_user_id}


async def _ha_login_each(hass: HomeAssistant, entry_ids: list[str], login: bool) -> dict[str, Any]:
    async def run(device: ShellyElevateIntegrationDevice) -> dict[str, Any]:
        if device.ha_login is None:
            return {"ok": False, "status": "unsupported"}
        status = await (device.ha_login.async_login() if login else device.ha_login.async_logout())
        return {"ok": status in ("ok", "off"), "status": status}

    return await _each(hass, entry_ids, run)


@_cmd({vol.Required("type"): f"{DOMAIN}/ha_login/login", vol.Required("entry_ids"): [str]})
async def ws_ha_login_login(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Log the dashboards of displays in (and keep them logged in)."""
    return await _ha_login_each(hass, msg["entry_ids"], True)


@_cmd({vol.Required("type"): f"{DOMAIN}/ha_login/logout", vol.Required("entry_ids"): [str]})
async def ws_ha_login_logout(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Log the dashboards of displays out and stop logging them in."""
    return await _ha_login_each(hass, msg["entry_ids"], False)


# --------------------------------------------------------------------------- backups


@_cmd({vol.Required("type"): f"{DOMAIN}/backups/list", vol.Optional("entry_id"): str})
async def ws_backups_list(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Backups of one display, or of all (also of displays that were removed)."""
    store = await async_get_backup_store(hass)
    if entry_id := msg.get("entry_id"):
        device = _device(hass, entry_id)
        return {"backups": {device.device_id: store.list(device.device_id)}}
    return {"backups": {device_id: store.list(device_id) for device_id in store.backups}}


@_cmd({vol.Required("type"): f"{DOMAIN}/backups/create", vol.Required("entry_id"): str, vol.Optional("name"): str})
async def ws_backups_create(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Create a backup."""
    device = _device(hass, msg["entry_id"])
    assert device.backups is not None
    return {"backup": await device.backups.async_backup(msg.get("name"))}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/backups/diff",
        vol.Required("entry_id"): str,
        vol.Optional("backup_id"): str,
        vol.Optional("source_device_id"): str,
    }
)
async def ws_backups_diff(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """What restoring a backup would change (backup may come from another display)."""
    device = _device(hass, msg["entry_id"])
    store = await async_get_backup_store(hass)
    backup = store.get(msg.get("source_device_id") or device.device_id, msg.get("backup_id"))
    await device.async_refresh_settings()
    settings = backup["settings"]
    if msg.get("source_device_id") and msg["source_device_id"] != device.device_id:
        settings = schema_util.portable(settings, await device.async_get_schema())
    target = {k: v for k, v in settings.items() if k in device.settings}
    return {"diff": schema_util.diff(device.settings, target)}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/backups/restore",
        vol.Required("entry_id"): str,
        vol.Optional("backup_id"): str,
        vol.Optional("source_device_id"): str,
        vol.Optional("keys"): [str],
    }
)
async def ws_backups_restore(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Restore (selected keys of) a backup."""
    device = _device(hass, msg["entry_id"])
    assert device.backups is not None
    source = msg.get("source_device_id")
    if source and source != device.device_id:
        # Apply another display's backup directly; importing it would add a named backup each time.
        backup = device.backups.store.get(source, msg.get("backup_id"))
        settings = schema_util.portable(backup["settings"], await device.async_get_schema())
        return {"changes": await device.backups.async_apply(settings, msg.get("keys"))}
    return {"changes": await device.backups.async_restore(msg.get("backup_id"), msg.get("keys"))}


@_cmd(
    {vol.Required("type"): f"{DOMAIN}/backups/delete", vol.Required("device_id"): str, vol.Required("backup_id"): str}
)
async def ws_backups_delete(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Delete a backup."""
    store = await async_get_backup_store(hass)
    store.delete(msg["device_id"], msg["backup_id"])
    return {}


# --------------------------------------------------------------------------- profiles


@_cmd({vol.Required("type"): f"{DOMAIN}/profiles/list"})
async def ws_profiles_list(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """List profiles."""
    manager = await async_get_profile_manager(hass)
    return {"profiles": manager.as_list(), "default": manager.default_profile_id}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/profiles/save",
        vol.Optional("profile_id"): str,
        vol.Required("name"): str,
        vol.Optional("settings"): dict,
        vol.Optional("from_entry_id"): str,
        vol.Optional("keys"): [str],
        vol.Optional("make_default"): bool,
        # new content of file settings, the file itself base64 encoded
        vol.Optional("files"): {str: {vol.Required("name"): str, vol.Required("data_b64"): str}},
    }
)
async def ws_profiles_save(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Create/update a profile from explicit settings or from a display."""
    manager = await async_get_profile_manager(hass)
    settings = dict(msg.get("settings") or {})
    schema = None
    files = dict(msg.get("files") or {})
    source: ShellyElevateIntegrationDevice | None = None
    if from_entry := msg.get("from_entry_id"):
        source = _device(hass, from_entry)
        await source.async_refresh_settings()
        settings = {**source.settings, **settings}
        schema = await source.async_get_schema()
    if keys := msg.get("keys"):
        settings = {k: v for k, v in settings.items() if k in keys}
    if source is not None:
        files = {**await async_read_display_files(source, settings), **files}
    profile_id = await manager.async_save_profile(
        msg["name"],
        settings,
        profile_id=msg.get("profile_id"),
        schema=schema,
        make_default=msg.get("make_default"),
        files=files,
    )
    return {"profile_id": profile_id}


@_cmd({vol.Required("type"): f"{DOMAIN}/profiles/schema"})
async def ws_profiles_schema(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """All settings a profile can hold: the schemas of the displays, or the rules of the current app."""
    defs: dict[str, SettingDef] = {}
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if is_panel_entry(entry):
            continue
        device: ShellyElevateIntegrationDevice = entry.runtime_data
        if device.legacy or not device.available:
            continue
        for item in await device.async_get_schema() or ():
            defs.setdefault(item.key, item)
    manager = await async_get_profile_manager(hass)
    if defs:
        schema = list(defs.values())
        await manager.async_remember_schema([item.as_dict() for item in schema])
    elif manager.last_schema:
        # labels and categories of the last schema beat the bare rules of the app
        schema = [SettingDef.from_dict(item) for item in manager.last_schema]
    else:
        schema = app_schema({rule["key"] for rule in APP_RULES}, undescribed=False)
    return {
        "schema": [item.as_dict() for item in schema],
        "per_device": sorted(schema_util.per_device_keys(schema)),
        "secret": sorted(schema_util.secret_keys(schema)),
    }


@_cmd({vol.Required("type"): f"{DOMAIN}/profiles/delete", vol.Required("profile_id"): str})
async def ws_profiles_delete(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Delete a profile."""
    await (await async_get_profile_manager(hass)).async_delete(msg["profile_id"])
    return {}


@_cmd({vol.Required("type"): f"{DOMAIN}/profiles/set_default", vol.Optional("profile_id"): vol.Any(str, None)})
async def ws_profiles_default(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Set the default profile for new displays."""
    await (await async_get_profile_manager(hass)).async_set_default(msg.get("profile_id"))
    return {}


@_cmd(
    {
        vol.Required("type"): f"{DOMAIN}/profiles/apply",
        vol.Required("profile_id"): str,
        vol.Required("entry_ids"): [str],
        vol.Optional("dry_run", default=False): bool,
    }
)
async def ws_profiles_apply(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Apply a profile to displays (or preview the changes)."""
    (await async_get_profile_manager(hass)).get(msg["profile_id"])  # unknown profile: one error, not one per display
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for entry_id in msg["entry_ids"]:
        try:
            device = _device(hass, entry_id)
            if msg["dry_run"]:
                results[entry_id] = await async_profile_diff(hass, device, msg["profile_id"])
            else:
                results[entry_id] = await async_apply_profile(hass, device, msg["profile_id"])
        except (HomeAssistantError, ShellyElevateIntegrationError) as err:
            errors[entry_id] = str(err)
    return {"results": results, "errors": errors}


# --------------------------------------------------------------------------- installer


@_cmd({vol.Required("type"): f"{DOMAIN}/installer/info"})
async def ws_installer_info(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Everything the install wizard needs."""
    releases = []
    try:
        releases = [
            {"version": r.version, "prerelease": r.prerelease, "published": r.published}
            for r in await async_get_releases(hass)
        ]
    except HomeAssistantError:
        pass
    manager = await async_get_profile_manager(hass)
    return {
        "releases": releases,
        "profiles": manager.as_list(),
        "default_profile": manager.default_profile_id,
        "dashboard_url": default_dashboard_url(hass),
    }


@_command(
    {
        vol.Required("type"): f"{DOMAIN}/installer/provision",
        vol.Required("host"): str,
        vol.Optional("install_app", default=True): bool,
        vol.Optional("channel", default="stable"): vol.In(["stable", "beta"]),
        vol.Optional("version"): vol.Any(str, None),
        vol.Optional("disable_stock", default=False): bool,
        vol.Optional("profile_id"): vol.Any(str, None),
        vol.Optional("dashboard_url"): vol.Any(str, None),
        vol.Optional("system_install", default=True): bool,
        vol.Optional("device_owner", default=True): bool,
        vol.Optional("allow_firmware_update", default=True): bool,
        vol.Optional("firmware_version", default=None): vol.Any(None, str),
    }
)
@require_admin
@async_response
async def ws_provision(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Install + provision a display over ADB (subscription with progress events)."""
    msg_id = msg["id"]
    options = ProvisionOptions(
        host=msg["host"],
        install_app=msg["install_app"],
        channel=msg["channel"],
        version=msg.get("version"),
        disable_stock=msg["disable_stock"],
        profile_id=msg.get("profile_id"),
        dashboard_url=msg.get("dashboard_url"),
        system_install=msg["system_install"],
        device_owner=msg["device_owner"],
        allow_firmware_update=msg["allow_firmware_update"],
        firmware_version=msg["firmware_version"],
    )

    def send(event: dict[str, Any]) -> None:
        connection.send_message(event_message(msg_id, event))

    async def run() -> None:
        try:
            result = await async_provision(
                hass, options, lambda step, data: send({"type": "step", "step": step, **data})
            )
        except Exception as err:
            send({"type": "error", "error": str(err)})
        else:
            send({"type": "done", **result})

    task = hass.async_create_background_task(run(), f"{DOMAIN} provision {options.host}")
    connection.subscriptions[msg_id] = task.cancel
    connection.send_result(msg_id)


@_cmd({vol.Required("type"): f"{DOMAIN}/installer/upgrade_check", vol.Required("entry_id"): str})
async def ws_upgrade_check(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Read-only: which system install a configured display would take."""
    return await async_upgrade_check(hass, msg["entry_id"])


@_cmd({vol.Required("type"): f"{DOMAIN}/installer/firmware_options"})
async def ws_firmware_options(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Read-only: the firmware the newer-model install can use (Shelly's current one and the archive)."""
    result: dict[str, Any] = await async_firmware_options(hass)
    return result


@_command(
    {
        vol.Required("type"): f"{DOMAIN}/installer/upgrade",
        vol.Required("entry_id"): str,
        vol.Optional("device_owner", default=True): bool,
        vol.Optional("allow_firmware_update", default=True): bool,
        vol.Optional("firmware_version", default=None): vol.Any(None, str),
    }
)
@require_admin
@async_response
async def ws_upgrade(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Move an installed display to the system install (subscription with progress events)."""
    msg_id = msg["id"]
    options = UpgradeOptions(
        entry_id=msg["entry_id"],
        device_owner=msg["device_owner"],
        allow_firmware_update=msg["allow_firmware_update"],
        firmware_version=msg["firmware_version"],
    )

    def send(event: dict[str, Any]) -> None:
        connection.send_message(event_message(msg_id, event))

    async def run() -> None:
        try:
            result = await async_upgrade(hass, options, lambda step, data: send({"type": "step", "step": step, **data}))
        except Exception as err:
            send({"type": "error", "error": str(err)})
        else:
            send({"type": "done", **result})

    task = hass.async_create_background_task(run(), f"{DOMAIN} upgrade {options.entry_id}")
    connection.subscriptions[msg_id] = task.cancel
    connection.send_result(msg_id)


# --------------------------------------------------------------------------- revert


@_cmd({vol.Required("type"): f"{DOMAIN}/revert/check", vol.Required("host"): str})
async def ws_revert_check(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> dict[str, Any]:
    """Read-only: what reverting the display at `host` would find and do."""
    return await async_revert_check(hass, msg["host"])


@_command(
    {
        vol.Required("type"): f"{DOMAIN}/revert/run",
        vol.Required("host"): str,
        vol.Optional("remove_entry", default=True): bool,
        vol.Optional("reboot", default=True): bool,
        vol.Optional("disable_adb", default=False): bool,
        vol.Optional("remove_wiki_launcher", default=True): bool,
        vol.Optional("accept_wifi_loss", default=False): bool,
        vol.Optional("allow_firmware_update", default=False): bool,
        vol.Optional("firmware_version", default=None): vol.Any(None, str),
    }
)
@require_admin
@async_response
async def ws_revert(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Revert a display to stock (subscription with progress events, like the installer)."""
    msg_id = msg["id"]
    options = RevertOptions(
        host=msg["host"],
        remove_entry=msg["remove_entry"],
        reboot=msg["reboot"],
        disable_adb=msg["disable_adb"],
        remove_wiki_launcher=msg["remove_wiki_launcher"],
        accept_wifi_loss=msg["accept_wifi_loss"],
        allow_firmware_update=msg["allow_firmware_update"],
        firmware_version=msg["firmware_version"],
    )

    def send(event: dict[str, Any]) -> None:
        connection.send_message(event_message(msg_id, event))

    async def run() -> None:
        try:
            result = await async_revert(hass, options, lambda step, data: send({"type": "step", "step": step, **data}))
        except Exception as err:
            send({"type": "error", "error": str(err)})
        else:
            send({"type": "done", **result})

    task = hass.async_create_background_task(run(), f"{DOMAIN} revert {options.host}")
    connection.subscriptions[msg_id] = task.cancel
    connection.send_result(msg_id)


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register all commands."""
    for command in (
        ws_devices,
        ws_settings_get,
        ws_settings_set,
        ws_settings_subscribe,
        ws_export,
        ws_copy,
        ws_command,
        ws_wake_words_catalog,
        ws_wake_words_install,
        ws_thinking_defaults,
        ws_thinking_generate,
        ws_thinking_save,
        ws_thinking_preview,
        ws_speakers_subscribe,
        ws_speakers_copy,
        ws_speakers_profiles,
        ws_speakers_profile_set,
        ws_ha_login_config,
        ws_ha_login_set_default,
        ws_ha_login_login,
        ws_ha_login_logout,
        ws_backups_list,
        ws_backups_create,
        ws_backups_diff,
        ws_backups_restore,
        ws_backups_delete,
        ws_profiles_list,
        ws_profiles_save,
        ws_profiles_schema,
        ws_profiles_delete,
        ws_profiles_default,
        ws_profiles_apply,
        ws_installer_info,
        ws_provision,
        ws_upgrade_check,
        ws_firmware_options,
        ws_upgrade,
        ws_revert_check,
        ws_revert,
    ):
        websocket_api.async_register_command(hass, command)
