"""Driver for SPBus (X6) devices: СПТ961/962/963, СПГ761/762/763, СПЕ542/543.

Catalogue tag kinds (raw "Type" = Tag6NodeType):
 * 1  plain parameter "NNN"            -> ReadParam (channel, ordinal)
 * 16 structure header                 -> not readable by itself (Kind None), skipped
 * 17 structure member "NNNнII"        -> ReadIdxParam (channel, ordinal, index, 1), runs merged
 * 32 array "NNN" with Count elements  -> ReadIdxParam over all elements; value is a list

Engineering units: X6 devices report the units string together with every value, so units
come from the last reply (there is no EU-code table to decode, unlike 4M devices).

НС (нештатные ситуации): newer devices (.1/.2/.3/.4 series, 962, 963, 961М, 543) publish the
list of current НС in array parameter 094 ("НСт", 100 elements). Its value is returned as a
sorted list[int] of НС numbers. Older devices have no such parameter.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from .base import DeviceInfo, MeterDriver, TagValue
from .devices import FAMILY_6N, KIND_INFO, KIND_REALTIME, KIND_TOTAL, DeviceDef, Tag
from .spbus import MAX_PARAMS_AT_ONCE, SPBusBus, identify_x6, is_error_value

_LOGGER = logging.getLogger(__name__)

NODE_TAG = 1
NODE_STRUCT = 0x10
NODE_STAG = 0x11
NODE_ARRAY = 0x20

NS_ORDINAL = 94  # "НСт": list of current НС messages
NS_EARLY_STOP = True  # stop reading 094 at the first empty element (the list is compacted)

_NS_RE = re.compile(r"(?:НС|HC|NS)\s*(\d+)", re.IGNORECASE)
_LEAD_NUM_RE = re.compile(r"^\s*(\d+)")


def convert_value(raw: str, data_type: str | None) -> Any:
    """Device text -> float/int/str. Unparseable numbers are returned as text (like the vendor)."""
    s = raw.strip()
    if data_type == "Double":
        try:
            return float(s.replace(",", "."))
        except ValueError:
            return s
    if data_type == "Int32":
        try:
            return int(s)
        except ValueError:
            try:
                f = float(s.replace(",", "."))
                return int(f) if f.is_integer() else f
            except ValueError:
                return s
    return s


def _ns_element_empty(s: str) -> bool:
    s = s.strip()
    return not s or (len(s) == 1 and not s.isdecimal())


def parse_ns_list(elements: list[str]) -> list[int]:
    """Extract НС numbers from 094 elements ("НС05", "НС05т1", "05", "-", ...).

    The element format (1, 6 or 12 characters) is not documented in the vendor code; we take
    every "НС<n>" occurrence, or a leading number, and ignore 1-character placeholders.
    """
    out: set[int] = set()
    for e in elements:
        if e is None or is_error_value(e) or _ns_element_empty(e):
            continue
        found = _NS_RE.findall(e)
        if found:
            out.update(int(x) for x in found)
            continue
        m = _LEAD_NUM_RE.match(e)
        if m:
            out.add(int(m.group(1)))
    return sorted(out)


def _node_type(tag: Tag) -> int:
    return tag.tagdef.raw.get("Type") or NODE_TAG


def _index(tag: Tag) -> int | None:
    return tag.tagdef.raw.get("Index")


def is_ns_tag(tag: Tag) -> bool:
    td = tag.tagdef
    return td.channel.key == "0" and td.ordinal == NS_ORDINAL and _node_type(tag) == NODE_ARRAY


class Meter6(MeterDriver):
    def __init__(self, bus: SPBusBus, device: DeviceDef, nt: int | None) -> None:
        super().__init__(device, nt)
        self.bus = bus
        self._eu: dict[str, str] = {}
        self.last_ns_raw: list[str] = []

    def units(self, tag: Tag) -> str | None:
        return self._eu.get(tag.key) or tag.tagdef.units or None

    def default_tags(self) -> list[Tag]:
        """Realtime + totals + info. On heat/gas meters the "к" channels (raw sensor inputs:
        current, resistance, pulse counts and calibration factors) are left out."""
        skip_k = self.device.measure_kind in ("T", "G")
        return [t for t in self.device.all_tags()
                if t.tagdef.kind in (KIND_REALTIME, KIND_TOTAL, KIND_INFO)
                and _node_type(t) != NODE_STRUCT
                and not (skip_k and t.tagdef.channel.key == "к")]

    # ---------------- reading
    async def read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        async with self.bus.lock:
            return await self._read_tags(tags)

    async def _read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        res: dict[str, TagValue] = {}
        plain: list[Tag] = []
        members: dict[tuple[int, int], list[Tag]] = {}
        arrays: list[Tag] = []
        for t in tags:
            nt_ = _node_type(t)
            if nt_ == NODE_STRUCT:
                res[t.key] = TagValue(t.key, None, None, error="structure node is not readable")
            elif nt_ == NODE_ARRAY:
                arrays.append(t)
            elif _index(t) is not None:
                members.setdefault((t.channel_no, t.tagdef.ordinal), []).append(t)
            else:
                plain.append(t)

        for i in range(0, len(plain), MAX_PARAMS_AT_ONCE):
            chunk = plain[i:i + MAX_PARAMS_AT_ONCE]
            vals = await self.bus.read_params(self.nt, [(t.channel_no, t.tagdef.ordinal) for t in chunk])
            for t, (v, eu) in zip(chunk, vals):
                res[t.key] = self._make_value(t, v, eu)

        for (ch, ordn), group in members.items():
            for run in _index_runs(group):
                start = _index(run[0])
                vals = await self.bus.read_index(self.nt, ch, ordn, start, _index(run[-1]) - start + 1)
                for t in run:
                    v, eu = vals[_index(t) - start]
                    res[t.key] = self._make_value(t, v, eu)

        for t in arrays:
            res[t.key] = await self._read_array(t)

        return {t.key: res[t.key] for t in tags}

    def _make_value(self, t: Tag, v: str, eu: str) -> TagValue:
        if is_error_value(v):
            return TagValue(t.key, None, self.units(t), error=v.strip())
        eu = eu.strip()
        if eu:
            self._eu[t.key] = eu
        return TagValue(t.key, convert_value(v, t.tagdef.data_type), self.units(t))

    async def _read_array(self, t: Tag) -> TagValue:
        count = int(t.tagdef.raw.get("Count") or 0)
        ns = is_ns_tag(t)
        elems: list[tuple[str, str]] = []
        for start in range(0, count, MAX_PARAMS_AT_ONCE):
            n = min(MAX_PARAMS_AT_ONCE, count - start)
            chunk = await self.bus.read_index(self.nt, t.channel_no, t.tagdef.ordinal, start, n)
            elems += chunk
            if ns and NS_EARLY_STOP and any(is_error_value(v) or _ns_element_empty(v) for v, _ in chunk):
                break
        if elems and all(is_error_value(v) for v, _ in elems):
            return TagValue(t.key, None, None, error=elems[0][0].strip())
        eu = next((e.strip() for _, e in elems if e.strip()), "")
        if eu:
            self._eu[t.key] = eu
        if ns:
            self.last_ns_raw = [v for v, _ in elems]
            return TagValue(t.key, parse_ns_list(self.last_ns_raw), None)
        values = [None if is_error_value(v) else convert_value(v, t.tagdef.data_type) for v, _ in elems]
        return TagValue(t.key, values, self.units(t))

    # ---------------- info
    async def read_info(self) -> DeviceInfo:
        info = DeviceInfo(self.device.key, self.device.caption)
        async with self.bus.lock:
            ident = (await self.bus.read_params(self.nt, [(0, 99)]))[0][0]
            extra: dict[str, Any] = {"ident": ident}
            if self.device.family == FAMILY_6N:
                sn, _ = (await self.bus.read_index(self.nt, 0, 99, 1, 1))[0]
                if not is_error_value(sn):
                    info.serial = sn.strip()
            dev_no, _ = (await self.bus.read_params(self.nt, [(0, 8)]))[0]
            if not is_error_value(dev_no):
                extra["device_no"] = dev_no.strip()  # user-assigned "номер прибора" (008)
        if not is_error_value(ident):
            info.version = ident.strip()
            try:
                key, model = identify_x6(ident)
            except Exception:  # noqa: BLE001 - informational only
                key, model = None, None
            if key and key != self.device.key:
                _LOGGER.warning("device at NT=%s identifies as %s, expected %s", self.nt, key, self.device.key)
            info.model = model
        info.extra = extra
        return info

    async def close(self) -> None:
        """SPBus has no sessions; the shared transport is closed by the link."""


def _index_runs(group: list[Tag]) -> list[list[Tag]]:
    """Split members of one structure into runs of consecutive indices (<= MAX_PARAMS_AT_ONCE)."""
    by_idx: dict[int, list[Tag]] = {}
    for t in group:
        by_idx.setdefault(_index(t), []).append(t)
    runs: list[list[Tag]] = []
    cur: list[Tag] = []
    first = last = None
    for idx in sorted(by_idx):
        if cur and (idx != last + 1 or idx - first >= MAX_PARAMS_AT_ONCE):
            runs.append(cur)
            cur = []
        if not cur:
            first = idx
        cur += by_idx[idx]
        last = idx
    if cur:
        runs.append(cur)
    return runs
