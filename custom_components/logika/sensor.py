"""Sensors: measured values, totals, device clock, НС/ДС lists."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (EntityCategory, UnitOfEnergy, UnitOfMass, UnitOfPressure,
                                 UnitOfTemperature, UnitOfTime, UnitOfVolume, UnitOfVolumeFlowRate)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import LogikaConfigEntry
from .const import CONF_DEVICE_SERIAL, CONF_DISABLE_ZERO, CONF_SHOW_TAG_NAMES, DOMAIN
from .coordinator import DEVICE_CARD_TAGS, LogikaCoordinator
from .entity import LogikaEntity
from .logika_proto import Tag
from .logika_proto.devices import KIND_INFO, KIND_PARAMETER, KIND_TOTAL

PARALLEL_UPDATES = 0
DRIFT_HYSTERESIS = 3  # seconds


@dataclass(frozen=True)
class UnitMap:
    device_class: SensorDeviceClass | None
    unit: str | None
    factor: float = 1.0
    precision: int | None = None


_PRESSURE = {  # native unit -> kPa factor
    "кгс/см²": 98.0665, "кгс/см2": 98.0665, "МПа": 1000.0, "бар": 100.0, "кПа": 1.0, "кгс/м²": 0.00980665,
    "Па": 0.001,
}
_ENERGY = {"Гкал": UnitOfEnergy.GIGA_CALORIE, "ГДж": UnitOfEnergy.GIGA_JOULE, "МВт·ч": UnitOfEnergy.MEGA_WATT_HOUR,
           "МВт*ч": UnitOfEnergy.MEGA_WATT_HOUR, "кВт·ч": UnitOfEnergy.KILO_WATT_HOUR,
           "кВт*ч": UnitOfEnergy.KILO_WATT_HOUR, "Мкал": UnitOfEnergy.MEGA_CALORIE, "МДж": UnitOfEnergy.MEGA_JOULE}


def map_units(units: str | None, measure_kind: str | None) -> UnitMap:
    if not units:
        return UnitMap(None, None)
    u = units.strip()
    if u in ("°C", "'C", "°С"):
        return UnitMap(SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, precision=2)
    if u in _PRESSURE:
        return UnitMap(SensorDeviceClass.PRESSURE, UnitOfPressure.KPA, _PRESSURE[u], precision=1)
    if u in _ENERGY:
        return UnitMap(SensorDeviceClass.ENERGY, _ENERGY[u], precision=3)
    if u in ("м³/ч", "м3/ч"):
        return UnitMap(SensorDeviceClass.VOLUME_FLOW_RATE, UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR, precision=3)
    if u in ("м³", "м3"):
        dc = SensorDeviceClass.GAS if measure_kind == "G" else SensorDeviceClass.VOLUME
        return UnitMap(dc, UnitOfVolume.CUBIC_METERS, precision=3)
    if u == "т":
        return UnitMap(SensorDeviceClass.WEIGHT, UnitOfMass.KILOGRAMS, 1000.0, precision=0)
    if u == "кг":
        return UnitMap(SensorDeviceClass.WEIGHT, UnitOfMass.KILOGRAMS, precision=1)
    if u == "ч":
        return UnitMap(SensorDeviceClass.DURATION, UnitOfTime.HOURS, precision=2)
    if u == "т/ч":
        return UnitMap(None, "t/h", precision=3)
    if u in ("кВт", "МВт", "Гкал/ч", "ГДж/ч"):
        pw = {"кВт": ("kW", SensorDeviceClass.POWER), "МВт": ("MW", SensorDeviceClass.POWER)}
        if u in pw:
            return UnitMap(pw[u][1], pw[u][0], precision=3)
        return UnitMap(None, u, precision=4)
    return UnitMap(None, u)


def _is_service(tag: Tag) -> bool:
    td = tag.tagdef
    return td.std_var == "NS" or td.name in ("ДС", "НС", "НСа", "Т", "Д", "T") or td.data_type in ("Byte[]",)


def parse_device_clock(date_s: Any, time_s: Any) -> datetime | None:
    """Д ("dd-mm-yy") + Т ("hh:mm:ss") as device local time, assumed to be HA's time zone."""
    try:
        d, m, y = (int(x) for x in str(date_s).replace(".", "-").split("-"))
        hh, mi, ss = (int(x) for x in str(time_s).replace("-", ":").split(":"))
        return datetime(2000 + y if y < 100 else y, m, d, hh, mi, ss, tzinfo=dt_util.get_default_time_zone())
    except (TypeError, ValueError):
        return None


