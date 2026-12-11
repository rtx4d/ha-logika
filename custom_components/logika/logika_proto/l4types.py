"""Binary value formats of legacy memory-mapped M4 devices (family 4L: СПТ941, СПТ941.10/11,
СПТ942, СПТ943, СПГ741).

Values live in device RAM or FLASH and are decoded according to the tag's "InternalType".
The device float format ("MFloat") is IEEE-754 single precision with the sign bit moved:
byte 3 holds the whole exponent, bit 23 is the sign, bits 0..22 the mantissa.
"""
from __future__ import annotations

import struct
from datetime import datetime
from enum import IntEnum
from typing import Any, Callable


class BinaryType(IntEnum):
    undefined = 0
    r32 = 1
    r32x3 = 2
    time = 3
    date = 4
    MMDD = 5
    bitArray32 = 6
    bitArray24 = 7
    bitArray16 = 8
    bitArray8 = 9
    dbentry = 10
    dbentry_byte = 11
    u8 = 12
    i32r32 = 13
    MMHH = 14
    NSrecord = 15
    IZMrecord = 16
    archiveStruct = 17
    modelChar = 18
    u24 = 19
    svcRecordTimestamp = 20


_BY_LOWER_NAME = {bt.name.lower(): bt for bt in BinaryType}


def parse_binary_type(name: str) -> BinaryType:
    """Catalogue InternalType string -> BinaryType (case-insensitive)."""
    try:
        return _BY_LOWER_NAME[name.lower()]
    except KeyError:
        raise ValueError(f"unknown 4L binary type {name!r}") from None


_SIZES = {
    BinaryType.u8: 1,
    BinaryType.bitArray8: 1,
    BinaryType.modelChar: 1,
    BinaryType.bitArray16: 2,
    BinaryType.MMHH: 2,
    BinaryType.bitArray24: 3,
    BinaryType.bitArray32: 4,
    BinaryType.r32: 4,
    BinaryType.time: 4,
    BinaryType.date: 4,
    BinaryType.MMDD: 4,
    BinaryType.u24: 4,
    BinaryType.i32r32: 8,
    BinaryType.NSrecord: 8,
    BinaryType.r32x3: 12,
    BinaryType.dbentry: 16,
    BinaryType.dbentry_byte: 16,
    BinaryType.IZMrecord: 24,
}


def size_of(bt: BinaryType) -> int:
    """Number of bytes occupied by a value of type `bt`."""
    try:
        return _SIZES[bt]
    except KeyError:
        raise ValueError(f"size of 4L binary type {bt.name} is not defined") from None


# --- primitives -----------------------------------------------------------------------------

def get_mfloat(buf: bytes, off: int) -> float:
    """Decode a device float (MFloat) into a Python float (float32 precision)."""
    raw = struct.unpack_from("<I", buf, off)[0]
    sign = (raw >> 23) & 1
    exp = raw >> 24
    mant = raw & 0x7FFFFF
    ieee = (exp << 23) | (sign << 31) | mant
    if ieee & 0x7F800000 == 0x7F800000:  # never produce Inf/NaN: drop the lowest exponent bit
        ieee &= 0xFF7FFFFF
    return struct.unpack("<f", struct.pack("<I", ieee))[0]


def encode_mfloat(value: float) -> bytes:
    """Inverse of get_mfloat (useful for tests / writing images)."""
    ieee = struct.unpack("<I", struct.pack("<f", value))[0]
    sign = ieee >> 31
    exp = (ieee >> 23) & 0xFF
    mant = ieee & 0x7FFFFF
    return struct.pack("<I", (exp << 24) | (sign << 23) | mant)


def bit_numbers(val: int, nbits: int, noffset: int = 0) -> list[int]:
    """Numbers (plus `noffset`) of the bits set in the lowest `nbits` bits of `val`."""
    return [i + noffset for i in range(nbits) if val & (1 << i)]


# Character generator of the device LCD: codes 0xA0.. map to Cyrillic glyphs
_LCD_CHAR_MAP = (
    "БГёЖЗИЙЛПУФЧШЪЫЭЮЯбвгёжзийклмнптчшъыьэюя"
    + " " * 24
    + "ДЦЩдфцщ"
)


def lcd_chars_to_string(buf: bytes, off: int, length: int) -> str:
    out = []
    for b in buf[off:off + length]:
        if 0xA0 <= b <= 0xEF and b - 0xA0 < len(_LCD_CHAR_MAP):
            out.append(_LCD_CHAR_MAP[b - 0xA0])
        else:
            out.append(chr(b))
    return "".join(out)


# --- decoders: (buf, off) -> (value, oper_flag) ---------------------------------------------

def _r32(buf: bytes, off: int) -> tuple[Any, bool]:
    return get_mfloat(buf, off), False


def _r32x3(buf: bytes, off: int) -> tuple[Any, bool]:
    return get_mfloat(buf, off) + get_mfloat(buf, off + 4) + get_mfloat(buf, off + 8), False


