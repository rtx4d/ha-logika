"""Device catalogue (generated devices.json) and tag addressing.

Tag addressing: every tag instance has a key "<channel>.<name>", where <channel> is the
channel key for single-instance channels starting at 0 (e.g. "ОБЩ", "0") or key+number
for numbered channels ("ТВ1", "т3", "п1").
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache

# Tag kinds (TagKind enum of the vendor software)
KIND_PARAMETER = 1
KIND_REALTIME = 16
KIND_TOTAL = 17
KIND_INFO = 32

FAMILY_4M = "4M"  # M4 protocol, tag-oriented (ReadTags)
FAMILY_4L = "4L"  # M4 protocol, legacy memory-mapped (ReadRAM/ReadFlash)
FAMILY_6 = "6"  # SPBus, old x6x
FAMILY_6N = "6N"  # SPBus, new x6x (.1/.2/.3/.4)


@dataclass(frozen=True)
class ChannelDef:
    key: str
    description: str
    start: int
    count: int

    @property
    def numbered(self) -> bool:
        return not (self.start == 0 and self.count == 1)

    def instances(self) -> list[tuple[str, int]]:
        """[(instance_name, channel_number)]"""
        if not self.numbered:
            return [(self.key, self.start)]
        return [(f"{self.key}{n}", n) for n in range(self.start, self.start + self.count)]


@dataclass(frozen=True)
class TagDef:
    device: str
    channel: ChannelDef
    ordinal: int
    name: str  # may be synthetic for unnamed X6 params, e.g. "030н00"
    kind: int
    description: str
    data_type: str | None
    units: str | None
    std_var: str | None
    basic: bool
    raw: dict = field(compare=False, hash=False, repr=False)


@dataclass(frozen=True)
class Tag:
    """Concrete tag instance: definition + channel number."""

    tagdef: TagDef
    channel_no: int
    channel_name: str

    @property
    def key(self) -> str:
        return f"{self.channel_name}.{self.tagdef.name}"


@dataclass
class DeviceDef:
    key: str
    family: str
    caption: str
    description: str
    measure_kind: str | None
    channels: list[ChannelDef]
    tags: list[TagDef]
    raw: dict = field(repr=False)

    @property
    def ident_word(self) -> int | None:
        return self.raw.get("IdentWord")

    @property
    def ns_descriptions(self) -> list[str]:
        return self.raw.get("NS", [])

    @property
    def archives(self) -> list[dict]:
        return self.raw.get("Archives", [])

    @property
    def archive_fields(self) -> list[dict]:
        return self.raw.get("ArchiveFields", [])

    def channel(self, key: str) -> ChannelDef:
        for c in self.channels:
            if c.key == key:
                return c
        raise KeyError(key)

    def all_tags(self) -> list[Tag]:
        out = []
        for td in self.tags:
            for inst, no in td.channel.instances():
                out.append(Tag(td, no, inst))
        return out

    def tag(self, key: str) -> Tag:
        """Resolve "ОБЩ.t1" / "ТВ1.t1" / "т2.P" into a Tag."""
        for t in self._tag_index():
            if t.key == key:
                return t
        raise KeyError(key)

    def find(self, channel_key: str, name: str) -> TagDef | None:
        for td in self.tags:
            if td.channel.key == channel_key and td.name == name:
                return td
        return None

    @lru_cache(maxsize=1)  # noqa: B019 - DeviceDef instances are long-lived singletons
    def _tag_index(self) -> tuple[Tag, ...]:
        return tuple(self.all_tags())

    def __hash__(self) -> int:
        return hash(self.key)


def _x6_name(r: dict) -> str:
    if r.get("Name"):
        return r["Name"]
    idx = r.get("Index")
    return f"{r['Ordinal']:03d}" + (f"н{idx:02d}" if idx is not None else "")


@lru_cache(maxsize=1)
def _load() -> dict[str, DeviceDef]:
    path = os.path.join(os.path.dirname(__file__), "devices.json")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    out = {}
    for key, d in raw.items():
        chans = [ChannelDef(c["Key"], c.get("Description", ""), c["Start"], c["Count"]) for c in d.get("Channels", [])]
        cmap = {c.key: c for c in chans}
        tags = []
        seen: set[tuple[str, str]] = set()
        for r in d.get("Tags", []):
            ch = cmap[r["Channel"]]
            name = _x6_name(r) if d["family"] in (FAMILY_6, FAMILY_6N) else r["Name"]
            if (ch.key, name) in seen:  # X6 catalogue has a few duplicate names: add the address
                name = f"{name}({_x6_name({'Ordinal': r['Ordinal'], 'Index': r.get('Index')})})"
            seen.add((ch.key, name))
            tags.append(TagDef(
                device=key, channel=ch, ordinal=r["Ordinal"], name=name, kind=r.get("Kind", 0) or 0,
                description=r.get("Description", ""), data_type=r.get("DataType"), units=r.get("Units"),
                std_var=r.get("VarT"), basic=bool(r.get("Basic")), raw=r,
            ))
        out[key] = DeviceDef(key, d["family"], d.get("Caption", key), d.get("Description", ""),
                             d.get("MeasureKind"), chans, tags, d)
    return out


def all_devices() -> dict[str, DeviceDef]:
    return _load()


def get_device(key: str) -> DeviceDef:
    return _load()[key]


def identify_m4(id0: int, id1: int, ver: int) -> DeviceDef | None:
    """Match M4 handshake reply (ident word + version byte) against known 4M/4L devices."""
    word = (id0 << 8) | id1
    for d in _load().values():
        if d.family not in (FAMILY_4M, FAMILY_4L) or d.ident_word != word:
            continue
        lo, hi = d.raw.get("IdentVer", [0, 255])
        if lo <= ver <= hi:
            return d
    return None


def tag_kind_name(kind: int) -> str:
    return {KIND_PARAMETER: "parameter", KIND_REALTIME: "realtime", KIND_TOTAL: "total", KIND_INFO: "info"}.get(kind, "unknown")