async def async_setup_entry(hass: HomeAssistant, entry: LogikaConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator: LogikaCoordinator = entry.runtime_data
    entities: list[SensorEntity] = []
    keys = {t.key for t in coordinator.tags}
    ent_reg = er.async_get(hass)
    serial = entry.data.get(CONF_DEVICE_SERIAL) or entry.entry_id
    for tag in coordinator.device.all_tags():
        # serial number / firmware are shown on the device card: drop older duplicate sensors
        if tag.tagdef.name in DEVICE_CARD_TAGS:
            uid = f"{coordinator.device.key}_{serial}_{tag.key}"
            if old_id := ent_reg.async_get_entity_id("sensor", DOMAIN, uid):
                ent_reg.async_remove(old_id)
    for tag in coordinator.tags:
        if tag.tagdef.name in DEVICE_CARD_TAGS:
            continue
        if tag.tagdef.std_var == "NS" or tag.tagdef.name in ("НС", "ДС"):
            entities.append(LogikaFlagsSensor(coordinator, tag))
        elif not _is_service(tag):
            entities.append(LogikaTagSensor(coordinator, tag))
    for ch in {t.channel_name for t in coordinator.tags}:
        if f"{ch}.Д" in keys and (f"{ch}.Т" in keys or f"{ch}.T" in keys):
            entities.append(LogikaClockDriftSensor(coordinator, ch))
        # the former "device time" timestamp sensor wrote a DB row on every poll: drop it
        old_uid = f"{coordinator.device.key}_{serial}_{ch}.clock"
        if old_id := ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid):
            ent_reg.async_remove(old_id)
    async_add_entities(entities)


# Friendlier names for service (info) tags; other info tags use their description as is
_INFO_NAMES = {"serial": "Серийный номер прибора"}


def show_tag_names(coordinator: LogikaCoordinator) -> bool:
    """Whether entity names start with the vendor designation (t1, НС, СТ1, Ти ...)."""
    e = coordinator.config_entry
    return bool(e.options.get(CONF_SHOW_TAG_NAMES, e.data.get(CONF_SHOW_TAG_NAMES, True)))


def _tag_name(coordinator: LogikaCoordinator, tag: Tag) -> str:
    desc = (tag.tagdef.description or tag.tagdef.name).strip()
    desc = re.sub(r"\s*,\s*(ч|м³|т|°C)$", "", desc)  # units are shown with the value anyway
    desc = desc[:1].upper() + desc[1:]
    prefix = f"{tag.channel_name} " if tag.tagdef.channel.numbered else ""
    if tag.tagdef.kind == KIND_INFO:
        desc = _INFO_NAMES.get(tag.tagdef.name, desc)
    if desc == tag.tagdef.name or not show_tag_names(coordinator):
        return f"{prefix}{desc}"
    return f"{prefix}{tag.tagdef.name} — {desc}"


def _key_for_id(tag: Tag) -> str:
    return tag.tagdef.name if not tag.tagdef.channel.numbered else f"{tag.channel_name}_{tag.tagdef.name}"


class LogikaTagSensor(LogikaEntity, SensorEntity):
    def __init__(self, coordinator: LogikaCoordinator, tag: Tag) -> None:
        super().__init__(coordinator, tag.key)
        self.tag = tag
        self.entity_id = f"sensor.{self._object_id(_key_for_id(tag))}"
        self._attr_name = _tag_name(coordinator, tag)
        td = tag.tagdef
        tv = (coordinator.data or {}).get(tag.key)
        units = tv.units if tv and tv.units else td.units
        self._map = map_units(units, coordinator.device.measure_kind)
        self._numeric = td.data_type in ("Single", "Double") or (
            td.data_type == "Int32" and self._map.device_class is not None)
        if self._numeric:
            self._attr_device_class = self._map.device_class
            self._attr_native_unit_of_measurement = self._map.unit
            self._attr_suggested_display_precision = self._map.precision
            if td.kind == KIND_TOTAL:
                self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            else:
                self._attr_state_class = SensorStateClass.MEASUREMENT
        if td.kind in (KIND_INFO, KIND_PARAMETER) or td.std_var == "SP":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if td.kind == KIND_PARAMETER:
            self._attr_entity_registry_enabled_default = False
        elif coordinator.config_entry.data.get(CONF_DISABLE_ZERO) and self._numeric and tv is not None:
            # only affects first registration: sensors reading 0 now are created disabled
            try:
                if float(tv.value) == 0:
                    self._attr_entity_registry_enabled_default = False
            except (TypeError, ValueError):
                pass
        self._attr_extra_state_attributes = {"tag": tag.key, "ordinal": td.ordinal}

    @property
    def available(self) -> bool:
        tv = (self.coordinator.data or {}).get(self.tag.key)
        return super().available and tv is not None and tv.value is not None

    @property
    def native_value(self) -> Any:
        tv = (self.coordinator.data or {}).get(self.tag.key)
        if tv is None or tv.value is None:
            return None
        v = tv.value
        if self._numeric:
            try:
                v = float(v) * self._map.factor
            except (TypeError, ValueError):
                return None
            if self.tag.tagdef.kind == KIND_TOTAL and v < 0:
                return None
            return v
        if isinstance(v, (bytes, bytearray)):
            return v.hex()
        if isinstance(v, list):
            return ", ".join(str(x) for x in v)
        s = str(v)
        return s[:255]


