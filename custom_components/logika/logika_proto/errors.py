"""Exceptions."""


class LogikaError(Exception):
    """Base error."""


class LogikaConnectionError(LogikaError):
    """Transport-level failure (connect, socket closed)."""


class LogikaTimeout(LogikaError):
    """No (complete) answer in time."""


class LogikaProtocolError(LogikaError):
    """Malformed frame, checksum error, unexpected reply."""


class LogikaDeviceError(LogikaError):
    """Device returned an error reply."""

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message or f"device error code {code}")
        self.code = code


class LogikaUnsupportedDevice(LogikaError):
    """Device answered, but its type is unknown."""
