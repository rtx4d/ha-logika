"""Offline tests for the SPBus (X6) protocol and the Meter6 driver.

Runs with pytest or directly: `python tests/test_spbus.py`.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "logika"))

from logika_proto.checksum import crc16  # noqa: E402
from logika_proto.client import PROTOCOL_SPBUS, LogikaLink  # noqa: E402
from logika_proto.devices import FAMILY_6, FAMILY_6N, all_devices, get_device  # noqa: E402
from logika_proto.errors import LogikaProtocolError, LogikaTimeout, LogikaUnsupportedDevice  # noqa: E402
from logika_proto.meter6 import Meter6, convert_value, parse_ns_list  # noqa: E402
from logika_proto.spbus import (DLE, ETX, SOH, STX, US, Func, SPBusBus, SPBusPacket, identify_x6,  # noqa: E402
                                read_params_packet)
from logika_proto.transport import Transport  # noqa: E402

DEVICES_X6 = sorted(k for k, d in all_devices().items() if d.family in (FAMILY_6, FAMILY_6N))

# Sample 099 identification strings for every X6 model (formats from the "Тип" ranges)
IDENTS = {
    "SPE542": ["542.01сннааа"],
    "SPE543": ["543v01.02"],
    "SPG761": ["761.12снн"],
    "SPG761_1": ["761.1v01.2.3", "761.2v05"],
    "SPG761_3": ["761.3v01", "761.4v02.1"],
    "SPG762": ["762.03снн"],
    "SPG762_1": ["762.1v01", "762.2v03"],
    "SPG762_3": ["762.3v01", "762.4v01"],
    "SPG763": ["763.05абв"],
    "SPG763_1": ["763.1v02", "763.2v01"],
    "SPG763_3": ["763.3v01", "763.4v05"],
    "SPT961": ["961.07снн"],
    "SPT961M": ["961.Мисннааа", "961.M12"],
    "SPT961_1": ["961.1v01-0203", "961.2v02-0001"],
    "SPT961_1M": ["961.1V01.2.03", "961.2V05.1.01"],
    "SPT962": ["962v01.2.3.04"],
    "SPT963": ["963v02.1.0.01"],
}


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# --- fake device ----------------------------------------------------------------------------

class FakeSPBusTransport(Transport):
    """Emulates SPBus devices: answers ReadParam / ReadIdxParam with framed replies.

    params:  {(nt, channel, ordinal): (value, eu)}  (nt None = addressless)
    indexed: {(nt, channel, ordinal, index): (value, eu)}
    """

    def __init__(self, params=None, indexed=None, *, crlf=False, noise=b"", stale=False,
                 corrupt_crc=False) -> None:
        super().__init__(timeout=0.3)
        self.params = params or {}
        self.indexed = indexed or {}
        self.crlf, self.noise, self.stale, self.corrupt_crc = crlf, noise, stale, corrupt_crc
        self.rx = bytearray()
        self.opened = False
        self.requests: list[SPBusPacket] = []

    @property
    def is_open(self) -> bool:
        return self.opened

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.opened = False

    async def write(self, data: bytes) -> None:
        req = SPBusPacket.decode(data)
        self.requests.append(req)
        nt = req.dad
        recs = [list(r) for r in req.records]
        out: list[list[str]] = []
        if req.func == Func.READ_PARAM:
            for ch, o in req.records:
                key = (nt, int(ch), int(o))
                v, eu = self.params.get(key, ("Параметр?", ""))
                out += [[ch, o], [v, eu] if eu else [v]]
        elif req.func == Func.READ_IDX_PARAM:
            ch, o, start, cnt = (int(x) for x in recs[0])
            out.append(recs[0])
            for i in range(start, start + cnt):
                v, eu = self.indexed.get((nt, ch, o, i), ("Индекс?", ""))
                out.append([v, eu] if eu else [v])
        else:
            raise AssertionError(f"unexpected func {req.func}")
        if nt is not None and nt not in {k[0] for k in list(self.params) + list(self.indexed)}:
            return  # nobody at this address
        rsp = SPBusPacket(req.func, out, req.head, req.sad, req.dad)
        frame = rsp.encode()
        if self.crlf:
            frame = self._reframe_crlf(rsp)
        if self.corrupt_crc:
            frame = frame[:-1] + bytes([frame[-1] ^ 0xFF])
        if self.stale:  # an old reply with a different packet id first
            self.rx += SPBusPacket(req.func, out, "old", req.sad, req.dad).encode()
        self.rx += self.noise + frame

    @staticmethod
    def _reframe_crlf(p: SPBusPacket) -> bytes:
        body = bytearray([DLE, SOH])
        if p.dad is not None:
            body += bytes([p.dad, p.sad])
        body += bytes([DLE, US, p.func]) + p.head.encode() + bytes([DLE, STX])
        body += "".join("".join("\t" + f for f in r) + "\r\n" for r in p.records).encode("cp866")
        body += bytes([DLE, ETX])
        c = crc16(body[2:])
        return bytes(body + bytes([c >> 8, c & 0xFF]))

    async def _recv(self, timeout: float) -> bytes:
        if not self.rx:
            await asyncio.sleep(min(timeout, 0.01))
            raise LogikaTimeout("no data")
        data, self.rx = bytes(self.rx), bytearray()
        return data


# --- packet encode / decode -----------------------------------------------------------------

def test_encode_known_frame():
    p = read_params_packet([(0, 99)], head="7")
    raw = p.encode()
    body = bytes([DLE, SOH, DLE, US, 0x1D]) + b"7" + bytes([DLE, STX]) + b"\t0\t99\x0c" + bytes([DLE, ETX])
    c = crc16(body[2:])
    assert raw == body + bytes([c >> 8, c & 0xFF])
    assert crc16(raw[2:]) == 0  # CRC transmitted MSB first


def test_encode_addresses_and_dle_stuffing():
    p = SPBusPacket(Func.READ_PARAM, [["1", "156"]], "S1", dad=0x10, sad=0x90)
    raw = p.encode()
    assert raw[:6] == bytes([DLE, SOH, DLE, DLE, 0x90, DLE])
    q = SPBusPacket.decode(raw)
    assert (q.dad, q.sad, q.head, q.func, q.records) == (0x10, 0x90, "S1", Func.READ_PARAM, [["1", "156"]])
    p2 = SPBusPacket(Func.READ_PARAM, [["0", "3"]], "x", dad=5, sad=0x10)
    q2 = SPBusPacket.decode(b"\xff\x00" + p2.encode())
    assert (q2.dad, q2.sad) == (5, 0x10)


def test_decode_roundtrip_cyrillic_and_crc_error():
    p = SPBusPacket(Func.READ_PARAM, [["1", "161"], ["123.456", "ГДж"], ["0", "8"], ["Параметр?"]], "3")
    raw = p.encode()
    q = SPBusPacket.decode(raw)
    assert q.records == p.records and q.dad is None and q.sad is None
    bad = bytearray(raw)
    bad[10] ^= 0x01  # flip a bit in the data field
    try:
        SPBusPacket.decode(bytes(bad))
    except LogikaProtocolError:
        pass
    else:
        raise AssertionError("expected CRC error")


def test_decode_crlf_records():
    p = SPBusPacket(Func.READ_PARAM, [["0", "60"], ["11-12-26"]], "1")
    raw = FakeSPBusTransport._reframe_crlf(p)
    assert SPBusPacket.decode(raw).records == [["0", "60"], ["11-12-26"]]


def test_encode_rejects_half_address():
    try:
        SPBusPacket(Func.READ_PARAM, [], "", dad=1, sad=None).encode()
    except ValueError:
        pass
    else:
        raise AssertionError


# --- identification -------------------------------------------------------------------------

def test_identify_all_models():
    assert sorted(IDENTS) == DEVICES_X6
    for key, samples in IDENTS.items():
        for s in samples:
            got, model = identify_x6(s)
            assert got == key, (s, got, key)
            if key.endswith(("_1", "_3", "_1M")):
                assert model == s[4], (s, model)


def test_identify_unsupported():
    for s in ("A79xx", "960.1v", "96", "761", "961.xv"):
        try:
            identify_x6(s)
        except LogikaUnsupportedDevice:
            pass
        else:
            raise AssertionError(s)


def test_bus_identify_every_model_addressless():
    async def go():
        for key, samples in IDENTS.items():
            fake = FakeSPBusTransport({(None, 0, 99): (samples[0], "")})
            link = LogikaLink(fake, PROTOCOL_SPBUS)
            dev = await link.identify(None)
            assert dev.key == key
            assert fake.opened  # opened lazily
            await link.close()
            assert not fake.opened
    run(go())


def test_bus_identify_addressed_via_gateway():
    async def go():
        # gateway (own address 02, max 10) answers 003 addressless; device 5 answers 099
        fake = FakeSPBusTransport({(None, 0, 3): ("0000002100", ""), (5, 0, 99): ("962v01.2.3.04", "")})
        bus = SPBusBus(fake)
        async with bus.lock:
            dev = await bus.identify(5)
        assert dev.key == "SPT962"
        last = fake.requests[-1]
        assert (last.dad, last.sad) == (5, 0x80 | 2)
        # device above configured max address
        try:
            await bus.identify(11)
        except Exception as err:  # noqa: BLE001
            assert "max" in str(err)
        else:
            raise AssertionError
    run(go())


def test_noise_stale_and_crlf_replies():
    async def go():
        fake = FakeSPBusTransport({(None, 0, 99): ("963v02", "")}, noise=b"\x00\xff\x10\x10\x01",
                                  stale=True, crlf=True)
        dev = await SPBusBus(fake).identify(None)
        assert dev.key == "SPT963"
    run(go())


def test_crc_error_raises():
    async def go():
        fake = FakeSPBusTransport({(None, 0, 99): ("963v02", "")}, corrupt_crc=True)
        try:
            await SPBusBus(fake).identify(None)
        except LogikaProtocolError:
            pass
        else:
            raise AssertionError
    run(go())


def test_timeout_when_no_device():
    async def go():
        fake = FakeSPBusTransport({(None, 0, 99): ("963v02", "")})
        bus = SPBusBus(fake, src_addr=0x81)
        try:
            await bus.read_params(7, [(0, 99)])
        except LogikaTimeout:
            pass
        else:
            raise AssertionError
    run(go())


# --- Meter6 ---------------------------------------------------------------------------------

def _spt962_fake(nt):
    params = {
        (nt, 0, 99): ("962v01.2.3.04", ""),
        (nt, 0, 8): ("12345", ""),
        (nt, 0, 60): ("11-12-26", ""),
        (nt, 0, 61): ("12:34:56", ""),
        (nt, 1, 156): ("71.25", "°C"),
        (nt, 2, 156): ("45.5", "°C"),
        (nt, 1, 157): ("1.234", "т/ч"),
        (nt, 1, 161): ("12345.678", "ГДж"),
        (nt, 1, 160): ("98765.4", "т"),
        (nt, 0, 55): ("17", ""),
    }
    indexed = {
        (nt, 0, 99, 0): ("962v01.2.3.04", ""),
        (nt, 0, 99, 1): ("1-12345-0001", ""),
        (nt, 0, 54, 4): ("010126/101010", ""),
        (nt, 0, 54, 5): ("020126/101010", ""),
        (nt, 1, 149, 0): ("958.4", "кг/м3"),
        (nt, 1, 149, 1): ("298.6", "кДж/кг"),
        (nt, 0, 94, 0): ("НС03т1", ""),
        (nt, 0, 94, 1): ("НС17", ""),
        (nt, 0, 94, 2): ("НС03т2", ""),
        (nt, 0, 94, 3): ("-", ""),
    }
    for i in range(4, 100):
        indexed[(nt, 0, 94, i)] = ("-", "")
    return FakeSPBusTransport(params, indexed)


def test_meter6_read_tags_roundtrip():
    async def go():
        dev = get_device("SPT962")
        fake = _spt962_fake(None)
        drv = Meter6(SPBusBus(fake), dev, None)
        keys = ["т1.T", "т2.T", "т1.G", "т1.W", "т1.M", "0.Дата", "0.Время", "0.Nквит(055)",
                "0.Зщ1", "0.Зщ0", "т1.Ro", "т1.h", "0.НСт", "т3.T"]
        tags = [dev.tag(k) for k in keys]
        res = await drv.read_tags(tags)
        assert list(res) == keys
        assert res["т1.T"].value == 71.25 and res["т1.T"].units == "°C"
        assert res["т2.T"].value == 45.5
        assert res["т1.W"].value == 12345.678 and res["т1.W"].units == "ГДж"
        assert res["0.Nквит(055)"].value == 17 and isinstance(res["0.Nквит(055)"].value, int)
        assert res["0.Дата"].value == "11-12-26"
        assert res["0.Зщ1"].value == "010126/101010"
        assert res["т1.Ro"].value == 958.4 and res["т1.Ro"].units == "кг/м3"
        assert res["0.НСт"].value == [3, 17] and res["0.НСт"].error is None
        assert drv.last_ns_raw[:3] == ["НС03т1", "НС17", "НС03т2"]
        assert res["т3.T"].value is None and res["т3.T"].error == "Параметр?"
        assert drv.units(dev.tag("т1.T")) == "°C"
        # batching: 9 plain tags -> 1 ReadParam; 054н04..05 -> 1 run; 149н00..01 -> 1 run; 094 -> 1 chunk
        funcs = [r.func for r in fake.requests]
        assert funcs.count(Func.READ_PARAM) == 1
        assert funcs.count(Func.READ_IDX_PARAM) == 3
        idx = [r.records[0] for r in fake.requests if r.func == Func.READ_IDX_PARAM]
        assert ["0", "54", "4", "2"] in idx and ["1", "149", "0", "2"] in idx and ["0", "94", "0", "16"] in idx
    run(go())


def test_meter6_batches_large_requests():
    async def go():
        dev = get_device("SPT962")
        fake = _spt962_fake(3)
        fake.params[(None, 0, 3)] = ("0000001500", "")
        drv = Meter6(SPBusBus(fake), dev, 3)
        tags = [t for t in dev.all_tags() if t.tagdef.raw.get("Type") == 1 and t.tagdef.channel.key == "т"][:40]
        res = await drv.read_tags(tags)
        assert len(res) == len(tags)
        reads = [r for r in fake.requests if r.func == Func.READ_PARAM and r.dad == 3]
        assert [len(r.records) for r in reads] == [16, 16, 8]
        assert all(r.sad == 0x81 for r in reads)
    run(go())


def test_meter6_read_info():
    async def go():
        dev = get_device("SPT962")
        drv = Meter6(SPBusBus(_spt962_fake(None)), dev, None)
        info = await drv.read_info()
        assert info.serial == "1-12345-0001"
        assert info.version == "962v01.2.3.04"
        assert info.extra["device_no"] == "12345"
        dev1 = get_device("SPT961_1")
        fake = FakeSPBusTransport({(None, 0, 99): ("961.2v01-0203", ""), (None, 0, 8): ("7", "")},
                                  {(None, 0, 99, 1): ("2-00042-0001", "")})
        info = await Meter6(SPBusBus(fake), dev1, None).read_info()
        assert info.model == "2" and info.serial == "2-00042-0001"
        old = get_device("SPT961")
        fake = FakeSPBusTransport({(None, 0, 99): ("961.07снн", ""), (None, 0, 8): ("7", "")})
        info = await Meter6(SPBusBus(fake), old, None).read_info()
        assert info.serial is None and info.version == "961.07снн"
    run(go())


def test_default_tags():
    for key in DEVICES_X6:
        dev = get_device(key)
        drv = Meter6(SPBusBus(FakeSPBusTransport()), dev, None)
        tags = drv.default_tags()
        assert tags, key
        assert all(t.tagdef.kind in (16, 17, 32) for t in tags)
        assert all(t.tagdef.raw.get("Type") != 16 for t in tags)
        if dev.measure_kind in ("T", "G"):
            assert all(t.tagdef.channel.key != "к" for t in tags)
        if dev.find("0", "НСт") is not None:
            assert any(t.key == "0.НСт" for t in tags)


def test_value_helpers():
    assert convert_value(" 1.5 ", "Double") == 1.5
    assert convert_value("1,5", "Double") == 1.5
    assert convert_value("12", "Int32") == 12
    assert convert_value("abc", "Double") == "abc"
    assert convert_value("x ", "String") == "x"
    assert parse_ns_list(["НС01", "-", "", "05", "НС12т3 НС14", "Индекс?", "НС01т2"]) == [1, 5, 12, 14]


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
