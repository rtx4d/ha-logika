"""Checksums used by Logika protocols."""
from __future__ import annotations



def checksum8(data: bytes | bytearray) -> int:
    """M4 legacy frame checksum: 0xFF minus all bytes (mod 256)."""
    s = 0xFF
    for b in data:
        s = (s - b) & 0xFF
    return s


def crc16(data: bytes | bytearray, crc: int = 0) -> int:
    """CRC-16/XMODEM (poly 0x1021, init 0, MSB first) - used by M4 extended frames and SPBus."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc
