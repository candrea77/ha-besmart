"""0.10.2: placeholder zeros of Boilers/data are not shown (candrea77/ha-besmart#20).

The cloud sometimes answers HTTP 200 with system pressure, flow and outdoor
temperature at 0.0 (and once the DHW set point at "0") while the boiler works
normally. The sequences below are the values of the debug log of 30/11
(times of the real reads; "500" = HTTP 500).
"""

import pytest

from custom_components.besmart_thermostat import coordinator as coordinator_module

from .conftest import WIFI_BOX, FakeResponse
from .test_setup_and_flows import _custom_integrations, cloud, v2_entry  # noqa: F401

THERMOSTAT_OK = {"status": True, "message": {"mode": "1", "season": "1", "current_temp": "20.5"}}
MODULATION_OK = {"status": True, "message": {"key": "modulation_ratio", "value": "0.0"}}
HTTP_500 = "500"
FIELDS = ("system_pressure", "heating_current_temp", "outdoor_probe_temp", "dhw_target_temp")


def boiler(pressure, flow, outdoor, dhw="38", flame="0", unit="0"):
    return {
        "system_pressure": pressure,
        "heating_current_temp": flow,
        "outdoor_probe_temp": outdoor,
        "dhw_current_temp": "27.0",
        "dhw_target_temp": dhw,
        "flame_status": flame,
        "error": {"status": "0", "lock": "0", "code": "0"},
        "unit": unit,
    }


def seconds(clock):
    h, m, s = (int(x) for x in clock.split(":"))
    return h * 3600 + m * 60 + s


async def replay(make_coordinator, monkeypatch, reads):
    """Run one coordinator cycle per read; return the boiler data after each."""
    responses = [
        FakeResponse("", status=500) if data == HTTP_500 else {"status": True, "message": data}
        for _, data in reads
    ]
    co = make_coordinator(
        {
            "Boilers/data": responses,
            "Thermostats/data": THERMOSTAT_OK,
            "modulation_ratio": MODULATION_OK,
        }
    )
    now = [0.0]
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: now[0])
    shown = []
    for clock, _ in reads:
        now[0] = float(seconds(clock))
        co.data = await co._async_update_data()
        data = co.data[WIFI_BOX]["boiler"]
        shown.append((clock, tuple(data.get(key) for key in FIELDS)))
    return co, shown


async def test_replay_of_the_30_11_log(make_coordinator, monkeypatch):
    reads = [
        ("00:29:12", boiler("1.6", "30.0", "5.5")),
        ("00:39:12", boiler("1.6", "29.0", "0.0")),  # outdoor only
        ("00:44:13", boiler("1.6", "29.0", "5.5")),
        ("00:49:13", boiler("0.0", "0.0", "0.0")),
        ("00:54:29", HTTP_500),
        ("01:09:28", boiler("1.6", "34.0", "5.5")),
        ("12:41:20", boiler("1.5", "27.0", "7.5")),
        ("12:46:21", HTTP_500),
        ("12:51:20", boiler("0.0", "0.0", "0.0", flame="1")),
        ("12:56:36", HTTP_500),
        ("13:01:37", boiler("0.0", "24.0", "0.0")),  # flow valid
        ("13:06:52", boiler("1.5", "24.0", "7.9")),
        ("16:02:27", boiler("1.6", "36.0", "7.9")),
        ("16:07:28", HTTP_500),
        ("16:12:27", boiler("0.0", "0.0", "0.0", dhw="0")),
        ("16:17:34", boiler("0.0", "0.0", "0.0")),
        ("16:22:51", HTTP_500),
        ("16:27:50", boiler("1.6", "31.0", "7.5")),
        ("18:28:12", boiler("1.6", "35.0", "6.3")),
        ("18:33:12", boiler("0.0", "37.0", "0.0", flame="1")),  # flow valid
        ("18:38:24", boiler("1.6", "33.0", "6.3")),
    ]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown == [
        ("00:29:12", ("1.6", "30.0", "5.5", "38")),
        ("00:39:12", ("1.6", "29.0", "5.5", "38")),
        ("00:44:13", ("1.6", "29.0", "5.5", "38")),
        ("00:49:13", ("1.6", "29.0", "5.5", "38")),
        ("00:54:29", ("1.6", "29.0", "5.5", "38")),
        ("01:09:28", ("1.6", "34.0", "5.5", "38")),
        ("12:41:20", ("1.5", "27.0", "7.5", "38")),
        ("12:46:21", ("1.5", "27.0", "7.5", "38")),
        ("12:51:20", ("1.5", "27.0", "7.5", "38")),
        ("12:56:36", ("1.5", "27.0", "7.5", "38")),
        ("13:01:37", ("1.5", "24.0", "7.5", "38")),
        ("13:06:52", ("1.5", "24.0", "7.9", "38")),
        ("16:02:27", ("1.6", "36.0", "7.9", "38")),
        ("16:07:28", ("1.6", "36.0", "7.9", "38")),
        ("16:12:27", ("1.6", "36.0", "7.9", "38")),
        ("16:17:34", ("1.6", "36.0", "7.9", "38")),
        ("16:22:51", ("1.6", "36.0", "7.9", "38")),
        ("16:27:50", ("1.6", "31.0", "7.5", "38")),
        ("18:28:12", ("1.6", "35.0", "6.3", "38")),
        ("18:33:12", ("1.6", "37.0", "6.3", "38")),
        ("18:38:24", ("1.6", "33.0", "6.3", "38")),
    ]


