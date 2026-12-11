"""Driver for tag-oriented M4 devices (family 4M): СПТ940, СПТ941.20, СПТ943 rev3, СПТ944,
СПГ740, СПГ742, ЛГК410."""
from __future__ import annotations

import logging

from .base import DeviceInfo, MeterDriver, TagValue
from .devices import DeviceDef, Tag
from .errors import LogikaDeviceError
from .m4 import MAX_TAGS_AT_ONCE, M4Bus

_LOGGER = logging.getLogger(__name__)

P_UNITS_T = ["кгс/см²", "МПа", "бар"]
Q_UNITS_T = ["Гкал", "ГДж", "МВт·ч"]


def gas_pressure_units(v: int) -> str:
    return {1: "МПа", 2: "кгс/см²", 3: "кгс/м²"}.get(v, "кПа")


# Tags carrying engineering-unit settings and how to turn them into a units dictionary
_EU_RULES: dict[str, tuple[list[str], str]] = {
    "SPT941_20": (["ОБЩ.ЕИ/P", "ОБЩ.ЕИ/Q"], "heat"),
    "SPT940": (["ОБЩ.ЕИ/P", "ОБЩ.ЕИ/Q"], "heat"),
    "SPT944": (["ОБЩ.ЕИ/P", "ОБЩ.ЕИ/Q"], "heat"),
    "SPT943rev3": (["ОБЩ.ЕИ", "ОБЩ.ЕИ"], "heat"),
    "SPG740": (["ОБЩ.[Pб]", "ОБЩ.[P1]", "ОБЩ.[dP1]", "ОБЩ.[P2]"], "gas"),
    "SPG742": (["ОБЩ.[P1]", "ОБЩ.[dP1]", "ОБЩ.[P2]", "ОБЩ.[dP2]", "ОБЩ.[P3]", "ОБЩ.[dP3]", "ОБЩ.[dP4]", "ОБЩ.[Pб]"], "gas"),
}

# Serial number tag is 24-bit on these devices (upper byte is something else)
_SERIAL_24BIT = {"SPT941_20", "SPG742"}


def _to_int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


class Meter4M(MeterDriver):
    def __init__(self, bus: M4Bus, device: DeviceDef, nt: int | None) -> None:
        super().__init__(device, nt)
        self.bus = bus
        self._eu: dict[str, str] | None = None

    async def _select(self) -> None:
        await self.bus.select(self.nt, expected_ident=self.device.ident_word,
                              fast_init=self.device.raw.get("SupportsFastSessionInit", True),
                              session_timeout=self.device.raw.get("SessionTimeout", 60))

    async def _read_raw(self, tags: list[Tag]) -> list[tuple]:
        out = []
        for i in range(0, len(tags), MAX_TAGS_AT_ONCE):
            chunk = tags[i:i + MAX_TAGS_AT_ONCE]
            await self._select()
            out += await self.bus.read_tags(self.nt, [(t.channel_no, t.tagdef.ordinal) for t in chunk])
        return out

    async def _eu_dict(self) -> dict[str, str]:
        if self._eu is not None:
            return self._eu
        rule = _EU_RULES.get(self.device.key)
        eu: dict[str, str] = {}
        if rule:
            keys, kind = rule
            tags = [self.device.tag(k) for k in dict.fromkeys(keys)]
            vals = {t.key: v for t, (v, _) in zip(tags, await self._read_raw(tags))}
            if kind == "heat":
                p, q = _to_int(vals.get(keys[0])), _to_int(vals.get(keys[1]))
                eu["[P]"] = P_UNITS_T[p if p < len(P_UNITS_T) else 0]
                eu["[Q]"] = Q_UNITS_T[q if q < len(Q_UNITS_T) else 0]
            else:
                for k in keys:
                    eu[self.device.tag(k).tagdef.name] = gas_pressure_units(_to_int(vals.get(k)))
        self._eu = eu
        return eu

    def units(self, tag: Tag) -> str | None:
        u = tag.tagdef.units
        if u and self._eu:
            return self._eu.get(u, u)
        return u

    async def read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        async with self.bus.lock:
            return await self._read_tags(tags)

    async def _read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        if any((t.tagdef.units or "").startswith("[") for t in tags):
            await self._eu_dict()
        raw = await self._read_raw(tags)
        res = {}
        for t, (v, oper) in zip(tags, raw):
            err = None
            if isinstance(v, LogikaDeviceError):
                err, v = f"ошибка {v.code}", None
            elif v is None:
                err = "#н/д"
            if t.tagdef.ordinal == 8256 and self.device.key in _SERIAL_24BIT and isinstance(v, int):
                v &= 0xFFFFFF
            res[t.key] = TagValue(t.key, v, self.units(t), oper, err)
        return res

    async def read_info(self) -> DeviceInfo:
        info = DeviceInfo(self.device.key, self.device.caption)
        want = [k for k in ("ОБЩ.serial", "ОБЩ.devInfo", "ОБЩ.ИД", "ОБЩ.NT") if self.device.find(*k.split(".")) is not None]
        async with self.bus.lock:
            vals = await self._read_tags([self.device.tag(k) for k in want])
        if "ОБЩ.serial" in vals and vals["ОБЩ.serial"].value is not None:
            info.serial = str(vals["ОБЩ.serial"].value)
        if "ОБЩ.devInfo" in vals:
            info.version = vals["ОБЩ.devInfo"].value
        info.extra = {k: v.value for k, v in vals.items()}
        hs = self.bus._active.ident if self.bus._active else None  # noqa: SLF001
        if hs:
            info.extra["hw_version"] = hs.ver
        return info

    async def close(self) -> None:
        async with self.bus.lock:
            await self.bus.close_session(self.nt)
