"""SPBus (СПСеть) protocol: СПТ961/962/963, СПГ761/762/763, СПЕ542/543 (vendor family "X6").

Frame layout (all control sequences start with DLE = 0x10):

    DLE SOH [DAD SAD] DLE US FNC <head> DLE STX <data> DLE ETX CRC_HI CRC_LO

 * DAD/SAD - destination / source network addresses; both present or both absent
   (absent = point-to-point / "addressless" mode). An address byte equal to DLE is doubled.
 * FNC     - function code (see Func).
 * head    - ASCII packet id; the device echoes it, so replies can be matched to requests.
 * data    - cp866 text: a list of records, every field prefixed by HT (0x09), every record
   terminated by FF (0x0C). Devices may terminate records with CR LF instead.
 * CRC     - CRC-16/XMODEM over everything after DLE SOH up to and including DLE ETX,
   transmitted MSB first (so the CRC over the whole tail including CRC bytes is 0).

Parameters are addressed by (channel number, ordinal) - "ReadParam" - or, for structure /
array elements, by (channel, ordinal, first index, count) - "ReadIdxParam". The device
answers with the request records echoed followed by (value, engineering units) records;
a value ending with '?' is an error text (e.g. "Параметр?").
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from enum import IntEnum

from .checksum import crc16
from .devices import FAMILY_6, FAMILY_6N, DeviceDef, get_device
from .errors import LogikaError, LogikaProtocolError, LogikaTimeout, LogikaUnsupportedDevice
from .transport import Transport

_LOGGER = logging.getLogger(__name__)

DLE = 0x10
SOH = 0x01
STX = 0x02
ETX = 0x03
US = 0x1F
HT = "\t"
FF = "\f"
ENCODING = "cp866"

# Max parameters per ReadParam request / elements per ReadIdxParam request. The vendor protocol
# class uses 24, the vendor OPC runtime groups at most 16 items - we stay on the safe side.
MAX_PARAMS_AT_ONCE = 16
MAX_FRAME = 8192
GATEWAY_ADDR_FLAG = 0x80


class Func(IntEnum):
    WRITE_PARAM = 0x03
    READ_IDX_PARAM = 0x0C
    READ_ARCHIVE = 0x0E
    WRITE_IDX_PARAM = 0x14
    ARCHIVE_DATA = 0x16
    READ_TABLE_ROW = 0x18
    READ_TABLE_DESCRIPTOR = 0x19
    READ_PARAM = 0x1D
    TABLE_ROW = 0x20
    TABLE_DESCRIPTOR = 0x21
    WRITE_RESULT = 0x7F
    HANGUP_MODEM = 0x82


# --- Packet ---------------------------------------------------------------------------------

def find_marker(buf: bytes | bytearray, start: int, b2: int) -> int:
    """Index of the first unescaped DLE <b2> at/after `start`, -1 if none."""
    for i in range(start, len(buf) - 1):
        if buf[i] == DLE and buf[i + 1] == b2 and (i <= start or buf[i - 1] != DLE):
            return i
    return -1


@dataclass
class SPBusPacket:
    func: int
    records: list[list[str]] = field(default_factory=list)
    head: str = ""
    dad: int | None = None  # destination address
    sad: int | None = None  # source address

    def encode(self) -> bytes:
        if (self.dad is None) != (self.sad is None):
            raise ValueError("both or none of source/destination addresses must be given")
        out = bytearray([DLE, SOH])
        if self.dad is not None:
            for a in (self.dad, self.sad):
                if not 0 <= a <= 255:
                    raise ValueError(f"bad bus address {a}")
                out += bytes([DLE, a]) if a == DLE else bytes([a])
        out += bytes([DLE, US, self.func]) + self.head.encode("ascii") + bytes([DLE, STX])
        data = "".join("".join(HT + f for f in rec) + FF for rec in self.records)
        out += data.encode(ENCODING, errors="replace")
        out += bytes([DLE, ETX])
        c = crc16(out[2:])
        return bytes(out + bytes([c >> 8, c & 0xFF]))

    @classmethod
    def decode(cls, frame: bytes | bytearray, check_crc: bool = True) -> SPBusPacket:
        """Parse a complete frame (DLE SOH ... DLE ETX CRC CRC)."""
        bad = LogikaProtocolError("некорректная структура пакета СПсети")
        i = find_marker(frame, 0, SOH)
        if i < 0:
            raise bad
        start = i
        i += 2
        try:
            dad = sad = None
            if not (frame[i] == DLE and frame[i + 1] == US):
                addrs = []
                for _ in range(2):
                    a = frame[i]
                    if a == DLE:
                        i += 1
                        if frame[i] != DLE:
                            raise bad
                    addrs.append(a)
                    i += 1
                dad, sad = addrs
                if not (frame[i] == DLE and frame[i + 1] == US):
                    raise bad
            i += 2
            func = frame[i]
            i += 1
            j = find_marker(frame, i, STX)
            if j < 0:
                raise bad
            head = bytes(frame[i:j]).decode("ascii", errors="replace")
            i = j + 2
            j = find_marker(frame, i, ETX)
            if j < 0 or len(frame) < j + 4:
                raise bad
        except IndexError as err:
            raise bad from err
        if check_crc and crc16(frame[start + 2:j + 4]) != 0:
            raise LogikaProtocolError("ошибка CRC пакета СПсети")
        text = bytes(frame[i:j]).decode(ENCODING, errors="replace").replace("\r\n", FF)
        if not text.endswith(FF):
            raise bad
        records = []
        for rec in text[:-1].split(FF):
            if rec.startswith(HT):
                rec = rec[1:]
            records.append(rec.split(HT))
        return cls(func, records, head, dad, sad)


def read_params_packet(items: list[tuple[int, int]], head: str = "", dad: int | None = None,
                       sad: int | None = None) -> SPBusPacket:
    if not items:
        raise ValueError("no parameters")
    if any(ch < 0 or o < 0 for ch, o in items):
        raise ValueError("bad channel/ordinal")
    return SPBusPacket(Func.READ_PARAM, [[str(ch), str(o)] for ch, o in items], head, dad, sad)


def read_index_packet(channel: int, ordinal: int, start: int, count: int, head: str = "",
                      dad: int | None = None, sad: int | None = None) -> SPBusPacket:
    return SPBusPacket(Func.READ_IDX_PARAM, [[str(channel), str(ordinal), str(start), str(count)]], head, dad, sad)


# --- Device identification ------------------------------------------------------------------

def _digits(s: str, *pos: int) -> bool:
    return all(len(s) > p and s[p].isdecimal() for p in pos)


def _old(type_: str):
    # pre-.1/.2 devices: "961.иис..." - two digits right after the separator
    return lambda t, s: (t == type_ and _digits(s, 1, 2), None)


def _mod(type_: str, *prefixes: str):
    return lambda t, s: (t == type_ and s.startswith(prefixes), s[1:2] or None)


def _any(type_: str):
    return lambda t, s: (t == type_, None)


# Order follows the vendor classes; matchers are mutually exclusive anyway.
_X6_IDENT = [
    ("SPE542", _any("542")),
    ("SPE543", _any("543")),
    ("SPG761", _old("761")),
    ("SPG761_1", _mod("761", ".1v", ".2v")),
    ("SPG761_3", _mod("761", ".3v", ".4v")),
    ("SPG762", _old("762")),
    ("SPG762_1", _mod("762", ".1v", ".2v")),
    ("SPG762_3", _mod("762", ".3v", ".4v")),
    ("SPG763", _old("763")),
    ("SPG763_1", _mod("763", ".1v", ".2v")),
    ("SPG763_3", _mod("763", ".3v", ".4v")),
    ("SPT961", _old("961")),
    ("SPT961M", lambda t, s: (t == "961" and s.startswith((".M", ".М")), None)),  # latin / cyrillic M
    ("SPT961_1", _mod("961", ".1v", ".2v")),
    ("SPT961_1M", _mod("961", ".1V", ".2V")),
    ("SPT962", _any("962")),
    ("SPT963", _any("963")),
]


def identify_x6(ident: str) -> tuple[str, str | None]:
    """Map parameter 099 (device type string) to (catalogue key, model or None)."""
    if ident.startswith("A79"):
        raise LogikaUnsupportedDevice("АПС79 is not a meter (SPBus adapter)")
    if len(ident) < 3:
        raise LogikaUnsupportedDevice(f"unsupported SPBus device type: {ident!r}")
    t, s = ident[:3], ident[3:]
    for key, match in _X6_IDENT:
        ok, model = match(t, s)
        if ok:
            return key, model
    raise LogikaUnsupportedDevice(f"unsupported SPBus device type: {ident!r}")


# --- Bus ------------------------------------------------------------------------------------

def is_error_value(v: str) -> bool:
    return v.endswith("?")


class SPBusBus:
    """One SPBus line (one transport) with one or several devices.

    `nt=None` means addressless (point-to-point) exchange. With an address, the source
    address is `src_addr` if given, otherwise derived (like the vendor software does) from
    the gateway device's own address read from parameter 003 in addressless mode.
    Callers serialize access with `self.lock`; the coroutines here do not take it.
    """

    def __init__(self, transport: Transport, src_addr: int | None = None) -> None:
        self.transport = transport
        self.lock = asyncio.Lock()
        self.src_addr = src_addr
        self._gw: tuple[int, int] | None = None  # (gateway own address, max address on line)
        self._seq = 0
        self._dirty = True  # purge input before next request

    async def _ensure_open(self) -> None:
        if not self.transport.is_open:
            await self.transport.open()
            self._gw = None
            self._dirty = True

    # ---------------- framing
    async def _read_frame(self) -> bytes:
        tr = self.transport
        loop = asyncio.get_running_loop()
        deadline = loop.time() + tr.timeout
        prev = -1
        while True:  # wait for unescaped DLE SOH
            left = deadline - loop.time()
            if left <= 0:
                raise LogikaTimeout("no SPBus frame start")
            b = (await tr.read_exact(1, left))[0]
            if prev == DLE and b == SOH:
                break
            prev = -1 if (prev == DLE and b == DLE) else b
        buf = bytearray([DLE, SOH])
        while True:
            b = (await tr.read_exact(1))[0]
            buf.append(b)
            if len(buf) > MAX_FRAME:
                raise LogikaProtocolError("SPBus frame too long")
            if b == ETX and buf[-2] == DLE and (len(buf) < 4 or buf[-3] != DLE):
                break
        buf += await tr.read_exact(2)
        return bytes(buf)

    async def request(self, nt: int | None, func: int, records: list[list[str]], head: str | None = None
                      ) -> SPBusPacket:
        await self._ensure_open()
        dad = sad = None
        if nt is not None:
            dad, sad = nt, await self._source_address(nt)
        if head is None:
            head = str(self._seq)
            self._seq = (self._seq + 1) % 100
        req = SPBusPacket(func, records, head, dad, sad)
        frame = req.encode()
        if self._dirty:
            await self.transport.purge_rx(0.01)
            self._dirty = False
        try:
            await self.transport.write(frame)
            while True:
                rsp = SPBusPacket.decode(await self._read_frame())
                if dad is not None and rsp.sad is not None and rsp.sad != dad:
                    _LOGGER.warning("SPBus reply from another device: expected %s, got %s", dad, rsp.sad)
                    continue
                if rsp.head != head:
                    _LOGGER.warning("SPBus exchange order violation: expected id %r, got %r", head, rsp.head)
                    continue
                return rsp
        except LogikaError:
            self._dirty = True
            raise

    async def _source_address(self, nt: int) -> int:
        if not 0 <= nt <= 255:
            raise ValueError(f"bad SPBus address {nt}")
        if self.src_addr is not None:
            src = self.src_addr
        else:
            gw, gw_max = await self._gateway_config()
            src = GATEWAY_ADDR_FLAG | gw
            if nt != gw:
                if gw > gw_max:
                    _LOGGER.warning("SPBus line config error: gateway address %d > max address %d", gw, gw_max)
                if nt > gw_max:
                    raise LogikaError(
                        f"device address {nt} is above the max address ({gw_max}) configured in the gateway device")
        if src == nt:
            raise LogikaError(f"device address {nt} equals own (source) address")
        return src

    async def _gateway_config(self) -> tuple[int, int]:
        if self._gw is not None:
            return self._gw
        for attempt in range(3):
            text = await self.read_param_direct(3)
            if text and not is_error_value(text) and len(text) == 10:
                try:
                    self._gw = (int(text[5:7]), int(text[7:9]))
                    return self._gw
                except ValueError:
                    pass
            if attempt < 2:
                await asyncio.sleep(0.5)
        raise LogikaProtocolError("ошибка чтения параметра 003 (адрес прибора-шлюза)")

    # ---------------- parameter reads
    async def read_param_direct(self, ordinal: int, channel: int = 0) -> str:
        """Addressless read of a single parameter (talks to whatever device is attached)."""
        rsp = await self.request(None, Func.READ_PARAM, [[str(channel), str(ordinal)]])
        if len(rsp.records) != 2:
            raise LogikaProtocolError("неверная структура пакета")
        return rsp.records[1][0]

    async def read_params(self, nt: int | None, items: list[tuple[int, int]]) -> list[tuple[str, str]]:
        """Read up to MAX_PARAMS_AT_ONCE (channel, ordinal) parameters -> [(value, eu)]."""
        if not items or len(items) > MAX_PARAMS_AT_ONCE:
            raise ValueError("bad parameter count")
        p = read_params_packet(items)
        rsp = await self.request(nt, Func.READ_PARAM, p.records)
        if len(rsp.records) < 2 * len(items):
            raise LogikaProtocolError(f"requested {len(items)} parameters, got {len(rsp.records)} records")
        return [_value_eu(rsp.records[1 + 2 * i]) for i in range(len(items))]

    async def read_index(self, nt: int | None, channel: int, ordinal: int, start: int, count: int
                         ) -> list[tuple[str, str]]:
        """Read `count` consecutive elements of an indexed parameter -> [(value, eu)]."""
        if count <= 0 or count > MAX_PARAMS_AT_ONCE:
            raise ValueError("bad element count")
        p = read_index_packet(channel, ordinal, start, count)
        rsp = await self.request(nt, Func.READ_IDX_PARAM, p.records)
        if len(rsp.records) < 1 + count:
            # a single error record (e.g. "Индекс?") applies to the whole request
            if len(rsp.records) == 2 and is_error_value(rsp.records[1][0]):
                return [_value_eu(rsp.records[1])] * count
            raise LogikaProtocolError(f"requested {count} elements, got {len(rsp.records) - 1}")
        return [_value_eu(rsp.records[1 + i]) for i in range(count)]

    # ---------------- device detection
    async def read_ident(self, nt: int | None) -> str:
        if nt is None:
            return await self.read_param_direct(99)
        return (await self.read_params(nt, [(0, 99)]))[0][0]

    async def identify(self, nt: int | None) -> DeviceDef:
        ident = await self.read_ident(nt)
        key, _model = identify_x6(ident)
        dev = get_device(key)
        if dev.family not in (FAMILY_6, FAMILY_6N):  # pragma: no cover - catalogue consistency
            raise LogikaUnsupportedDevice(f"{key} is not an SPBus device")
        return dev

    def reset(self) -> None:
        self._gw = None
        self._dirty = True

    async def close(self) -> None:
        self._gw = None
        await self.transport.close()


def _value_eu(rec: list[str]) -> tuple[str, str]:
    v = rec[0] if rec else ""
    eu = rec[1] if len(rec) > 1 else ""
    return v, eu
