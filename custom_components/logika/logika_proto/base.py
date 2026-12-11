"""Common driver interface for all meter families."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .devices import DeviceDef, Tag


@dataclass
class TagValue:
    key: str
    value: Any  # float | int | str | list[int] (NS bits) | bytes | None
    units: str | None = None
    oper: bool = False  # "оперативный" parameter flag (4M)
    error: str | None = None
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class DeviceInfo:
    device_key: str  # catalogue key, e.g. "SPT941_20"
    caption: str  # e.g. "СПТ941.20"
    serial: str | None = None
    version: str | None = None
    model: str | None = None
    extra: dict = field(default_factory=dict)


class MeterDriver(ABC):
    """Reads one physical device (one network address) of a given family."""

    def __init__(self, device: DeviceDef, nt: int | None) -> None:
        self.device = device
        self.nt = nt

    @abstractmethod
    async def read_tags(self, tags: list[Tag]) -> dict[str, TagValue]:
        """Read current values of the given tags. Never raises for a single bad tag:
        such tags come back with value=None and error set. Raises LogikaError on link failure."""

    @abstractmethod
    async def read_info(self) -> DeviceInfo:
        """Serial number / firmware version etc."""

    @abstractmethod
    async def close(self) -> None:
        """Close session (not the transport if it is shared)."""

    def ns_description(self, bit: int) -> str:
        """Text for НС (нештатная ситуация) number `bit`, '' if unknown."""
        ns = self.device.ns_descriptions
        return ns[bit] if 0 <= bit < len(ns) else ""

    def default_tags(self) -> list[Tag]:
        """Tags worth exposing by default: realtime + totals + info (not settings)."""
        from .devices import KIND_INFO, KIND_REALTIME, KIND_TOTAL
        return [t for t in self.device.all_tags() if t.tagdef.kind in (KIND_REALTIME, KIND_TOTAL, KIND_INFO)]
