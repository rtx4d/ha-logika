"""Driver for legacy memory-mapped M4 devices (family 4L): СПТ941 (мод. 01-08), СПТ941.10/11,
СПТ942, СПТ943 (rev. <3), СПГ741.

These devices have no tag-oriented requests: every value is read from device RAM (ReadRAM,
up to 64 bytes per request) or FLASH (ReadFlash, 64-byte pages, up to 8 pages per request)
at an address taken from the tag table and decoded according to its binary type
(see l4types). Totals are kept as an integer+float pair in FLASH plus a float increment in RAM
("addon") that is added to the FLASH value.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .base import DeviceInfo, MeterDriver, TagValue
from .devices import DeviceDef, Tag
from .errors import LogikaDeviceError
from .l4types import BinaryType, get_mfloat, get_value, parse_binary_type, size_of
from .m4 import FLASH_PAGE, MAX_RAM_REQUEST, M4Bus
from .meter4m import P_UNITS_T, Q_UNITS_T, gas_pressure_units

_LOGGER = logging.getLogger(__name__)

PARAMS_FLASH_ADDR = 512  # parameter database (16-byte dbentry records) start in FLASH
MAX_RAM_GAP = 16  # merge RAM reads separated by at most this many unused bytes
MAX_FLASH_PAGE_GAP = 1  # merge FLASH page runs separated by at most this many unneeded pages

# --- engineering units ----------------------------------------------------------------------

# device key -> (EU setting tags, kind). "heat": single ЕИ parameter -> [P]/[Q];
# "gas": one tag per pressure channel, value & 3 -> pressure units (key = tag name).
_EU_RULES: dict[str, tuple[list[str], str]] = {
    "SPT941_10": (["ОБЩ.ЕИ"], "heat"),
    "SPT942": (["ОБЩ.ЕИ"], "heat"),
    "SPT943": (["ОБЩ.ЕИ"], "heat"),
    "SPG741": (["ОБЩ.[P1]", "ОБЩ.[dP1]", "ОБЩ.[P2]", "ОБЩ.[dP2]", "ОБЩ.[dP3]", "ОБЩ.[Pб]", "ОБЩ.[P3]",
                "ОБЩ.[P4]"], "gas"),
    # SPT941 (мод. 01-08) has no units setting: [P]/[Q] placeholders stay as they are
}


def heat_eu_dict(eu_value: Any) -> dict[str, str]:
    """ЕИ parameter ("0"/"1"/"2") -> units for [P] and [Q]; anything else means the default."""
    s = str(eu_value).strip() if eu_value is not None else ""
    idx = {"1": 1, "2": 2}.get(s, 0)
    return {"[P]": P_UNITS_T[idx], "[Q]": Q_UNITS_T[idx]}


def gas_eu_entry(eu_value: Any) -> str:
    try:
        v = int(str(eu_value).strip())
    except (TypeError, ValueError):
        return ""
    return gas_pressure_units(v & 3)


# --- СПГ741: parameters whose DB slot depends on the sensor scheme (СП) ----------------------

_SPG741_SP_PARAM_MAP = (
    ("P1", "dP3", "dP1", "Pб", "P3", "t1", "t2", "Qр1", "Qр2"),
    ("P1", "dP3", "P2", "Pб", "P3", "t1", "t2", "Qр1", "Qр2"),
    ("P1", "dP3", "P2", "dP1", "dP2", "t1", "t2", "Qр1", "Qр2"),
    ("P1", "dP2", "P2", "Pб", "dP1", "t1", "t2", "Qр1", "Qр2"),
    ("P1", "dP2", "P2", "dP1", "P3", "t1", "t2", "Qр1", "Qр2"),
    ("P1", "dP3", "dP1", "Pб", "P3", "t1", "t3", "Qр1", ""),
    ("P1", "dP3", "dP1", "P3", "P4", "t1", "t3", "Qр1", ""),
)
_SPG741_SENSOR_VARS = ("ВД", "ТД", "ВП", "НП", "ЦИ", "КС", "КВ", "КН", "УВ", "УН", "Vн")
_SPG741_FALLBACK_ORDINAL = 103  # slot used by the vendor software for parameters absent in the scheme


def spg741_mapped_ordinal(name: str, sp: int) -> int | None:
    """DB ordinal of a scheme-dependent СПГ741 parameter like "ВП/P1" for scheme `sp`,
    or None if the scheme has no such sensor/variable."""
    parts = name.split("/")
    if len(parts) != 2:
        raise ValueError(f"недопустимое имя параметра СПГ741: {name}")
    if not 0 <= sp < len(_SPG741_SP_PARAM_MAP):
        raise ValueError(f"недопустимое значение СП СПГ741: {sp}")
    try:
        sensor = _SPG741_SP_PARAM_MAP[sp].index(parts[1])
        var = _SPG741_SENSOR_VARS.index(parts[0])
    except ValueError:
        return None
    return 100 + sensor * 11 + var


def spg741_mapped_address(name: str, sp: int) -> int:
    ordinal = spg741_mapped_ordinal(name, sp)
    if ordinal is None:
        ordinal = _SPG741_FALLBACK_ORDINAL
    return PARAMS_FLASH_ADDR + ordinal * 16


def is_spg741_mapped(device_key: str, ordinal: int) -> bool:
    return device_key == "SPG741" and 200 <= ordinal < 300


# --- address computation --------------------------------------------------------------------

@dataclass(frozen=True)
class TagLayout:
    """Where and how a tag instance is stored."""

    btype: BinaryType
    in_ram: bool
    addr: int
    size: int
    addon_addr: int | None = None  # RAM float added to the value (totals)


def tag_layout(device_key: str, tag: Tag, sp: int | None = None) -> TagLayout:
    """Compute the real address of `tag`. Channel 2 (ТВ2) values are shifted by ChannelOffset.

    `sp` (СПГ741 sensor scheme) is required only for СПГ741 parameters 200..299.
    """
    raw = tag.tagdef.raw
    bt = parse_binary_type(raw["InternalType"])
    size = size_of(bt)
    if is_spg741_mapped(device_key, tag.tagdef.ordinal):
        if sp is None:
            raise ValueError("СПГ741 sensor scheme (СП) is required for this parameter")
        return TagLayout(bt, False, spg741_mapped_address(tag.tagdef.name, sp), size)
    addr = raw.get("Address")
    if addr is None:
        raise ValueError(f"tag {tag.key} has no address")
    second = tag.channel_no == 2
    if second and raw.get("ChannelOffset") is not None:
        addr += raw["ChannelOffset"]
    addon = raw.get("Addon")
    if addon is not None and second and raw.get("AddonOffset") is not None:
        addon += raw["AddonOffset"]
    in_ram = bool(raw.get("InRAM"))
    return TagLayout(bt, in_ram, addr, size, None if in_ram else addon)


def plan_ram_reads(ranges: list[tuple[int, int]], max_len: int = MAX_RAM_REQUEST,
                   max_gap: int = MAX_RAM_GAP) -> list[tuple[int, int]]:
    """Merge (addr, size) ranges into as few (addr, length) requests of <= max_len bytes as
    sensible: ranges overlapping or separated by <= max_gap bytes share a request."""
    out: list[list[int]] = []
    for addr, size in sorted(set(ranges)):
        if out:
            start, length = out[-1]
            end = start + length
            new_end = max(end, addr + size)
            if addr - end <= max_gap and new_end - start <= max_len:
                out[-1][1] = new_end - start
                continue
        out.append([addr, size])
    return [(a, n) for a, n in out]


def plan_flash_reads(pages: set[int], max_gap: int = MAX_FLASH_PAGE_GAP) -> list[tuple[int, int]]:
    """Group page numbers into (start_page, count) runs, bridging small gaps."""
    out: list[list[int]] = []
    for p in sorted(pages):
        if out and p - (out[-1][0] + out[-1][1]) <= max_gap:
            out[-1][1] = p - out[-1][0] + 1
        else:
            out.append([p, 1])
    return [(a, n) for a, n in out]


def _pages_of(addr: int, size: int) -> range:
    return range(addr // FLASH_PAGE, (addr + size - 1) // FLASH_PAGE + 1)


class _RamImage:
    """Sparse RAM snapshot assembled from several ReadRAM replies."""

    def __init__(self) -> None:
        self._blocks: list[tuple[int, bytes]] = []
        self.failed: dict[tuple[int, int], LogikaDeviceError] = {}

    def add(self, addr: int, data: bytes) -> None:
        self._blocks.append((addr, data))

    def get(self, addr: int, size: int) -> bytes | None:
        for start, data in self._blocks:
            if start <= addr and addr + size <= start + len(data):
                return data[addr - start:addr - start + size]
        return None


def _to_int_if_integral(v: Any) -> Any:
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


class Meter4L(MeterDriver):
    def __init__(self, bus: M4Bus, device: DeviceDef, nt: int | None) -> None:
        super().__init__(device, nt)
        self.bus = bus
        self._eu: dict[str, str] | None = None
        self._sp: int | None = None  # СПГ741 sensor scheme, read once per instance
        self._flash: dict[int, bytes] = {}  # page number -> 64 bytes, valid within one read

    # ---------------- low level
    async def _select(self) -> None:
        # 4L reads always go through the system channel (M4_MeterChannel.SYS)
        await self.bus.select(self.nt, expected_ident=self.device.ident_word,
                              fast_init=self.device.raw.get("SupportsFastSessionInit", True),
                              session_timeout=self.device.raw.get("SessionTimeout", 60))

    async def _read_ram(self, addr: int, n: int) -> bytes:
        await self._select()
        return await self.bus.read_ram(self.nt, addr, n)

    async def _cache_flash_pages(self, pages: set[int]) -> None:
        missing = {p for p in pages if p not in self._flash}
        for start, count in plan_flash_reads(missing):
            await self._select()
            data = await self.bus.read_flash_pages(self.nt, start, count)
            for i in range(count):
                self._flash[start + i] = data[i * FLASH_PAGE:(i + 1) * FLASH_PAGE]

    def _flash_bytes(self, addr: int, size: int) -> bytes:
        buf = b"".join(self._flash[p] for p in _pages_of(addr, size))
        off = addr % FLASH_PAGE
        return buf[off:off + size]

    def invalidate_flash_cache(self) -> None:
        self._flash.clear()

    async def _get_spg741_sp(self) -> int:
        if self._sp is None:
            await self._cache_flash_pages(set(_pages_of(PARAMS_FLASH_ADDR, 16)))
            text, _ = get_value(BinaryType.dbentry, self._flash_bytes(PARAMS_FLASH_ADDR, 16))
            sp = int(float(str(text).strip()))
            if not 0 <= sp < len(_SPG741_SP_PARAM_MAP):
                raise ValueError(f"недопустимое значение СП СПГ741: {sp}")
            self._sp = sp
        return self._sp

    async def _read_ram_ranges(self, ranges: list[tuple[int, int]]) -> _RamImage:
        img = _RamImage()
        for addr, n in plan_ram_reads(ranges):
            try:
                img.add(addr, await self._read_ram(addr, n))
            except LogikaDeviceError as err:
                # a merged request may touch a forbidden area: fall back to exact requests
                inner = [r for r in set(ranges) if addr <= r[0] and r[0] + r[1] <= addr + n]
                if len(inner) == 1 and inner[0] == (addr, n):
                    img.failed[inner[0]] = err
                    continue
                for a, s in sorted(inner):
                    try:
                        img.add(a, await self._read_ram(a, s))
                    except LogikaDeviceError as err2:
                        img.failed[(a, s)] = err2
        return img

    # ---------------- engineering units
    async def _eu_dict(self) -> dict[str, str]:
        if self._eu is not None:
            return self._eu
        eu: dict[str, str] = {}
        rule = _EU_RULES.get(self.device.key)
        if rule:
            keys, kind = rule
            tags = [self.device.tag(k) for k in keys]
            vals = await self._read_values(tags)
            if kind == "heat":
                eu = heat_eu_dict(vals[tags[0].key].value)
            else:
                for t in tags:
                    eu[t.tagdef.name] = gas_eu_entry(vals[t.key].value)
        self._eu = eu
        return eu

    def units(self, tag: Tag) -> str | None:
        u = tag.tagdef.units
        if u and self._eu:
            return self._eu.get(u, u)
        return u

    # ---------------- reading
    async def read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        async with self.bus.lock:
            return await self._read_tags(tags)

    async def _read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        # FLASH holds totals and settings that change between polls: start with an empty cache
        self.invalidate_flash_cache()
        if any((t.tagdef.units or "").startswith("[") for t in tags):
            await self._eu_dict()
        res = await self._read_values(tags)
        for t in tags:
            res[t.key].units = self.units(t)
        return res

    async def _read_values(self, tags: list[Tag]) -> dict[str, TagValue]:
        layouts: dict[str, TagLayout | Exception] = {}
        sp: int | None = None
        if any(is_spg741_mapped(self.device.key, t.tagdef.ordinal) for t in tags):
            try:
                sp = await self._get_spg741_sp()
            except ValueError as err:
                _LOGGER.warning("%s: cannot determine sensor scheme (СП): %s", self.device.key, err)
        for t in tags:
            try:
                layouts[t.key] = tag_layout(self.device.key, t, sp)
            except ValueError as err:
                layouts[t.key] = err

        ram_ranges: list[tuple[int, int]] = []
        pages: set[int] = set()
        for lay in layouts.values():
            if isinstance(lay, Exception):
                continue
            if lay.in_ram:
                ram_ranges.append((lay.addr, lay.size))
            else:
                pages.update(_pages_of(lay.addr, lay.size))
                if lay.addon_addr is not None:
                    ram_ranges.append((lay.addon_addr, 4))
        if pages:
            await self._cache_flash_pages(pages)
        ram = await self._read_ram_ranges(ram_ranges) if ram_ranges else _RamImage()

        res: dict[str, TagValue] = {}
        for t in tags:
            lay = layouts[t.key]
            res[t.key] = self._decode(t, lay, ram)
        return res

    def _decode(self, t: Tag, lay: TagLayout | Exception, ram: _RamImage) -> TagValue:
        tv = TagValue(t.key, None, t.tagdef.units)
        if isinstance(lay, Exception):
            tv.error = str(lay)
            return tv
        try:
            if lay.in_ram:
                buf = ram.get(lay.addr, lay.size)
                if buf is None:
                    err = ram.failed.get((lay.addr, lay.size))
                    tv.error = f"ошибка {err.code}" if err else "#н/д"
                    return tv
                value, _ = get_value(lay.btype, buf)
            else:
                value, tv.oper = get_value(lay.btype, self._flash_bytes(lay.addr, lay.size))
                if lay.addon_addr is not None:
                    add = ram.get(lay.addon_addr, 4)
                    if add is None:
                        err = ram.failed.get((lay.addon_addr, 4))
                        tv.error = f"ошибка {err.code}" if err else "#н/д"
                        return tv
                    value = float(value) + get_mfloat(add, 0)
        except (ValueError, IndexError, KeyError) as err:
            tv.error = f"ошибка декодирования: {err}"
            return tv
        tv.value = self._post_process(t, value)
        return tv

    def _post_process(self, t: Tag, value: Any) -> Any:
        # СПТ941.10/11 stores only the last digit of the model number
        if self.device.key == "SPT941_10" and t.tagdef.name.lower() == "model" \
                and isinstance(value, str) and len(value) == 1:
            value = "1" + value
        # integer settings stored as floats (СПТ941: СП, NT, ИД, ТС)
        if t.tagdef.data_type == "Int32":
            value = _to_int_if_integral(value)
        return value

    # ---------------- info / session
    async def read_info(self) -> DeviceInfo:
        info = DeviceInfo(self.device.key, self.device.caption)
        want = [k for k in ("ОБЩ.serial", "ОБЩ.model", "ОБЩ.ИД", "ОБЩ.NT")
                if self.device.find(*k.split(".")) is not None]
        async with self.bus.lock:
            vals = await self._read_tags([self.device.tag(k) for k in want]) if want else {}
        if "ОБЩ.serial" in vals and vals["ОБЩ.serial"].value is not None:
            info.serial = str(vals["ОБЩ.serial"].value)
        if "ОБЩ.model" in vals and vals["ОБЩ.model"].value:
            info.model = str(vals["ОБЩ.model"].value)
        info.extra = {k: v.value for k, v in vals.items()}
        hs = self.bus._active.ident if self.bus._active else None  # noqa: SLF001
        if hs:
            info.version = str(hs.ver)
            info.extra["hw_version"] = hs.ver
        return info

    async def close(self) -> None:
        async with self.bus.lock:
            await self.bus.close_session(self.nt)
