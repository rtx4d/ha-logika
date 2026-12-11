"""Offline tests for the 4L (legacy memory-mapped M4) driver.

Runs with pytest or directly: `python tests/test_meter4l.py`.
"""
from __future__ import annotations

import asyncio
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "logika"))

from logika_proto.checksum import checksum8  # noqa: E402
from logika_proto.devices import FAMILY_4L, all_devices, get_device  # noqa: E402
from logika_proto.errors import LogikaTimeout  # noqa: E402
from logika_proto.l4types import (DECODERS, BinaryType, encode_mfloat, get_mfloat, get_value,  # noqa: E402
                                  lcd_chars_to_string, parse_binary_type, size_of)
from logika_proto.m4 import M4Bus  # noqa: E402
from logika_proto.meter4l import (Meter4L, plan_flash_reads, plan_ram_reads, spg741_mapped_address,  # noqa: E402
                                  spg741_mapped_ordinal, tag_layout)
from logika_proto.transport import Transport  # noqa: E402

DEVICES_4L = sorted(k for k, d in all_devices().items() if d.family == FAMILY_4L)


# --- fake device ----------------------------------------------------------------------------

class Fake4LTransport(Transport):
    """Emulates one 4L device: handshake, ReadRAM, ReadFlash, SessionClose (legacy frames)."""

    def __init__(self, ident: int, ver: int = 1, nt: int = 1, flash_size: int = 256 * 1024) -> None:
        super().__init__(timeout=1.0)
        self.ident, self.ver, self.nt = ident, ver, nt
        self.ram = bytearray(65536)
        self.flash = bytearray(b"\xff" * flash_size)
        self.forbidden_ram: list[tuple[int, int]] = []  # [start, end) ranges answering with error
        self.log: list[tuple] = []
        self._open = False
        self._rx = bytearray()  # bytes sent by the driver, not yet parsed
        self._tx = bytearray()  # bytes to be delivered to the driver

    @property
    def is_open(self) -> bool:
        return self._open

    async def open(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def write(self, data: bytes) -> None:
        self._rx += data
        while self._rx:
            if self._rx[0] == 0xFF:  # wake-up bytes
                del self._rx[0]
                continue
            if len(self._rx) < 9:
                return
            frame = bytes(self._rx[:9])
            del self._rx[:9]
            assert frame[0] == 0x10 and frame[8] == 0x16, frame.hex()
            assert frame[7] == checksum8(frame[1:7]), "bad request checksum"
            self._handle(frame[1], frame[2], frame[3:7])

    def _reply(self, fn: int, data: bytes) -> None:
        body = bytes([self.nt, fn]) + data
        self._tx += bytes([0x10]) + body + bytes([checksum8(body), 0x16])

    def _handle(self, nt: int, fn: int, d: bytes) -> None:
        if nt not in (self.nt, 0xFF):
            return
        if fn == 0x3F:
            self.log.append(("hs", d[0]))
            self._reply(0x3F, bytes([self.ident >> 8, self.ident & 0xFF, self.ver]))
        elif fn == 0x52:
            addr, n = d[0] | (d[1] << 8), d[2]
            self.log.append(("ram", addr, n))
            if any(addr < e and s < addr + n for s, e in self.forbidden_ram):
                self._reply(0x21, b"\x00")
            else:
                self._reply(0x52, bytes(self.ram[addr:addr + n]))
        elif fn == 0x45:
            page, n = d[0] | (d[1] << 8), d[2]
            self.log.append(("flash", page, n))
            for p in range(page, page + n):
                self._reply(0x45, bytes(self.flash[p * 64:(p + 1) * 64]))
        elif fn == 0x71:
            self.log.append(("close",))
            self._reply(0x71, b"")

    async def _recv(self, timeout: float) -> bytes:
        if not self._tx:
            await asyncio.sleep(0)
            raise LogikaTimeout("no data")
        out = bytes(self._tx)
        self._tx.clear()
        return out


# --- test encoders --------------------------------------------------------------------------

def enc_dbentry(text: str, oper: bool = False) -> bytes:
    return bytes([1 if oper else 0, 0, 0, 0]) + text.encode("latin-1").ljust(8, b" ") + bytes(4)


def enc_dbentry_byte(v: int, oper: bool = False) -> bytes:
    return bytes([1 if oper else 0, 0, 0, 0]) + b"        " + bytes([v, 0, 0, 0])


def enc_i32r32(i: int, f: float) -> bytes:
    return struct.pack("<i", i) + encode_mfloat(f)


def enc_bits(bits: list[int], nbytes: int, offset: int = 0) -> bytes:
    v = 0
    for b in bits:
        v |= 1 << (b - offset)
    return v.to_bytes(nbytes, "little")


def make_value(bt: BinaryType, seed: int) -> tuple[bytes, object]:
    """Return (encoded bytes, expected decoded value) for a test value derived from `seed`."""
    if bt == BinaryType.r32:
        v = seed + 0.5
        return encode_mfloat(v), v
    if bt == BinaryType.r32x3:
        return encode_mfloat(seed) + encode_mfloat(0.5) + encode_mfloat(0.25), seed + 0.75
    if bt == BinaryType.i32r32:
        return enc_i32r32(seed * 1000, 0.5), seed * 1000 + 0.5
    if bt == BinaryType.dbentry:
        return enc_dbentry(str(seed), seed % 2 == 1), str(seed)
    if bt == BinaryType.dbentry_byte:
        return enc_dbentry_byte(seed & 3), seed & 3
    if bt == BinaryType.time:
        return bytes([13, 45, 7, 0]), "13:45:07"
    if bt == BinaryType.date:
        return bytes([24, 12, 31, 0]), "31-12-24"
    if bt == BinaryType.MMDD:
        return bytes([2, 29, 0, 0]), "29-02"
    if bt == BinaryType.MMHH:
        return bytes([30, 9]), "09:30"
    if bt == BinaryType.bitArray8:
        return enc_bits([0, 5], 1), [0, 5]
    if bt == BinaryType.bitArray16:
        return enc_bits([8, 19, 23], 2, 8), [8, 19, 23]
    if bt == BinaryType.bitArray24:
        return enc_bits([1, 16, 23], 3), [1, 16, 23]
    if bt == BinaryType.bitArray32:
        return enc_bits([0, 27, 31], 4), [0, 27, 31]
    if bt == BinaryType.u8:
        return bytes([seed & 0xFF]), seed & 0xFF
    if bt == BinaryType.u24:
        return struct.pack("<I", 0xAB123456), 0x123456
    if bt == BinaryType.modelChar:
        return b"2", "2"
    raise AssertionError(f"no test encoder for {bt.name}")


def run(coro):
    return asyncio.run(coro)


# --- unit tests: decoders -------------------------------------------------------------------

def test_mfloat_known_vectors():
    assert get_mfloat(bytes([0, 0, 0, 0x7F]), 0) == 1.0
    assert get_mfloat(bytes([0, 0, 0xA0, 0x80]), 0) == -2.5
    assert get_mfloat(bytes(4), 0) == 0.0
    # exponent 0xFF must not decode to Inf/NaN
    v = get_mfloat(bytes([0, 0, 0, 0xFF]), 0)
    assert v == v and abs(v) != float("inf")
    for x in (0.0, 1.5, -123.25, 3.0e10, 1e-20):
        assert get_mfloat(encode_mfloat(x), 0) == struct.unpack("<f", struct.pack("<f", x))[0]


def test_decoders_basic():
    assert get_value(BinaryType.r32x3, encode_mfloat(1) + encode_mfloat(2) + encode_mfloat(4)) == (7.0, False)
    assert get_value(BinaryType.i32r32, enc_i32r32(-5, 0.25)) == (-4.75, False)
    assert get_value(BinaryType.dbentry, enc_dbentry("12.5", True)) == ("12.5", True)
    assert get_value(BinaryType.dbentry, b"\x01\0\0\0" + b"\xff" * 12) == ("", False)
    assert get_value(BinaryType.dbentry, b"\0\0\0\0" + b"7\0\0\0\0\0\0\0" + bytes(4)) == ("7", False)
    assert get_value(BinaryType.dbentry_byte, enc_dbentry_byte(7, True)) == (3, True)
    assert get_value(BinaryType.time, bytes([1, 2, 3, 0])) == ("01:02:03", False)
    assert get_value(BinaryType.date, bytes([5, 1, 9, 0])) == ("09-01-05", False)
    assert get_value(BinaryType.MMDD, bytes([12, 1])) == ("01-12", False)
    assert get_value(BinaryType.MMHH, bytes([5, 23])) == ("23:05", False)
    assert get_value(BinaryType.bitArray8, b"\x81") == ([0, 7], False)
    assert get_value(BinaryType.bitArray16, b"\x01\x80") == ([8, 23], False)
    assert get_value(BinaryType.bitArray24, b"\x00\x00\x80\xff") == ([23], False)
    assert get_value(BinaryType.bitArray32, b"\x00\x00\x00\x80") == ([31], False)
    assert get_value(BinaryType.u8, b"\xfe") == (254, False)
    assert get_value(BinaryType.u24, b"\x01\x02\x03\x04") == (0x030201, False)
    assert get_value(BinaryType.modelChar, b"4") == ("4", False)
    assert get_value(BinaryType.NSrecord, bytes(6) + bytes([7, 1])) == ("НС07+", False)
    assert get_value(BinaryType.NSrecord, bytes(6) + bytes([12, 0])) == ("НС12-", False)
    assert get_value(BinaryType.IZMrecord, bytes(8) + b"\xa0\xa1 ok".ljust(16, b" ")) == ("БГ ok", False)
    assert lcd_chars_to_string(bytes([0xE0, 0xE4, 0x41]), 0, 3) == "ДфA"
    ts = bytes([0x10, 24, 3, 15, 10, 20])
    assert get_value(BinaryType.svcRecordTimestamp, ts)[0].isoformat() == "2024-03-15T10:20:00"
    assert get_value(BinaryType.svcRecordTimestamp, b"\x00" * 6)[0] is None
    try:
        get_value(BinaryType.date, bytes([24, 13, 1, 0]))
    except ValueError:
        pass
    else:
        raise AssertionError("invalid month must raise")


def test_sizes():
    assert size_of(BinaryType.dbentry) == 16 and size_of(BinaryType.i32r32) == 8
    assert size_of(BinaryType.r32x3) == 12 and size_of(BinaryType.u24) == 4
    assert parse_binary_type("DBENTRY") == BinaryType.dbentry


# --- unit tests: addressing / planning ------------------------------------------------------

def test_all_4l_tags_have_address_and_decoder():
    assert set(DEVICES_4L) == {"SPT941", "SPT941_10", "SPT942", "SPT943", "SPG741"}
    for key in DEVICES_4L:
        dev = get_device(key)
        sps = range(7) if key == "SPG741" else [None]
        for t in dev.all_tags():
            for sp in sps:
                lay = tag_layout(key, t, sp)
                assert lay.btype in DECODERS, (key, t.key, lay.btype)
                assert lay.size == size_of(lay.btype) > 0
                assert 0 <= lay.addr
                if lay.in_ram:
                    assert lay.addr + lay.size <= 0x10000 and lay.size <= 64
                if lay.addon_addr is not None:
                    assert not lay.in_ram and lay.addon_addr + 4 <= 0x10000


def test_channel_offset():
    dev = get_device("SPT943")
    v1_1, v1_2 = dev.tag("ТВ1.V1"), dev.tag("ТВ2.V1")
    a, b = tag_layout("SPT943", v1_1), tag_layout("SPT943", v1_2)
    assert (a.addr, a.addon_addr) == (16970, 1312)
    assert (b.addr, b.addon_addr) == (16970 + 9521, 1312 + 72)
    ns2 = tag_layout("SPT943", dev.tag("ТВ2.НС"))
    assert ns2.in_ram and ns2.addr == 190


def test_spg741_mapping():
    assert spg741_mapped_ordinal("ВД/Qр1", 0) == 100 + 7 * 11 + 0
    assert spg741_mapped_ordinal("Vн/Qр2", 0) == 100 + 8 * 11 + 10
    assert spg741_mapped_ordinal("ВД/Qр2", 5) is None  # scheme 5 has no 2nd flow meter
    assert spg741_mapped_address("ВД/Qр2", 5) == 512 + 103 * 16
    assert spg741_mapped_address("ВП/P1", 2) == 512 + (100 + 2) * 16


def test_plans():
    assert plan_ram_reads([(10, 4), (14, 4), (100, 4)]) == [(10, 8), (100, 4)]
    assert plan_ram_reads([(0, 4), (20, 4)]) == [(0, 24)]
    assert plan_ram_reads([(0, 4), (62, 4)]) == [(0, 4), (62, 4)]  # would exceed 64 bytes
    assert plan_ram_reads([(5, 4), (5, 4), (6, 1)]) == [(5, 4)]
    assert plan_flash_reads({1, 2, 3, 5, 9}) == [(1, 5), (9, 1)]


# --- integration tests with the fake device -------------------------------------------------

def build_image(key: str, fake: Fake4LTransport, sp: int = 0) -> dict[str, object]:
    """Encode a value for every tag of `key` into the fake device; return expected values
    (tags that share storage with an earlier one are left out)."""
    dev = get_device(key)
    expected: dict[str, object] = {}
    used: dict[str, list[tuple[int, int]]] = {"ram": [], "flash": []}

    def free(space: str, a: int, n: int) -> bool:
        return all(a + n <= s or e <= a for s, e in used[space])

    if key == "SPG741":  # sensor scheme first: everything else may depend on it
        fake.flash[512:528] = enc_dbentry(str(sp))
        used["flash"].append((512, 528))
    for t in dev.all_tags():
        lay = tag_layout(key, t, sp)
        space = "ram" if lay.in_ram else "flash"
        seed = t.tagdef.ordinal + 7 * t.channel_no
        data, exp = make_value(lay.btype, seed)
        if t.tagdef.name == "ЕИ":
            data, exp = enc_dbentry("1"), "1"
        if key == "SPG741" and t.key == "ОБЩ.СП":
            expected[t.key] = str(sp)
            continue
        if not free(space, lay.addr, lay.size):
            continue
        if lay.addon_addr is not None and not free("ram", lay.addon_addr, 4):
            continue
        mem = fake.ram if lay.in_ram else fake.flash
        mem[lay.addr:lay.addr + lay.size] = data
        used[space].append((lay.addr, lay.addr + lay.size))
        if lay.addon_addr is not None:
            fake.ram[lay.addon_addr:lay.addon_addr + 4] = encode_mfloat(0.25)
            used["ram"].append((lay.addon_addr, lay.addon_addr + 4))
            exp = exp + 0.25
        if t.tagdef.data_type == "Int32" and isinstance(exp, float) and exp.is_integer():
            exp = int(exp)
        if key == "SPT941_10" and t.tagdef.name == "model":
            exp = "1" + exp
        expected[t.key] = exp
    return expected


async def _read_all(key: str, sp: int = 0):
    dev = get_device(key)
    fake = Fake4LTransport(dev.ident_word)
    expected = build_image(key, fake, sp)
    drv = Meter4L(M4Bus(fake), dev, 1)
    vals = await drv.read_tags(dev.all_tags())
    return dev, fake, drv, expected, vals


def test_read_all_tags_every_device():
    for key in DEVICES_4L:
        sps = (0, 2, 6) if key == "SPG741" else (0,)
        for sp in sps:
            dev, fake, drv, expected, vals = run(_read_all(key, sp))
            assert set(vals) == {t.key for t in dev.all_tags()}
            for k, v in vals.items():
                assert v.error is None, (key, k, v.error)
                if k in expected:
                    exp = expected[k]
                    if isinstance(exp, float):
                        assert abs(v.value - exp) < 1e-3 * max(1.0, abs(exp)), (key, k, v.value, exp)
                    else:
                        assert v.value == exp, (key, k, v.value, exp)
            # RAM requests never exceed 64 bytes, flash requests 8 pages
            for entry in fake.log:
                if entry[0] == "ram":
                    assert entry[2] <= 64
                if entry[0] == "flash":
                    assert 1 <= entry[2] <= 8


def test_units_heat():
    dev, fake, drv, expected, vals = run(_read_all("SPT943"))
    assert vals["ТВ1.Q"].units == "ГДж"
    assert vals["ТВ2.P1"].units == "МПа"
    assert vals["ТВ1.t1"].units == "°C"
    assert drv.units(dev.tag("ТВ1.Q")) == "ГДж"
    # SPT941 (01-08) has no ЕИ setting: placeholders are kept
    dev, fake, drv, expected, vals = run(_read_all("SPT941"))
    assert vals["ОБЩ.Q"].units == "[Q]"


def test_units_gas():
    dev, fake, drv, expected, vals = run(_read_all("SPG741"))
    # [P1] has ordinal 54 -> value 54 & 3 = 2 -> кгс/см²; [dP1] 55 & 3 = 3 -> кгс/м²
    assert vals["ОБЩ.P1"].units == "кгс/см²"
    assert vals["ОБЩ.dP1"].units == "кгс/м²"
    assert vals["ОБЩ.[P3]"].value == 76 & 3
    assert vals["ОБЩ.P3"].units == "кПа"  # 76 & 3 == 0


def test_spg741_scheme_dependent_param():
    async def go():
        dev = get_device("SPG741")
        fake = Fake4LTransport(dev.ident_word)
        fake.flash[512:528] = enc_dbentry("2")
        addr = 512 + spg741_mapped_ordinal("ВП/P1", 2) * 16
        fake.flash[addr:addr + 16] = enc_dbentry("1.6", True)
        drv = Meter4L(M4Bus(fake), dev, 1)
        v = (await drv.read_tags([dev.tag("ОБЩ.ВП/P1")]))["ОБЩ.ВП/P1"]
        assert (v.value, v.oper, v.error) == ("1.6", True, None)
        # bad scheme -> per-tag error, no exception
        fake.flash[512:528] = enc_dbentry("9")
        drv2 = Meter4L(M4Bus(fake), dev, 1)
        v = (await drv2.read_tags([dev.tag("ОБЩ.ВП/P1")]))["ОБЩ.ВП/P1"]
        assert v.value is None and v.error
    run(go())


def test_batching_counts():
    async def go():
        dev = get_device("SPT942")
        fake = Fake4LTransport(dev.ident_word)
        build_image("SPT942", fake)
        drv = Meter4L(M4Bus(fake), dev, 1)
        tags = [dev.tag(k) for k in ("ТВ1.t1", "ТВ1.t2", "ТВ1.G1", "ТВ1.P1")]
        await drv.read_tags(tags)
        assert [e for e in fake.log if e[0] == "ram"] == [("ram", 548, 28)]
        fake.log.clear()
        tags = [dev.tag(k) for k in ("ТВ1.V1", "ТВ1.V2", "ТВ1.M1", "ТВ1.Q")]
        r1 = await drv.read_tags(tags)
        flash = [e for e in fake.log if e[0] == "flash"]
        assert flash == [("flash", 288, 2)], flash  # V1 straddles pages 288/289
        assert [e for e in fake.log if e[0] == "ram"] == [("ram", 668, 28)]
        # totals change in the device: the next poll must see the new value (no stale cache)
        fake.flash[18494:18502] = enc_i32r32(5, 0.0)
        fake.log.clear()
        r2 = await drv.read_tags(tags)
        assert r1["ТВ1.V1"].value != r2["ТВ1.V1"].value
        assert abs(r2["ТВ1.V1"].value - 5.25) < 1e-6
        assert len([e for e in fake.log if e[0] == "flash"]) == 1
        assert not [e for e in fake.log if e[0] == "hs"]  # session reused
    run(go())


def test_ram_fallback_on_device_error():
    async def go():
        dev = get_device("SPT942")
        fake = Fake4LTransport(dev.ident_word)
        build_image("SPT942", fake)
        fake.forbidden_ram = [(553, 555)]  # inside G2 (552..555)
        drv = Meter4L(M4Bus(fake), dev, 1)
        vals = await drv.read_tags([dev.tag("ТВ1.G1"), dev.tag("ТВ1.G2"), dev.tag("ТВ1.G3")])
        assert vals["ТВ1.G1"].error is None and vals["ТВ1.G3"].error is None
        assert vals["ТВ1.G2"].value is None and vals["ТВ1.G2"].error == "ошибка 0"
    run(go())


def test_read_info_and_close():
    async def go():
        dev = get_device("SPT941_10")
        fake = Fake4LTransport(dev.ident_word, ver=5)
        build_image("SPT941_10", fake)
        drv = Meter4L(M4Bus(fake), dev, 1)
        info = await drv.read_info()
        assert info.serial == str(0x123456)
        assert info.model == "12"
        assert info.extra["hw_version"] == 5
        await drv.close()
        assert fake.log[-1] == ("close",)
    run(go())


def test_ident_mismatch():
    async def go():
        dev = get_device("SPT943")
        fake = Fake4LTransport(0x1234)
        drv = Meter4L(M4Bus(fake), dev, 1)
        try:
            await drv.read_tags([dev.tag("ТВ1.t1")])
        except Exception as err:  # LogikaProtocolError
            assert "mismatch" in str(err)
        else:
            raise AssertionError("expected ident mismatch")
    run(go())


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"FAIL {name}: {e!r}")
    sys.exit(1 if failed else 0)
