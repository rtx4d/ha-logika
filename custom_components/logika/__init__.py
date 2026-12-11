"""Logika (НПФ Логика) heat / gas / energy meters integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed

from .logika_proto import all_devices
from .coordinator import LogikaCoordinator, acquire_link, release_link

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

type LogikaConfigEntry = ConfigEntry[LogikaCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: LogikaConfigEntry) -> bool:
    await hass.async_add_executor_job(all_devices)  # load the device catalogue off the event loop
    link = await acquire_link(hass, dict(entry.data))
    coordinator = LogikaCoordinator(hass, entry, link)
    try:
        await coordinator.async_setup()
    except UpdateFailed as err:
        await release_link(hass, dict(entry.data))
        raise ConfigEntryNotReady(str(err)) from err
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        await release_link(hass, dict(entry.data))
        raise
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: LogikaConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LogikaConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        coordinator: LogikaCoordinator = entry.runtime_data
        if coordinator.driver is not None:
            try:
                await coordinator.driver.close()
            except Exception:  # noqa: BLE001
                pass
        await release_link(hass, dict(entry.data))
    return ok
