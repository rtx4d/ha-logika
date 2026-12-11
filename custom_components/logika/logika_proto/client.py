"""High-level entry point: a link (transport + bus protocol) and device discovery on it."""
from __future__ import annotations

import logging

from .base import MeterDriver
from .devices import FAMILY_4L, FAMILY_4M, DeviceDef, identify_m4
from .errors import LogikaUnsupportedDevice
from .m4 import M4Bus
from .transport import Transport

_LOGGER = logging.getLogger(__name__)

PROTOCOL_M4 = "m4"  # RSbus / M4: СПТ94x, СПГ74x, ЛГК410
PROTOCOL_SPBUS = "spbus"  # СПСеть: СПТ96x, СПГ76x, СПЕ54x
PROTOCOLS = (PROTOCOL_M4, PROTOCOL_SPBUS)


class LogikaLink:
    """A transport plus the bus protocol running on it. Several devices (NT addresses) may share it."""

    def __init__(self, transport: Transport, protocol: str) -> None:
        if protocol not in PROTOCOLS:
            raise ValueError(protocol)
        self.transport = transport
        self.protocol = protocol
        if protocol == PROTOCOL_M4:
            self.bus = M4Bus(transport)
        else:
            from .spbus import SPBusBus
            self.bus = SPBusBus(transport)

    async def identify(self, nt: int | None) -> DeviceDef:
        """Detect device type at network address `nt` (None = broadcast / point-to-point)."""
        async with self.bus.lock:
            if self.protocol == PROTOCOL_M4:
                hs = await self.bus.handshake(nt)
                dev = identify_m4(hs.id0, hs.id1, hs.ver)
                if dev is None:
                    raise LogikaUnsupportedDevice(
                        f"unknown M4 device ident {hs.id0:02X} {hs.id1:02X} ver {hs.ver}")
                return dev
            return await self.bus.identify(nt)

    async def open_device(self, nt: int | None, device: DeviceDef | None = None) -> MeterDriver:
        if device is None:
            device = await self.identify(nt)
        if device.family == FAMILY_4M:
            from .meter4m import Meter4M
            return Meter4M(self.bus, device, nt)
        if device.family == FAMILY_4L:
            from .meter4l import Meter4L
            return Meter4L(self.bus, device, nt)
        from .meter6 import Meter6
        return Meter6(self.bus, device, nt)

    async def close(self) -> None:
        await self.bus.close()