def _i32r32(buf: bytes, off: int) -> tuple[Any, bool]:
    return float(struct.unpack_from("<i", buf, off)[0]) + get_mfloat(buf, off + 4), False


def _time(buf: bytes, off: int) -> tuple[Any, bool]:
    t = datetime(2000, 1, 1, buf[off], buf[off + 1], buf[off + 2])
    return t.strftime("%H:%M:%S"), False


def _date(buf: bytes, off: int) -> tuple[Any, bool]:
    # Same "dd-mm-yy" textual form as 4M devices produce (see m4.parse_tlv, tag 0x48)
    d = datetime(2000 + buf[off], buf[off + 1], buf[off + 2])
    return d.strftime("%d-%m-%y"), False


def _mmdd(buf: bytes, off: int) -> tuple[Any, bool]:
    d = datetime(2000, buf[off], buf[off + 1])
    return d.strftime("%d-%m"), False


def _mmhh(buf: bytes, off: int) -> tuple[Any, bool]:
    t = datetime(2000, 1, 1, buf[off + 1], buf[off])
    return t.strftime("%H:%M"), False


def _bits8(buf: bytes, off: int) -> tuple[Any, bool]:
    return bit_numbers(buf[off], 8, 0), False


def _bits16(buf: bytes, off: int) -> tuple[Any, bool]:
    # 16-bit NS words carry НС numbers 8..23 (bits 0..7 are in the common-channel byte)
    return bit_numbers(struct.unpack_from("<H", buf, off)[0], 16, 8), False


def _bits24(buf: bytes, off: int) -> tuple[Any, bool]:
    return bit_numbers(int.from_bytes(buf[off:off + 3], "little"), 24, 0), False


def _bits32(buf: bytes, off: int) -> tuple[Any, bool]:
    return bit_numbers(struct.unpack_from("<I", buf, off)[0], 32, 0), False


def _dbentry(buf: bytes, off: int) -> tuple[Any, bool]:
    """16-byte parameter DB record: flags(4) + text(8) + reserved(4). 0xFF text = empty."""
    if buf[off + 4] == 0xFF:
        return "", False
    oper = bool(buf[off] & 1)
    text = bytes(buf[off + 4:off + 12]).decode("latin-1").strip("\0 ")
    return text, oper


def _dbentry_byte(buf: bytes, off: int) -> tuple[Any, bool]:
    return buf[off + 12] & 3, bool(buf[off] & 1)


def _u8(buf: bytes, off: int) -> tuple[Any, bool]:
    return buf[off], False


def _u24(buf: bytes, off: int) -> tuple[Any, bool]:
    return struct.unpack_from("<I", buf, off)[0] & 0xFFFFFF, False


def _model_char(buf: bytes, off: int) -> tuple[Any, bool]:
    return chr(buf[off]), False


def _svc_timestamp(buf: bytes, off: int) -> tuple[Any, bool]:
    if buf[off] != 0x10:
        return None, False
    yy, mm, dd, hh, mi = buf[off + 1:off + 6]
    if yy == 0xFF or not 1 <= mm <= 12 or not 1 <= dd <= 31 or hh > 23 or mi > 59:
        return datetime.min, False
    try:
        return datetime(2000 + yy, mm, dd, hh, mi), False
    except ValueError:
        return datetime.min, False


def _ns_record(buf: bytes, off: int) -> tuple[Any, bool]:
    return f"НС{buf[off + 6]:02d}{'+' if buf[off + 7] & 1 else '-'}", False


def _izm_record(buf: bytes, off: int) -> tuple[Any, bool]:
    return lcd_chars_to_string(buf, off + 8, 16).strip(), False


DECODERS: dict[BinaryType, Callable[[bytes, int], tuple[Any, bool]]] = {
    BinaryType.r32: _r32,
    BinaryType.r32x3: _r32x3,
    BinaryType.i32r32: _i32r32,
    BinaryType.time: _time,
    BinaryType.date: _date,
    BinaryType.MMDD: _mmdd,
    BinaryType.MMHH: _mmhh,
    BinaryType.bitArray8: _bits8,
    BinaryType.bitArray16: _bits16,
    BinaryType.bitArray24: _bits24,
    BinaryType.bitArray32: _bits32,
    BinaryType.dbentry: _dbentry,
    BinaryType.dbentry_byte: _dbentry_byte,
    BinaryType.u8: _u8,
    BinaryType.u24: _u24,
    BinaryType.modelChar: _model_char,
    BinaryType.svcRecordTimestamp: _svc_timestamp,
    BinaryType.NSrecord: _ns_record,
    BinaryType.IZMrecord: _izm_record,
}


def get_value(bt: BinaryType, buf: bytes, off: int = 0) -> tuple[Any, bool]:
    """Decode a value of type `bt` at buf[off]. Returns (value, oper_flag).

    Raises ValueError for unsupported types or bytes that do not form a valid date/time.
    """
    dec = DECODERS.get(bt)
    if dec is None:
        raise ValueError(f"unsupported 4L binary type {bt.name}")
    return dec(buf, off)
