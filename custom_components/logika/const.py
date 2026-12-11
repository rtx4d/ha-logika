"""Constants for the Logika integration."""
from __future__ import annotations

DOMAIN = "logika"

CONF_TRANSPORT = "transport"  # tcp | udp | serial
CONF_PROTOCOL = "protocol"  # m4 | spbus
CONF_NT = "nt"  # network address on the bus, None = point-to-point
CONF_SERIAL_URL = "serial_url"
CONF_BAUDRATE = "baudrate"
CONF_TIMEOUT = "timeout"
CONF_DEVICE_KEY = "device_key"
CONF_DEVICE_SERIAL = "device_serial"
CONF_TAGS = "tags"  # explicit tag key list; absent = automatic
CONF_SCAN_INTERVAL = "scan_interval"
CONF_SHOW_TAG_NAMES = "show_tag_names"  # prefix entity names with vendor designations
CONF_DISABLE_ZERO = "disable_zero"  # create sensors reading 0 at first poll as disabled

TRANSPORT_TCP = "tcp"
TRANSPORT_UDP = "udp"
TRANSPORT_SERIAL = "serial"

DEFAULT_PORT = 8000
DEFAULT_BAUDRATE = 2400
DEFAULT_TIMEOUT = 5.0
DEFAULT_SCAN_INTERVAL = 60
MIN_SCAN_INTERVAL = 10

BAUDRATES = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