def flag_bits(coordinator: LogikaCoordinator, key: str) -> list[int] | None:
    """Active flag numbers of an НС/ДС tag (value may be bit list, bitmask bytes or text)."""
    tv = (coordinator.data or {}).get(key)
    if tv is None or tv.value is None:
        return None
    v = tv.value
    if isinstance(v, (bytes, bytearray)):
        return [i for i in range(len(v) * 8) if v[i // 8] & (1 << (i % 8))]
    if isinstance(v, (list, tuple)):
        return [int(x) for x in v]
    if isinstance(v, str):
        return [int(x) for x in v.replace(",", " ").split() if x.strip().isdigit()]
    return None


def flag_texts(coordinator: LogikaCoordinator, tag: Tag) -> dict[str, str | None]:
    bits = flag_bits(coordinator, tag.key) or []
    drv = coordinator.driver
    is_ns = tag.tagdef.name.startswith("НС")
    return {f"{tag.tagdef.name}{b:02d}": ((drv.ns_description(b) if drv and is_ns else "") or None) for b in bits}


class LogikaFlagsSensor(LogikaEntity, SensorEntity):
    """List of active НС (нештатные ситуации) / ДС (диагностические сообщения)."""

    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator: LogikaCoordinator, tag: Tag) -> None:
        super().__init__(coordinator, tag.key)
        self.tag = tag
        self.entity_id = f"sensor.{self._object_id(_key_for_id(tag))}"
        kind = "Нештатные ситуации" if tag.tagdef.name.startswith("НС") else "Диагностические сообщения"
        prefix = f"{tag.channel_name} " if tag.tagdef.channel.numbered else ""
        self._attr_name = (f"{prefix}{tag.tagdef.name} — {kind}" if show_tag_names(coordinator)
                           else f"{prefix}{kind}")

    def _bits(self) -> list[int] | None:
        return flag_bits(self.coordinator, self.tag.key)

    @property
    def native_value(self) -> str | None:
        bits = self._bits()
        if bits is None:
            return None
        return ", ".join(str(b) for b in bits) if bits else "нет"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        active = flag_texts(self.coordinator, self.tag)
        return {"count": len(active), "active": active, "tag": self.tag.key}


class LogikaClockDriftSensor(LogikaEntity, SensorEntity):
    """Device clock offset vs. the time the value was read (+ = device is ahead).

    The state only moves when the offset changes by more than DRIFT_HYSTERESIS seconds,
    so polling jitter does not produce a new database row on every poll.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: LogikaCoordinator, channel: str) -> None:
        super().__init__(coordinator, f"{channel}.clock_drift")
        self._ch = channel
        self.entity_id = f"sensor.{self._object_id('clock_drift')}"
        self._attr_name = "Расхождение часов прибора"
        self._drift: int | None = None
        self._update_drift()

    def _update_drift(self) -> None:
        c = self.coordinator
        date_tv = (c.data or {}).get(f"{self._ch}.Д")
        time_tv = (c.data or {}).get(f"{self._ch}.Т") or (c.data or {}).get(f"{self._ch}.T")
        if date_tv is None or time_tv is None:
            return
        dev = parse_device_clock(date_tv.value, time_tv.value)
        if dev is None:
            return
        read_at = time_tv.timestamp.replace(tzinfo=dev.tzinfo)  # local time of the read
        drift = round((dev - read_at).total_seconds())
        if self._drift is None or abs(drift - self._drift) > DRIFT_HYSTERESIS:
            self._drift = drift

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_drift()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> int | None:
        return self._drift
