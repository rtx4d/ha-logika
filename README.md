# Logika for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
![Version](https://img.shields.io/github/v/release/rtx4d/ha-logika?label=version)
![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2025.2%2B-41BDF5)

<p align="center">
  <img src="https://media.giphy.com/media/YiNsruV2DYC7UVHv06/giphy.gif" alt="I made-" width="220">
</p>

**[Русский](#русский) · [English](#english)**

---

## Русский

Неофициальная интеграция для приборов учёта **НПФ «Логика»**: тепловычислителей, корректоров газа и сумматоров электроэнергии. **Только чтение!**

### Возможности

- **Текущие значения**: температуры, давления, разность температур, объёмный и массовый расход
- **Итоговые счётчики**: объём, масса, тепловая энергия (Гкал / ГДж / МВт·ч), время интегрирования, штатной и нештатной работы, таймеры СТ1–СТ16
- **НС**: нештатные ситуации с номерами и расшифровкой, плюс бинарный сенсор «Нештатная ситуация» для автоматизаций
- **ДС**: диагностические сообщения
- **Время прибора** и его расхождение с часами Home Assistant
- **Единицы измерения** берутся из настроек самого прибора (кгс/см², МПа, бар, Гкал, ГДж, МВт·ч)
- **Автоматический выбор параметров**: неподключённые входы прибора не создаются, сенсоры с нулевыми показаниями можно отключить одной галочкой
- **Ручной выбор** любых параметров, включая настроечную базу прибора
- **Несколько приборов на одной линии**: адресация по сетевому номеру NT, одно общее подключение
- Интеграция только **читает**. В прибор ничего не записывается.

### Поддерживаемые приборы

| Протокол | Приборы | Проверено на приборе |
|---|---|---|
| M4 / RSbus | СПТ940, СПТ941.20, СПТ943 rev.3, СПТ944, СПГ740, СПГ742, ЛГК410 | ✅ СПТ941.20 |
| M4 / RSbus (старые) | СПТ941, СПТ941.10/11, СПТ942, СПТ943, СПГ741 | — |
| СПСеть / SPBus | СПТ961 (все версии), СПТ962, СПТ963, СПГ761/762/763 (все версии), СПЕ542, СПЕ543 | — |

Если ваш прибор отмечен «—», напишите в [issues](https://github.com/rtx4d/ha-logika/issues), заработал он или нет.
Для разбора проблем приложите лог с включённой отладкой:

```yaml
logger:
  logs:
    custom_components.logika: debug
```

### Установка

**Через HACS:** *HACS → ⋮ → Пользовательские репозитории* → `https://github.com/rtx4d/ha-logika`, тип *Интеграция* → *Добавить*. Затем найдите *Logika* и установите.

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rtx4d&repository=ha-logika&category=integration)

**Вручную:** скопируйте `custom_components/logika` в `config/custom_components/` и перезапустите Home Assistant.

### Настройка

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=logika)

Нажмите кнопку выше (или *Настройки → Устройства и службы → Добавить интеграцию → Logika*) и выберите способ подключения:

- **TCP / UDP**: адрес и порт преобразователя интерфейса (АПС, АДС или любой шлюз Ethernet ↔ RS-232/485 в прозрачном режиме) либо прибора со встроенным Ethernet
- **Последовательный порт**: `/dev/ttyUSB0` или URL pyserial (`rfc2217://host:port`, `socket://host:port`)

В *Настроить* у интеграции можно задать интервал опроса, выбрать параметры вручную, включить или отключить обозначения параметров в названиях (t1, НС, СТ1, Ти…) и отключить сенсоры с нулевыми показаниями.

### Важно

- Интеграция **неофициальная** и не связана с НПФ «Логика».
- Многие шлюзы Ethernet ↔ RS-232/485 принимают только одно TCP-подключение. Программу «Логики» можно запускать параллельно, но на время её работы отдельные опросы могут завершаться тайм-аутом.
- Реализация чтения архивов не планируется.

---

## English

Unofficial integration for **Logika** (НПФ «Логика») metering devices: heat calculators, gas volume correctors and electricity summators. **Read-only!**

### Features

- **Realtime values**: temperatures, pressures, temperature difference, volume and mass flow
- **Totals**: volume, mass, heat energy (Gcal / GJ / MWh), integration / normal / abnormal operation time, timers СТ1–СТ16
- **НС**: abnormal situations (alarms) with codes and descriptions, plus a "Problem" binary sensor for automations
- **ДС**: diagnostic messages
- **Device clock** and its drift from Home Assistant time
- **Units** follow the meter's own settings (kgf/cm², MPa, bar, Gcal, GJ, MWh)
- **Automatic tag selection**: unconnected meter inputs are skipped, zero-reading sensors can be disabled with one checkbox
- **Manual selection** of any parameter, including the meter's configuration database
- **Several meters on one line**: addressed by network number NT, sharing one connection
- The integration only **reads**. Nothing is written to the meter.

### Supported devices

| Protocol | Devices | Tested on hardware |
|---|---|---|
| M4 / RSbus | СПТ940, СПТ941.20, СПТ943 rev.3, СПТ944, СПГ740, СПГ742, ЛГК410 | ✅ СПТ941.20 |
| M4 / RSbus (legacy) | СПТ941, СПТ941.10/11, СПТ942, СПТ943, СПГ741 | — |
| SPBus (СПСеть) | СПТ961 (all versions), СПТ962, СПТ963, СПГ761/762/763 (all versions), СПЕ542, СПЕ543 | — |

If you own a device marked "—", please report in [issues](https://github.com/rtx4d/ha-logika/issues) whether it works, with a debug log (`custom_components.logika: debug`).

### Installation

**HACS:** *HACS → ⋮ → Custom repositories* → `https://github.com/rtx4d/ha-logika`, type *Integration* → *Add*, then search for *Logika* and install it.

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rtx4d&repository=ha-logika&category=integration)

**Manual:** copy `custom_components/logika` to `config/custom_components/` and restart Home Assistant.

### Setup

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=logika)

Press the button above (or *Settings → Devices & services → Add integration → Logika*) and choose the connection type:

- **TCP / UDP**: address and port of the interface converter (Logika АПС / АДС or any transparent Ethernet ↔ RS-232/485 gateway), or of a meter with built-in Ethernet
- **Serial port**: `/dev/ttyUSB0` or a pyserial URL (`rfc2217://host:port`, `socket://host:port`)

Under *Configure* you can set the scan interval, pick tags manually, toggle parameter designations in entity names (t1, НС, СТ1, Ти…) and disable zero-reading sensors.

### Notes

- This integration is **unofficial** and not affiliated with НПФ «Логика».
- Many Ethernet ↔ RS-232/485 gateways accept a single TCP client. The Logika software can run alongside, but while it is active some polls may time out.
- Archive reading is not planned.

### Development

`custom_components/logika/logika_proto` is a standalone asyncio library with no Home Assistant dependency:
`m4.py` (M4 frames, CRC16, TLV tags), `meter4m.py`, `meter4l.py` + `l4types.py`, `spbus.py` + `meter6.py`,
and `devices.json`, the parameter catalogue for every device. Tests run with `python tests/test_meter4l.py` and `python tests/test_spbus.py`.
