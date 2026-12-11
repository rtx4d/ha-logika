"""Config flow: connection -> device identification; options: poll interval and tag selection."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (NumberSelector, NumberSelectorConfig, NumberSelectorMode,
                                            SelectOptionDict, SelectSelector, SelectSelectorConfig,
                                            SelectSelectorMode)

from .const import (BAUDRATES, CONF_DISABLE_ZERO, CONF_SHOW_TAG_NAMES, CONF_BAUDRATE, CONF_DEVICE_KEY, CONF_DEVICE_SERIAL, CONF_NT, CONF_PROTOCOL,
                    CONF_SCAN_INTERVAL, CONF_SERIAL_URL, CONF_TAGS, CONF_TIMEOUT, CONF_TRANSPORT,
                    DEFAULT_BAUDRATE, DEFAULT_PORT, DEFAULT_SCAN_INTERVAL, DEFAULT_TIMEOUT, DOMAIN,
                    MIN_SCAN_INTERVAL, TRANSPORT_SERIAL, TRANSPORT_TCP, TRANSPORT_UDP)
from .coordinator import link_id, make_link
from .logika_proto import PROTOCOL_M4, PROTOCOL_SPBUS, LogikaError, all_devices, get_device
from .logika_proto.devices import tag_kind_name

_LOGGER = logging.getLogger(__name__)

PROTOCOL_AUTO = "auto"

_PROTO_SELECTOR = SelectSelector(SelectSelectorConfig(
    options=[PROTOCOL_AUTO, PROTOCOL_M4, PROTOCOL_SPBUS], translation_key="protocol",
    mode=SelectSelectorMode.DROPDOWN))
_NT_SELECTOR = NumberSelector(NumberSelectorConfig(min=0, max=255, step=1, mode=NumberSelectorMode.BOX))


def _net_schema(d: dict) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=d.get(CONF_HOST, "")): str,
        vol.Required(CONF_PORT, default=d.get(CONF_PORT, DEFAULT_PORT)): vol.All(vol.Coerce(int), vol.Range(1, 65535)),
        vol.Required(CONF_PROTOCOL, default=d.get(CONF_PROTOCOL, PROTOCOL_AUTO)): _PROTO_SELECTOR,
        vol.Optional(CONF_NT, description={"suggested_value": d.get(CONF_NT)}): _NT_SELECTOR,
        vol.Required(CONF_TIMEOUT, default=d.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)): vol.All(
            vol.Coerce(float), vol.Range(1, 60)),
        vol.Required(CONF_DISABLE_ZERO, default=d.get(CONF_DISABLE_ZERO, True)): bool,
        vol.Required(CONF_SHOW_TAG_NAMES, default=d.get(CONF_SHOW_TAG_NAMES, True)): bool,
    })


def _serial_schema(d: dict) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_SERIAL_URL, default=d.get(CONF_SERIAL_URL, "/dev/ttyUSB0")): str,
        vol.Required(CONF_BAUDRATE, default=str(d.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))): SelectSelector(
            SelectSelectorConfig(options=[str(b) for b in BAUDRATES], mode=SelectSelectorMode.DROPDOWN)),
        vol.Required(CONF_PROTOCOL, default=d.get(CONF_PROTOCOL, PROTOCOL_AUTO)): _PROTO_SELECTOR,
        vol.Optional(CONF_NT, description={"suggested_value": d.get(CONF_NT)}): _NT_SELECTOR,
        vol.Required(CONF_TIMEOUT, default=d.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)): vol.All(
            vol.Coerce(float), vol.Range(1, 60)),
        vol.Required(CONF_DISABLE_ZERO, default=d.get(CONF_DISABLE_ZERO, True)): bool,
        vol.Required(CONF_SHOW_TAG_NAMES, default=d.get(CONF_SHOW_TAG_NAMES, True)): bool,
    })


async def _probe(hass: HomeAssistant, data: dict) -> tuple[dict, str]:
    """Connect, identify device, read serial. Returns (completed data, title).

    If the line is already used by a configured device, its link is reused (most converters
    accept a single TCP client only), so further devices on the same bus can be added.
    """
    shared = hass.data.get(DOMAIN, {}).get("links", {}).get(link_id(data))
    if shared is not None:
        protos = [shared.link.protocol]
    elif data[CONF_PROTOCOL] == PROTOCOL_AUTO:
        protos = [PROTOCOL_M4, PROTOCOL_SPBUS]
    else:
        protos = [data[CONF_PROTOCOL]]
    last: Exception | None = None
    for proto in protos:
        d = {**data, CONF_PROTOCOL: proto}
        link = shared.link if shared is not None else make_link(d)
        try:
            dev = await link.identify(d.get(CONF_NT))
            drv = await link.open_device(d.get(CONF_NT), dev)
            info = await drv.read_info()
            try:
                await drv.close()
            except LogikaError:
                pass
            d[CONF_DEVICE_KEY] = dev.key
            d[CONF_DEVICE_SERIAL] = info.serial
            return d, f"{dev.caption} №{info.serial}" if info.serial else dev.caption
        except (LogikaError, OSError, TimeoutError) as err:
            _LOGGER.debug("probe %s failed: %s", proto, err)
            last = err
        finally:
            if shared is None:
                await link.close()
    raise last or LogikaError("no answer")


def _disable_zero_sensors(hass: HomeAssistant, entry: ConfigEntry) -> int:
    """Disable this entry's sensors whose current state is exactly 0."""
    reg = er.async_get(hass)
    n = 0
    for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
        if ent.domain != "sensor" or ent.disabled_by is not None:
            continue
        st = hass.states.get(ent.entity_id)
        try:
            zero = st is not None and float(st.state) == 0
        except ValueError:
            zero = False
        if zero:
            reg.async_update_entity(ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
            n += 1
    _LOGGER.info("disabled %d zero-valued sensors of %s", n, entry.title)
    return n


class LogikaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.hass.async_add_executor_job(all_devices)
        return self.async_show_menu(step_id="user", menu_options=[TRANSPORT_TCP, TRANSPORT_UDP, TRANSPORT_SERIAL])

    async def async_step_tcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._net_step(TRANSPORT_TCP, user_input)

    async def async_step_udp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._net_step(TRANSPORT_UDP, user_input)

    async def _net_step(self, transport: str, user_input: dict | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            return await self._finish({**user_input, CONF_TRANSPORT: transport}, transport, errors)
        return self.async_show_form(step_id=transport, data_schema=_net_schema({}), errors=errors)

    async def async_step_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = {**user_input, CONF_BAUDRATE: int(user_input[CONF_BAUDRATE])}
            return await self._finish({**user_input, CONF_TRANSPORT: TRANSPORT_SERIAL}, TRANSPORT_SERIAL, errors)
        return self.async_show_form(step_id=TRANSPORT_SERIAL, data_schema=_serial_schema({}), errors=errors)

    async def _finish(self, data: dict, step: str, errors: dict) -> ConfigFlowResult:
        if data.get(CONF_NT) is not None:
            data[CONF_NT] = int(data[CONF_NT])
        try:
            data, title = await _probe(self.hass, data)
        except LogikaError as err:
            _LOGGER.info("Logika probe failed: %s", err)
            errors["base"] = "cannot_connect"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("unexpected error while probing")
            errors["base"] = "unknown"
        else:
            uid = f"{data[CONF_DEVICE_KEY]}_{data.get(CONF_DEVICE_SERIAL) or link_id(data) + '_' + str(data.get(CONF_NT))}"
            await self.async_set_unique_id(uid)
            self._abort_if_unique_id_configured(updates={k: v for k, v in data.items()
                                                         if k not in (CONF_DEVICE_KEY, CONF_DEVICE_SERIAL)})
            return self.async_create_entry(title=title, data=data)
        schema = _serial_schema(data) if step == TRANSPORT_SERIAL else _net_schema(data)
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LogikaOptionsFlow()


class LogikaOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.hass.async_add_executor_job(all_devices)
        dev = get_device(self.config_entry.data[CONF_DEVICE_KEY])
        if user_input is not None:
            tags = user_input.get(CONF_TAGS) or []
            if user_input.get(CONF_DISABLE_ZERO):
                _disable_zero_sensors(self.hass, self.config_entry)
            return self.async_create_entry(data={
                CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                CONF_SHOW_TAG_NAMES: bool(user_input.get(CONF_SHOW_TAG_NAMES, True)),
                **({CONF_TAGS: tags} if tags else {}),
            })
        options = []
        for t in dev.all_tags():
            desc = t.tagdef.description or ""
            options.append(SelectOptionDict(
                value=t.key, label=f"{t.key} [{tag_kind_name(t.tagdef.kind)}] {desc}"[:120]))
        cur = self.config_entry.options
        schema = vol.Schema({
            vol.Required(CONF_SCAN_INTERVAL, default=cur.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)):
                NumberSelector(NumberSelectorConfig(min=MIN_SCAN_INTERVAL, max=86400, step=1,
                                                    mode=NumberSelectorMode.BOX)),
            vol.Required(CONF_SHOW_TAG_NAMES, default=cur.get(
                CONF_SHOW_TAG_NAMES, self.config_entry.data.get(CONF_SHOW_TAG_NAMES, True))): bool,
            vol.Optional(CONF_DISABLE_ZERO, default=False): bool,
            vol.Optional(CONF_TAGS, description={"suggested_value": cur.get(CONF_TAGS, [])}): SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.DROPDOWN,
                                     sort=False)),
        })
        return self.async_show_form(step_id="init", data_schema=schema)
