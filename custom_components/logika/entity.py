"""Base entity."""
from __future__ import annotations

import re

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_DEVICE_SERIAL, DOMAIN
from .coordinator import LogikaCoordinator

_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "j", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
})


def slug(s: str) -> str:
    s = s.lower().translate(_TRANSLIT)
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


class LogikaEntity(CoordinatorEntity[LogikaCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: LogikaCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        dev = coordinator.device
        serial = entry.data.get(CONF_DEVICE_SERIAL) or entry.entry_id
        self._serial = serial
        self._attr_unique_id = f"{dev.key}_{serial}_{key}"
        info = coordinator.info
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{dev.key}_{serial}")},
            manufacturer="НПФ Логика",
            model=dev.caption,
            model_id=dev.key,
            name=f"{dev.caption} №{serial}",
            serial_number=str(serial),
            sw_version=(info.version if info else None),
        )

    def _object_id(self, key: str) -> str:
        return slug(f"{self.coordinator.device.key}_{self._serial}_{key}")
