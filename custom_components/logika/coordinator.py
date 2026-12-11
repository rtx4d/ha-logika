"""Polling coordinator and shared bus links."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (CONF_BAUDRATE, CONF_DEVICE_KEY, CONF_NT, CONF_PROTOCOL, CONF_SCAN_INTERVAL,
                    CONF_SERIAL_URL, CONF_TAGS, CONF_TIMEOUT, CONF_TRANSPORT, DEFAULT_BAUDRATE,
                    DEFAULT_SCAN_INTERVAL, DEFAULT_TIMEOUT, DOMAIN, TRANSPORT_SERIAL)
from .logika_proto import (DeviceInfo, LogikaError, LogikaLink, MeterDriver, Tag, TagValue,
                           create_transport, get_device)
from .logika_proto.devices import KIND_INFO

# read once for the device card, not polled as sensors
DEVICE_CARD_TAGS = {"serial", "devInfo"}

_LOGGER = logging.getLogger(__name__)


def link_id(data: dict) -> str:
    if data[CONF_TRANSPORT] == TRANSPORT_SERIAL:
        return f"serial:{data[CONF_SERIAL_URL]}"
    return f"{data[CONF_TRANSPORT]}:{data[CONF_HOST]}:{data[CONF_PORT]}"


def make_link(data: dict) -> LogikaLink:
    tr = create_transport(
        data[CONF_TRANSPORT], host=data.get(CONF_HOST), port=data.get(CONF_PORT),
        url=data.get(CONF_SERIAL_URL), baudrate=data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE),
        timeout=data.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
    return LogikaLink(tr, data[CONF_PROTOCOL])


@dataclass
class _SharedLink:
    link: LogikaLink
    users: int = 0


async def acquire_link(hass: HomeAssistant, data: dict) -> LogikaLink:
    """Devices on the same physical line (same host:port / serial port) share one link."""
    links: dict[str, _SharedLink] = hass.data.setdefault(DOMAIN, {}).setdefault("links", {})
    lid = link_id(data)
    if lid not in links:
        links[lid] = _SharedLink(make_link(data))
    links[lid].users += 1
    return links[lid].link


async def release_link(hass: HomeAssistant, data: dict) -> None:
    links: dict[str, _SharedLink] = hass.data.get(DOMAIN, {}).get("links", {})
    lid = link_id(data)
    sl = links.get(lid)
    if sl is None:
        return
    sl.users -= 1
    if sl.users <= 0:
        links.pop(lid)
        await sl.link.close()


class LogikaCoordinator(DataUpdateCoordinator[dict[str, TagValue]]):
    """Polls one meter."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, link: LogikaLink) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}",
                         update_interval=timedelta(seconds=interval))
        self.link = link
        self.device = get_device(entry.data[CONF_DEVICE_KEY])
        self.nt: int | None = entry.data.get(CONF_NT)
        self.driver: MeterDriver | None = None
        self.info: DeviceInfo | None = None
        self.tags: list[Tag] = []
        self._fail_count = 0

    async def _ensure_driver(self) -> MeterDriver:
        if self.driver is None:
            self.driver = await self.link.open_device(self.nt, self.device)
        return self.driver

    def _wanted_tags(self, driver: MeterDriver) -> list[Tag]:
        explicit = self.config_entry.options.get(CONF_TAGS)
        if explicit:
            out = []
            for key in explicit:
                try:
                    out.append(self.device.tag(key))
                except KeyError:
                    _LOGGER.warning("unknown tag %s for %s", key, self.device.key)
            return out
        return driver.default_tags()

    async def async_setup(self) -> None:
        """Identify the device and decide what to poll (called once before first refresh)."""
        try:
            driver = await self._ensure_driver()
            self.info = await driver.read_info()
            tags = self._wanted_tags(driver)
            if not self.config_entry.options.get(CONF_TAGS):
                # automatic mode: drop tags that the device reports as "no data" (unused inputs)
                probe = await driver.read_tags(tags)
                tags = [t for t in tags if (probe[t.key].value is not None
                        or t.tagdef.std_var == "NS" or t.tagdef.kind == KIND_INFO)
                        and t.tagdef.name not in DEVICE_CARD_TAGS]
            self.tags = tags
        except LogikaError as err:
            raise UpdateFailed(f"setup failed: {err}") from err

    async def _async_update_data(self) -> dict[str, TagValue]:
        try:
            driver = await self._ensure_driver()
            data = await driver.read_tags(self.tags)
        except (LogikaError, asyncio.TimeoutError) as err:
            self._fail_count += 1
            # make the next poll start with a fresh connection/session
            if self.driver is not None:
                bus = getattr(self.driver, "bus", None)
                if bus is not None and hasattr(bus, "reset"):
                    bus.reset()
            if self._fail_count >= 2:
                try:
                    await self.link.transport.close()
                except Exception:  # noqa: BLE001
                    pass
            raise UpdateFailed(str(err)) from err
        self._fail_count = 0
        return data

    def tag_value(self, key: str) -> Any:
        tv = (self.data or {}).get(key)
        return None if tv is None else tv.value