async def test_outdoor_zero_after_35_minutes_of_http_500(make_coordinator, monkeypatch):
    """06:30 case: last valid outdoor 35 min before, valid pressure in the read."""
    reads = [
        ("05:55:34", boiler("1.3", "32.0", "5.5")),
        ("06:00:34", HTTP_500),
        ("06:05:34", HTTP_500),
        ("06:10:34", HTTP_500),
        ("06:15:34", HTTP_500),
        ("06:20:34", HTTP_500),
        ("06:25:34", HTTP_500),
        ("06:30:34", boiler("1.3", "30.0", "0.0")),
        ("06:35:35", boiler("1.3", "30.0", "5.1")),
    ]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown[-2] == ("06:30:34", ("1.3", "30.0", "5.5", "38"))
    assert shown[-1] == ("06:35:35", ("1.3", "30.0", "5.1", "38"))


@pytest.mark.parametrize(
    ("before", "expected"),
    [("1.5", "1.5"), ("0.4", "0.0"), ("0.5", "0.0"), ("0.6", "0.6")],
)
async def test_pressure_zero_only_after_a_gradual_drop(make_coordinator, monkeypatch, before, expected):
    reads = [("10:00:00", boiler(before, "30.0", "5.5")), ("10:05:00", boiler("0.0", "30.0", "5.5"))]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown[-1][1][0] == expected


async def test_without_history_placeholders_are_unknown(make_coordinator, monkeypatch):
    reads = [
        ("10:00:00", boiler("0.0", "0.0", "0.0", dhw="0")),
        ("10:05:00", boiler("1.5", "30.0", "5.5")),
    ]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown == [
        ("10:00:00", (None, None, None, None)),
        ("10:05:00", ("1.5", "30.0", "5.5", "38")),
    ]


@pytest.mark.parametrize(
    ("before", "elapsed", "expected"),
    [
        ("0.4", "00:05:00", "0.0"),  # real 0 °C, gradual
        ("5.5", "03:00:00", "0.0"),  # last valid value too old
        ("5.5", "02:59:59", "5.5"),  # jump inside the window
        ("2.0", "00:05:00", "2.0"),  # jump of exactly OUTDOOR_JUMP
        ("1.9", "00:05:00", "0.0"),
    ],
)
async def test_outdoor_zero_with_valid_pressure(make_coordinator, monkeypatch, before, elapsed, expected):
    reads = [("00:00:00", boiler("1.5", "30.0", before)), (elapsed, boiler("1.5", "30.0", "0.0"))]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown[-1][1][2] == expected


async def test_outdoor_old_value_for_up_to_3_hours(make_coordinator, monkeypatch):
    """A discarded 0.0 is not the last valid value: 2.5 is kept until 3 h."""
    reads = [("00:00:00", boiler("1.5", "30.0", "2.5"))]
    reads += [(f"0{h}:{m:02d}:00", boiler("1.5", "30.0", "0.0")) for h in range(3) for m in range(5, 60, 5)]
    reads += [("02:59:59", boiler("1.5", "30.0", "0.0")), ("03:00:00", boiler("1.5", "30.0", "0.0"))]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    outdoor = [value[2] for _, value in shown]
    assert outdoor[:-1] == ["2.5"] * (len(reads) - 1)
    assert outdoor[-1] == "0.0"


