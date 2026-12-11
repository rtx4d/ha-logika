"""Binary sensor: any active НС (нештатная ситуация) on the device."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LogikaConfigEntry
from .coordinator import LogikaCoordinator
from .entity import LogikaEntity
from .sensor import flag_bits, flag_texts

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: LogikaConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator: LogikaCoordinator = entry.runtime_data
    ns_tags = [t for t in coordinator.tags if t.tagdef.name.startswith("НС") and
               (t.tagdef.std_var == "NS" or t.tagdef.name == "НС")]
    if ns_tags:
        async_add_entities([LogikaProblemSensor(coordinator, ns_tags)])


class LogikaProblemSensor(LogikaEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: LogikaCoordinator, tags) -> None:
        super().__init__(coordinator, "ns_active")
        self._tags = tags
        self.entity_id = f"binary_sensor.{self._object_id('ns')}"
        self._attr_name = "Нештатная ситуация"

    @property
    def is_on(self) -> bool | None:
        states = [flag_bits(self.coordinator, t.key) for t in self._tags]
        if all(s is None for s in states):
            return None
        return any(s for s in states if s)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for t in self._tags:
            out.update(flag_texts(self.coordinator, t))
        return {"active": out}
