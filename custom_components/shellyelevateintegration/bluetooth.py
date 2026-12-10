"""Bluetooth proxy: BLE advertisements from the display as a remote HA scanner."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from habluetooth import BaseHaRemoteScanner
from homeassistant.components.bluetooth import MONOTONIC_TIME, BluetoothScanningMode, async_register_scanner
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .api import CHANNEL_BLE, parse_ble_batch
from .const import DOMAIN
from .device import ShellyElevateIntegrationDevice

# shared and never mutated since habluetooth copies the details into each BLEDevice
_PUBLIC: Final[dict[str, Any]] = {"address_type": "public"}
_RANDOM: Final[dict[str, Any]] = {"address_type": "random"}


class ShellyElevateIntegrationBleScanner(BaseHaRemoteScanner):
    """Remote scanner fed from WebSocket channel 0x02."""

    @callback
    def async_on_batch(self, payload: bytes) -> None:
        """Feed a batch of advertisements.

        The display batches for a fraction of a second, so the arrival time stands in for when the
        adverts were heard. The clock is the coarse monotonic one habluetooth compares against.
        """
        now = MONOTONIC_TIME()
        on_advertisement = self._async_on_raw_advertisement
        for adv in parse_ble_batch(payload):
            on_advertisement(adv.address, adv.rssi, adv.data, _RANDOM if adv.address_type == 1 else _PUBLIC, now)


@callback
def async_setup_bluetooth(hass: HomeAssistant, device: ShellyElevateIntegrationDevice) -> Callable[[], None]:
    """Register the display as a Bluetooth scanner. Returns an unload callback."""
    info = device.info
    source = dr.format_mac(info.mac).upper() if info.mac else device.device_id
    scanner = ShellyElevateIntegrationBleScanner(
        source,
        device.entry.title,
        connector=None,
        connectable=False,
        # android scans actively and the app forwards the scan responses too
        requested_mode=BluetoothScanningMode.ACTIVE,
        current_mode=BluetoothScanningMode.ACTIVE,
    )
    # same order as the esphome proxy: registering restores the saved history and then the watchdog starts
    unsubs: list[Callable[[], None]] = [
        async_register_scanner(
            hass,
            scanner,
            source_domain=DOMAIN,
            source_model=info.model_name,
            source_config_entry_id=device.entry.entry_id,
            source_device_id=device.device_entry_id,
        ),
        scanner.async_setup(),
        device.client.subscribe_binary(CHANNEL_BLE, scanner.async_on_batch),
    ]

    @callback
    def _unload() -> None:
        for unsub in reversed(unsubs):
            unsub()

    return _unload