async def test_flow_zero_is_always_discarded(make_coordinator, monkeypatch):
    reads = [("10:00:00", boiler("1.5", "0.0", "5.5")), ("10:05:00", boiler("1.5", "31.0", "5.5"))]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert [value[1] for _, value in shown] == [None, "31.0"]


@pytest.mark.parametrize(
    ("dhw", "expected"),
    [("0", "38"), ("61", "38"), ("29", "38"), ("30", "30"), ("60", "60")],
)
async def test_dhw_set_point_outside_the_app_limits(make_coordinator, monkeypatch, dhw, expected):
    reads = [("10:00:00", boiler("1.5", "30.0", "5.5")), ("10:05:00", boiler("1.5", "30.0", "5.5", dhw=dhw))]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown[-1][1][3] == expected


@pytest.mark.parametrize("dhw", ["100", "140", "86"])
async def test_dhw_set_point_in_fahrenheit_passes_unchanged(make_coordinator, monkeypatch, dhw):
    """The DHW limits are in Celsius: with unit "1" the value is not checked."""
    reads = [
        ("10:00:00", boiler("1.5", "30.0", "5.5", unit="1")),
        ("10:05:00", boiler("1.5", "30.0", "5.5", dhw=dhw, unit="1")),
    ]
    _, shown = await replay(make_coordinator, monkeypatch, reads)
    assert shown[-1][1][3] == dhw


async def test_modulation_zero_is_still_valid(make_coordinator, monkeypatch):
    co, _ = await replay(make_coordinator, monkeypatch, [("10:00:00", boiler("0.0", "0.0", "0.0"))])
    assert co.data[WIFI_BOX]["modulation"] == "0.0"


async def test_normal_data_is_unchanged(make_coordinator, monkeypatch):
    data = boiler("1.5", "30.0", "5.5")
    co, _ = await replay(make_coordinator, monkeypatch, [("10:00:00", data)])
    assert co.data[WIFI_BOX]["boiler"] == data


async def test_debug_log_masks_the_wifi_box(make_coordinator, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="custom_components.besmart_thermostat")
    await replay(make_coordinator, monkeypatch, [("10:00:00", boiler("0.0", "0.0", "0.0"))])
    assert "ignored system_pressure, heating_current_temp, outdoor_probe_temp" in caplog.text
    assert WIFI_BOX not in caplog.text


# ------------------------------------------------------------- entities


async def _setup(hass, cloud, reads):
    cloud.set_route("Boilers/data", [{"status": True, "message": data} for data in reads])
    entry = v2_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_entities_after_a_restart_without_history(hass, cloud):
    entry = await _setup(
        hass, cloud, [boiler("0.0", "0.0", "0.0", dhw="0"), boiler("1.5", "30.0", "5.5")]
    )
    assert hass.states.get("sensor.casa_boiler_system_pressure").state == "unknown"
    assert hass.states.get("sensor.casa_boiler_water_temperature").state == "unknown"
    assert hass.states.get("sensor.casa_outdoor_temperature").state == "unknown"
    heater = hass.states.get("water_heater.casa_water_heater").attributes
    assert heater["temperature"] is None
    assert heater["system_pressure"] is None
    assert heater["outdoor_temperature"] is None

    await _refresh(hass, entry)
    assert hass.states.get("sensor.casa_boiler_system_pressure").state == "1.5"
    heater = hass.states.get("water_heater.casa_water_heater").attributes
    assert heater["temperature"] == 38
    assert heater["system_pressure"] == 1.5
    assert heater["outdoor_temperature"] == 5.5


async def test_entities_keep_the_last_valid_value(hass, cloud):
    entry = await _setup(
        hass, cloud, [boiler("1.6", "36.0", "7.9"), boiler("0.0", "0.0", "0.0", dhw="0")]
    )
    await _refresh(hass, entry)
    assert hass.states.get("sensor.casa_boiler_system_pressure").state == "1.6"
    assert hass.states.get("sensor.casa_boiler_water_temperature").state == "36.0"
    assert hass.states.get("sensor.casa_outdoor_temperature").state == "7.9"
    assert hass.states.get("water_heater.casa_water_heater").attributes["temperature"] == 38
