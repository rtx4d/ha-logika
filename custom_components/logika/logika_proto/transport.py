"""Byte transports for Logika meters: TCP, UDP and serial (local port or pyserial URL)."""
from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod

from .errors import LogikaConnectionError, LogikaTimeout

_LOGGER = logging.getLogger(__name__)


class Transport(ABC):
    """Async byte stream with exact-length reads."""

    def __init__(self, timeout: float = 5.0) -> None:
        self.timeout = timeout
        self._buf = bytearray()

    @property
    @abstractmethod
    def is_open(self) -> bool: ...

    @abstractmethod
    async def open(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def write(self, data: bytes) -> None: ...

    @abstractmethod
    async def _recv(self, timeout: float) -> bytes:
        """Return at least one byte or raise LogikaTimeout."""

    @property
    def is_serial(self) -> bool:
        return False

    async def read_exact(self, n: int, timeout: float | None = None) -> bytes:
        timeout = self.timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(self._buf) < n:
            left = deadline - loop.time()
            if left <= 0:
                raise LogikaTimeout(f"timeout waiting for {n} bytes (have {len(self._buf)})")
            self._buf += await self._recv(left)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        _LOGGER.debug("RX %s", out.hex())
        return out

    async def purge_rx(self, settle: float = 0.05) -> None:
        """Drop everything already received (and whatever arrives within `settle` seconds)."""
        self._buf.clear()
        while True:
            try:
                data = await self._recv(settle)
            except LogikaTimeout:
                return
            _LOGGER.debug("purged %s", data.hex())


class TcpTransport(Transport):
    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        super().__init__(timeout)
        self.host, self.port = host, port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    def __repr__(self) -> str:
        return f"tcp://{self.host}:{self.port}"

    @property
    def is_open(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def open(self) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout
            )
        except (OSError, asyncio.TimeoutError) as err:
            raise LogikaConnectionError(f"cannot connect to {self}: {err}") from err
        self._buf.clear()

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except OSError:
                pass
        self._reader = self._writer = None

    async def write(self, data: bytes) -> None:
        if not self.is_open:
            raise LogikaConnectionError("connection is closed")
        _LOGGER.debug("TX %s", data.hex())
        self._writer.write(data)
        try:
            await self._writer.drain()
        except OSError as err:
            raise LogikaConnectionError(str(err)) from err

    async def _recv(self, timeout: float) -> bytes:
        if self._reader is None:
            raise LogikaConnectionError("connection is closed")
        try:
            data = await asyncio.wait_for(self._reader.read(4096), timeout)
        except asyncio.TimeoutError as err:
            raise LogikaTimeout("read timeout") from err
        except OSError as err:
            raise LogikaConnectionError(str(err)) from err
        if not data:
            await self.close()
            raise LogikaConnectionError("connection closed by peer")
        return data


class _UdpProto(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self.queue.put_nowait(data)


class UdpTransport(Transport):
    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        super().__init__(timeout)
        self.host, self.port = host, port
        self._tr: asyncio.DatagramTransport | None = None
        self._proto: _UdpProto | None = None

    def __repr__(self) -> str:
        return f"udp://{self.host}:{self.port}"

    @property
    def is_open(self) -> bool:
        return self._tr is not None

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            self._tr, self._proto = await loop.create_datagram_endpoint(
                _UdpProto, remote_addr=(self.host, self.port)
            )
        except OSError as err:
            raise LogikaConnectionError(f"cannot open {self}: {err}") from err
        self._buf.clear()

    async def close(self) -> None:
        if self._tr is not None:
            self._tr.close()
        self._tr = self._proto = None

    async def write(self, data: bytes) -> None:
        if self._tr is None:
            raise LogikaConnectionError("connection is closed")
        _LOGGER.debug("TX %s", data.hex())
        self._tr.sendto(data)

    async def _recv(self, timeout: float) -> bytes:
        if self._proto is None:
            raise LogikaConnectionError("connection is closed")
        try:
            return await asyncio.wait_for(self._proto.queue.get(), timeout)
        except asyncio.TimeoutError as err:
            raise LogikaTimeout("read timeout") from err


class SerialTransport(Transport):
    """Local serial port (/dev/ttyUSB0, COM3) or any pyserial URL (rfc2217://, socket://)."""

    def __init__(self, url: str, baudrate: int = 2400, timeout: float = 5.0) -> None:
        super().__init__(timeout)
        self.url, self.baudrate = url, baudrate
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    def __repr__(self) -> str:
        return f"serial:{self.url}@{self.baudrate}"

    @property
    def is_serial(self) -> bool:
        return True

    @property
    def is_open(self) -> bool:
        return self._writer is not None

    async def open(self) -> None:
        try:
            import serial_asyncio_fast as serial_asyncio  # shipped with Home Assistant
        except ImportError:  # pragma: no cover
            import serial_asyncio  # type: ignore[no-redef]
        try:
            self._reader, self._writer = await serial_asyncio.open_serial_connection(
                url=self.url, baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1
            )
        except Exception as err:  # serial.SerialException and OSError
            raise LogikaConnectionError(f"cannot open {self}: {err}") from err
        self._buf.clear()

    async def set_baudrate(self, baudrate: int) -> None:
        self.baudrate = baudrate
        if self._writer is not None:
            self._writer.transport.serial.baudrate = baudrate  # type: ignore[attr-defined]

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
        self._reader = self._writer = None

    async def write(self, data: bytes) -> None:
        if self._writer is None:
            raise LogikaConnectionError("port is closed")
        _LOGGER.debug("TX %s", data.hex())
        self._writer.write(data)
        await self._writer.drain()

    async def _recv(self, timeout: float) -> bytes:
        if self._reader is None:
            raise LogikaConnectionError("port is closed")
        try:
            data = await asyncio.wait_for(self._reader.read(4096), timeout)
        except asyncio.TimeoutError as err:
            raise LogikaTimeout("read timeout") from err
        if not data:
            raise LogikaConnectionError("port closed")
        return data


def create_transport(kind: str, *, host: str | None = None, port: int | None = None,
                     url: str | None = None, baudrate: int = 2400, timeout: float = 5.0) -> Transport:
    if kind == "tcp":
        return TcpTransport(host, port, timeout)
    if kind == "udp":
        return UdpTransport(host, port, timeout)
    if kind == "serial":
        return SerialTransport(url, baudrate, timeout)
    raise ValueError(f"unknown transport {kind}")
