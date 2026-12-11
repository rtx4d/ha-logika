"""M4 / RSbus protocol (СПТ94x, СПГ74x, ЛГК410).

Two frame formats share the bus:
 * legacy:   10 NT FN <4 bytes data> CS 16          (CS = checksum8 over NT..data)
 * extended: 10 NT 90 ID ATTR LEN_LO LEN_HI FN <data> CRC_HI CRC_LO   (CRC16 over NT..data,
             LEN = 1 + len(data))
A session to a device is opened by sending 0xFF wake-up bytes followed by a legacy
Handshake (0x3F); the reply carries the device ident word and version.
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any

from .checksum import checksum8, crc16
from .errors import LogikaDeviceError, LogikaError, LogikaProtocolError, LogikaTimeout
from .transport import Transport

_LOGGER = logging.getLogger(__name__)

FRAME_START = 0x10
FRAME_END = 0x16
EXT_PROTO = 0x90
BROADCAST = 0xFF
MAX_TAGS_AT_ONCE = 24
MAX_RAM_REQUEST = 64
FLASH_PAGE = 64
MAX_PAGE_BLOCK = 8
PARTITION_CURRENT = 0xFFFF
CHANNEL_NBASE = 100000
WAKEUP = b"\xff" * 16

SERIAL_SPEEDS = [2400, 4800, 9600, 19200, 38400, 57600, 115200]


class Opcode(IntEnum):
    ERROR = 0x21
    HANDSHAKE = 0x3F
    SET_SPEED = 0x42
    DELETE_PRINT_REPORT = 0x43
    WRITE_PARAM = 0x44
    READ_FLASH = 0x45
    CALC_CONTROL = 0x4F
    GET_PRINT_REPORT = 0x50
    READ_RAM = 0x52
    GET_PRINT_REPORT_INDEX = 0x53
    READ_ARCHIVE = 0x61
    SESSION_CLOSE = 0x71
    READ_TAGS = 0x72
    WRITE_TAGS = 0x77
    DEVICE_DISCOVERY = 0xF0
    SET_TECHNOLOGICAL_NT = 0xF1


ERROR_TEXT = {0: "нарушение структуры запроса", 1: "защита от записи", 2: "недопустимое значение"}

LEGACY_REPLY_LEN = {Opcode.HANDSHAKE: 3, Opcode.ERROR: 1, Opcode.READ_FLASH: 64,
                    Opcode.WRITE_PARAM: 0, Opcode.SET_SPEED: 0, Opcode.SESSION_CLOSE: 0}


class ArchiveId(IntEnum):
    HOUR = 0
    DAY = 1
    DECADE = 2
    MONTH = 3
    PARAMS_LOG = 4
    ERRORS_LOG = 5
    CONTROL = 6
    MINUTE = 7
    HALF_HOUR = 8


@dataclass
class M4Packet:
    nt: int
    opcode: int
    data: bytes
    extended: bool = False
    pkt_id: int = 0
    attributes: int = 0


@dataclass
class HandshakeInfo:
    id0: int
    id1: int
    ver: int

    @property
    def ident_word(self) -> int:
        return (self.id0 << 8) | self.id1


# --- TLV tags used in extended packets ------------------------------------------------------

class OperFlag:
    """Marker produced by TLV tag 0x45 (operative-parameter flag that follows a value)."""

    def __init__(self, value: bool) -> None:
        self.value = value


def tlv_length(buf: bytes, idx: int) -> tuple[int, int]:
    """Return (size_of_length_field, length) for a BER-like length at buf[idx]."""
    n = buf[idx]
    if n & 0x80:
        n &= 0x7F
        if n == 1:
            return 2, buf[idx + 1]
        if n == 2:
            return 3, (buf[idx + 1] << 8) | buf[idx + 2]
        raise LogikaProtocolError("length field >2 bytes")
    return 1, n


def parse_tlv(buf: bytes, idx: int) -> tuple[int, Any]:
    """Parse one tag at buf[idx]; return (total_size, value)."""
    t = buf[idx]
    lsz, length = tlv_length(buf, idx + 1)
    p = idx + 1 + lsz
    v: Any
    if t == 0x05:
        v = None
    elif t == 0x43:
        v = struct.unpack_from("<f", buf, p)[0]
    elif t == 0x41:
        if length not in (1, 2, 4):
            raise LogikaProtocolError(f"unsupported uint length {length}")
        v = int.from_bytes(buf[p:p + length], "little")
    elif t in (0x04, 0x30):
        v = bytes(buf[p:p + length])
    elif t == 0x16:
        v = bytes(buf[p:p + length]).decode("cp1251", errors="replace")
    elif t == 0x44:
        v = struct.unpack_from("<i", buf, p)[0] + struct.unpack_from("<f", buf, p + 4)[0]
    elif t == 0x45:
        v = OperFlag(length > 0 and buf[p] > 0)
    elif t == 0x46:
        v = buf[p] if length == 1 else None  # ERR tag: error code for this parameter
    elif t == 0x47:
        v = f"{buf[p + 3]:02d}:{buf[p + 2]:02d}:{buf[p + 1]:02d}"
    elif t == 0x48:
        v = f"{buf[p]:02d}-{buf[p + 1]:02d}-{buf[p + 2]:02d}"
    elif t == 0x49:
        a = [0, 1, 1, 0, 0, 0, 0, 0]
        if length > 0:
            for i in range(min(length, 8)):
                a[i] = buf[p + i]
            ms = (a[7] << 8) | a[6]
            if ms > 999:
                raise LogikaProtocolError(f"bad milliseconds in timestamp: {ms}")
            v = datetime(2000 + a[0], a[1], a[2], a[3], a[4], a[5], ms * 1000)
        else:
            v = datetime.min
    elif t == 0x4A:
        v = (buf[p], struct.unpack_from("<H", buf, p + 1)[0])
    elif t == 0x4B:
        if length > 16:
            raise LogikaProtocolError("FLAGS tag too long")
        v = [i for i in range(length * 8) if buf[p + i // 8] & (1 << (i % 8))]
    elif t == 0x55:
        v = buf[p]
    else:
        raise LogikaProtocolError(f"unknown tag type 0x{t:02X}")
    return 1 + lsz + length, v


def pnum(channel: int, ordinal: int) -> bytes:
    return bytes([0x4A, 3, channel]) + struct.pack("<H", ordinal)


def date_tag(dt: datetime, year_month_only: bool = False) -> bytes:
    if year_month_only:
        return bytes([0x49, 2, dt.year - 2000, dt.month])
    ms = dt.microsecond // 1000
    return bytes([0x49, 8, dt.year - 2000, dt.month, dt.day, dt.hour, dt.minute, dt.second, ms & 0xFF, ms >> 8])


# --- Archive records ------------------------------------------------------------------------

@dataclass
class M4ArchiveRecord:
    interval_mark: datetime
    dt: datetime
    values: list = field(default_factory=list)


def parse_archive_packet(data: bytes, decompress=None) -> tuple[list[M4ArchiveRecord], datetime | None]:
    """Parse ReadArchive reply. Returns (records, next_record_time_or_None)."""
    size, v = parse_tlv(data, 0)
    if isinstance(v, bytes):  # FLZ-compressed block
        if decompress is None:
            raise LogikaProtocolError("compressed archive block, FLZ not supported")
        buf = decompress(v) + data[size:]
    else:
        buf = data
    out: list[M4ArchiveRecord] = []
    nxt = None
    i = 0
    while i < len(buf):
        n, mark = parse_tlv(buf, i)
        i += n
        lsz, length = tlv_length(buf, i + 1)
        if length == 0:
            nxt = mark
            break
        if buf[i] == 0x30:  # SEQUENCE of values
            i += 1 + lsz
            start = i
            vals = []
            while i - start < length:
                n, val = parse_tlv(buf, i)
                i += n
                vals.append(val)
            rec_dt = datetime.min
            if (len(vals) >= 2 and isinstance(vals[0], str) and isinstance(vals[1], str)
                    and len(vals[0]) == 8 and len(vals[1]) == 8):
                hh = int(vals[0].replace("-", ":").split(":")[0])
                dd, mm, yy = (int(x) for x in vals[1].split("-"))
                rec_dt = datetime(2000 + yy, mm, dd, hh)
                vals = vals[2:]
            out.append(M4ArchiveRecord(mark, rec_dt, vals))
        else:
            n, val = parse_tlv(buf, i)
            i += n
            out.append(M4ArchiveRecord(mark, mark, [val]))
    if nxt is not None and out and nxt <= out[-1].dt:
        raise LogikaProtocolError("archive record timestamps loop")
    return out, nxt


# --- Bus ------------------------------------------------------------------------------------

@dataclass
class _ActiveDev:
    nt: int
    channel: int
    ident: HandshakeInfo
    session_timeout: float
    last_io: float = field(default_factory=time.monotonic)
    io_error: bool = False


class M4Bus:
    """One M4 bus (one transport); may host several devices with different NT addresses.

    All public coroutines are serialized with an internal lock, so the bus may be shared.
    """

    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self.lock = asyncio.Lock()
        self._active: _ActiveDev | None = None
        self._pkt_id = 0

    # ---------------- framing
    async def _send_legacy(self, nt: int | None, opcode: int, data: bytes) -> None:
        frame = bytes([FRAME_START, BROADCAST if nt is None else nt, opcode]) + data
        await self.transport.write(frame + bytes([checksum8(frame[1:]), FRAME_END]))

    async def _send_extended(self, nt: int | None, pkt_id: int, opcode: int, data: bytes) -> None:
        body = bytes([FRAME_START, BROADCAST if nt is None else nt, EXT_PROTO, pkt_id, 0]) \
            + struct.pack("<H", 1 + len(data)) + bytes([opcode]) + data
        c = crc16(body[1:])
        await self.transport.write(body + bytes([c >> 8, c & 0xFF]))

    async def _recv(self, nt: int | None, opcode: int | None, pkt_id: int | None,
                    legacy_len: int = 0, raise_on_error: bool = True) -> M4Packet:
        tr = self.transport
        try:
            while True:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + tr.timeout
                while (await tr.read_exact(1, max(0.01, deadline - loop.time())))[0] != FRAME_START:
                    if loop.time() > deadline:
                        raise LogikaTimeout("no frame start")
                hdr = await tr.read_exact(2)
                r_nt, fn = hdr[0], hdr[1]
                if nt is not None and r_nt != nt:
                    continue
                if opcode is not None and fn not in (opcode, Opcode.ERROR, EXT_PROTO):
                    if opcode == Opcode.READ_FLASH:
                        raise LogikaProtocolError("exchange sequence violation")
                    continue
                if fn == EXT_PROTO:
                    ext = await tr.read_exact(5)
                    p_id, attrs = ext[0], ext[1]
                    ln = ext[2] | (ext[3] << 8)
                    fn = ext[4]
                    if opcode is not None and fn not in (opcode, Opcode.ERROR):
                        continue
                    if pkt_id is not None and p_id != pkt_id:
                        _LOGGER.warning("unexpected packet id 0x%02X (expected 0x%02X)", p_id, pkt_id)
                        continue
                    data = await tr.read_exact(ln - 1)
                    ck = await tr.read_exact(2)
                    if crc16(bytes([r_nt, EXT_PROTO]) + ext + data) != ((ck[0] << 8) | ck[1]):
                        raise LogikaProtocolError("CRC error")
                    pkt = M4Packet(r_nt, fn, data, True, p_id, attrs)
                    break
                n = 1 if fn == Opcode.ERROR else legacy_len
                data = await tr.read_exact(n)
                ck = await tr.read_exact(2)
                if ck[0] != checksum8(bytes([r_nt, fn]) + data) or ck[1] != FRAME_END:
                    raise LogikaProtocolError("checksum error")
                pkt = M4Packet(r_nt, fn, data)
                break
        except LogikaError:
            if self._active:
                self._active.io_error = True
            raise
        if self._active:
            self._active.last_io = time.monotonic()
        if pkt.opcode == Opcode.ERROR and raise_on_error:
            code = pkt.data[0] if pkt.data else -1
            raise LogikaDeviceError(code, f"прибор вернул код ошибки {code}: {ERROR_TEXT.get(code, '')}")
        return pkt

    async def legacy_request(self, nt: int | None, opcode: int, data: bytes, reply_len: int,
                             raise_on_error: bool = True) -> M4Packet:
        await self._send_legacy(nt, opcode, data)
        return await self._recv(nt, opcode, None, reply_len, raise_on_error)

    async def m4_request(self, nt: int | None, opcode: int, data: bytes, raise_on_error: bool = True) -> M4Packet:
        pid = self._pkt_id
        self._pkt_id = (self._pkt_id + 1) & 0xFF
        await self._send_extended(nt, pid, opcode, data)
        return await self._recv(nt, opcode, pid, 0, raise_on_error)

    # ---------------- session
    async def _attention(self, slow: bool) -> None:
        if slow:
            for _ in range(len(WAKEUP)):
                await self.transport.write(b"\xff")
                await asyncio.sleep(0.02)
        else:
            await self.transport.write(WAKEUP)

    async def handshake(self, nt: int | None, channel: int = 0, slow: bool = False) -> HandshakeInfo:
        """Wake the bus and identify the device at `nt` (None = broadcast, single device only)."""
        if not self.transport.is_open:
            await self.transport.open()
        if self._active and self._active.nt != nt:
            self._active = None
        await self._attention(slow)
        await asyncio.sleep(0.1)
        await self.transport.purge_rx(0.01)
        p = await self.legacy_request(nt, Opcode.HANDSHAKE, bytes([channel, 0, 0, 0]), 3)
        return HandshakeInfo(p.data[0], p.data[1], p.data[2])

    def reset(self) -> None:
        self._active = None

    async def select(self, nt: int | None, *, expected_ident: int | None = None, channel: int = 0,
                     fast_init: bool = True, session_timeout: float = 60.0) -> HandshakeInfo:
        """Ensure a session is open to (nt, channel); handshake only when needed."""
        if not self.transport.is_open:
            await self.transport.open()
            self._active = None
        a = self._active
        if a and time.monotonic() - a.last_io > a.session_timeout:
            a = self._active = None
        if a and a.nt == nt and a.channel == channel and not a.io_error:
            return a.ident
        same_nt = a is not None and a.nt == nt
        info = await self.handshake(nt, channel, slow=not fast_init and not same_nt)
        if expected_ident is not None and info.ident_word != expected_ident:
            self._active = None
            raise LogikaProtocolError(
                f"device type mismatch at NT={nt}: expected ident 0x{expected_ident:04X}, got 0x{info.ident_word:04X}")
        self._active = _ActiveDev(nt, channel, info, session_timeout)
        return info

    async def close_session(self, nt: int | None) -> None:
        try:
            await self.legacy_request(nt, Opcode.SESSION_CLOSE, bytes(4), 0, raise_on_error=False)
        except LogikaError:
            pass
        self._active = None

    async def close(self) -> None:
        self._active = None
        await self.transport.close()

    # ---------------- 4M operations (caller must have called select())
    async def read_tags(self, nt: int | None, items: list[tuple[int, int]]) -> list[tuple[Any, bool]]:
        """Read up to MAX_TAGS_AT_ONCE (channel, ordinal) pairs. Returns [(value, oper_flag)].

        A value of None means 'no data' (#н/д); an int from the ERR tag is returned as
        LogikaDeviceError instance.
        """
        if not items or len(items) > MAX_TAGS_AT_ONCE:
            raise ValueError("bad tag count")
        req = b"".join(pnum(ordinal // CHANNEL_NBASE if ordinal >= CHANNEL_NBASE else ch, ordinal % CHANNEL_NBASE)
                       for ch, ordinal in items)
        p = await self.m4_request(nt, Opcode.READ_TAGS, req)
        out: list[list] = []
        i = 0
        while i < len(p.data):
            is_err = p.data[i] == 0x46
            n, v = parse_tlv(p.data, i)
            i += n
            if isinstance(v, OperFlag):
                if out:
                    out[-1][1] = v.value
                continue
            if is_err:
                v = LogikaDeviceError(v if v is not None else -1, "parameter read error")
            out.append([v, False])
        if len(out) != len(items):
            raise LogikaProtocolError(f"requested {len(items)} tags, got {len(out)}")
        return [tuple(x) for x in out]

    async def read_archive(self, nt: int | None, partition: int, channel: int, archive: int,
                           start: datetime, end: datetime | None, max_records: int,
                           flz: bool = False, year_month_only: bool = False, decompress=None
                           ) -> tuple[list[M4ArchiveRecord], datetime | None]:
        if end is not None and start > end:
            return [], None
        req = bytes([0x04, 0x05]) + struct.pack("<H", partition) + bytes(
            [channel, archive | (0x10 if flz else 0), min(max_records, 255)])
        req += date_tag(start, year_month_only)
        if end is not None:
            req += date_tag(end, year_month_only)
        p = await self.m4_request(nt, Opcode.READ_ARCHIVE, req)
        return parse_archive_packet(p.data, decompress)

    # ---------------- 4L operations (caller must have called select())
    async def read_ram(self, nt: int | None, addr: int, n: int) -> bytes:
        if n > MAX_RAM_REQUEST:
            raise ValueError("too much data requested from RAM")
        p = await self.legacy_request(nt, Opcode.READ_RAM, bytes([addr & 0xFF, (addr >> 8) & 0xFF, n, 0]), n)
        return p.data

    async def read_flash_pages(self, nt: int | None, start_page: int, count: int) -> bytes:
        if count <= 0:
            raise ValueError("zero page count")
        out = bytearray()
        for blk in range(0, count, MAX_PAGE_BLOCK):
            n = min(MAX_PAGE_BLOCK, count - blk)
            page = start_page + blk
            await self._send_legacy(nt, Opcode.READ_FLASH, bytes([page & 0xFF, (page >> 8) & 0xFF, n, 0]))
            for _ in range(n):
                p = await self._recv(nt, Opcode.READ_FLASH, None, FLASH_PAGE)
                if p.opcode != Opcode.READ_FLASH or len(p.data) != FLASH_PAGE:
                    raise LogikaProtocolError(f"bad flash page reply, opcode 0x{p.opcode:02X}")
                out += p.data
        return bytes(out)

    async def read_flash_bytes(self, nt: int | None, addr: int, length: int) -> bytes:
        first = addr // FLASH_PAGE
        count = (addr + length - 1) // FLASH_PAGE - first + 1
        data = await self.read_flash_pages(nt, first, count)
        off = addr % FLASH_PAGE
        return data[off:off + length]
