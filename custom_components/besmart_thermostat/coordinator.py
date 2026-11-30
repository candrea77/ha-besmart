"""DataUpdateCoordinator for the BeSMART integration.

A single coordinator per config entry fetches, once per cycle, the boiler data
and every thermostat's data for all WiFi boxes. All entities (climate,
water_heater, sensor) then read from ``coordinator.data`` instead of polling the
cloud API independently.

PATCH 0.5:
- The topology (interface devices) now lives on the coordinator itself instead
  of being stored as a custom attribute on ConfigEntry (which Home Assistant is
  deprecating / blocking).
- Boiler + thermostat requests for each wifi box are fetched concurrently with
  asyncio.gather to shorten the update cycle.

PATCH 0.7:
- Boilers/modulation_ratio is polled with the boiler data (boxes with a boiler
  only). It is optional: a failure yields None for that cycle (no fallback to
  the previous value, since modulation changes quickly) and never fails the
  update on its own.
- Technical data is NOT polled: the single-value technical endpoints are read
  on demand (button entity) via async_read_technical() and kept in
  ``self.technical``.
- async_manual_refresh() backs the "Refresh now" button: one refresh at a time
  and presses within MANUAL_REFRESH_COOLDOWN seconds are ignored.

PATCH 0.10 (candrea77/ha-besmart#10): boiler link state per wifi box, from
``boiler.online`` (lowercase key inside the ``boiler`` object) of the
thermostat reads; ``Boilers/data`` has no such key and the top-level
``Online`` of a thermostat read is the thermostat's own state. Offline is
confirmed only after BOILER_OFFLINE_CONFIRM seconds of consecutive offline
cycles (see boiler_link()).

data layout:
    {
        <wifi_box_id>: {
            "boiler": { ... } | None,
            "modulation": "<raw value>" | None,   # PATCH 0.7
            "thermostats": { <room_id>: { ... }, ... },
        },
        ...
    }
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from enum import StrEnum
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    DHW_TEMP_MAX,
    DHW_TEMP_MIN,
    BesmartClient,
    BesmartSettingsError,
    BesmartValidationError,
    mask_id,
    parse_value,
    valid_climatic_curve,
    valid_heating_set_points,
    valid_max_heating_set_point,
    valid_min_heating_set_point,
    valid_sensor_influence,
)
from .const import (
    DOMAIN,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# PATCH 0.7 (b5): thermostat set points that a partial cloud read reports
# as 0 (together, often, with cmd_stand_status "1"). A 0 / invalid value is
# replaced by the last valid one of that thermostat.
THERMOSTAT_SETPOINT_FIELDS = (
    "comfort_temp",
    "economy_temp",
    "frost_temp",
    "min_heating_set_point",
    "max_heating_set_point",
    "climatic_curve",
)
# 0 is a legitimate value for this one: treated as stale only when the read
# is already partial and cmd_stand_status is "1".
THERMOSTAT_SENSOR_INFLUENCE = "sensor_influence"

# PATCH 0.7: minimum seconds between two accepted "Refresh now" presses.
MANUAL_REFRESH_COOLDOWN = 10
# PATCH 0.7: minimum seconds between two accepted "Read technical data"
# presses (each one sends up to 14 requests).
TECHNICAL_READ_COOLDOWN = 30

# PATCH 0.8: read-back of the thermostat settings after a write: extra reads
# when the value differs and the cloud is not synchronising the command.
SETTINGS_VERIFY_RETRIES = 2
SETTINGS_VERIFY_DELAY = 3

# PATCH 0.10: seconds of consecutive offline reads before the boiler is
# considered offline (cloud refresh ~3 min + margin), independent of the
# polling interval and of "Refresh now".
BOILER_OFFLINE_CONFIRM = 240

# PATCH 0.10.2 (candrea77/ha-besmart#20): Boilers/data sometimes answers with
# placeholder zeros instead of the boiler values. A pressure of 0.0 is real
# only after a gradual drop (last valid value at most this many bar).
BOILER_PRESSURE_LEAK_MAX = 0.5
# An outdoor 0.0 is a placeholder when the last valid outdoor temperature,
# read less than OUTDOOR_JUMP_WINDOW seconds before, differs by at least
# OUTDOOR_JUMP degrees.
OUTDOOR_JUMP = 2.0
OUTDOOR_JUMP_WINDOW = 3 * 3600

type BesmartData = dict[str, dict]


class BoilerLink(StrEnum):
    """PATCH 0.10: boiler reachability as reported by the cloud."""

    ONLINE = "online"
    OFFLINE = "offline"
    UNKNOWN = "unknown"  # no read contains boiler.online


def _read_link(data) -> BoilerLink:
    """Link of one thermostat read: boiler.online (exact lowercase key)."""
    # Never the top-level "Online" of the thermostat read: that is the
    # thermostat's own state, not the boiler's.
    boiler = data.get("boiler") if isinstance(data, dict) else None
    if not isinstance(boiler, dict) or "online" not in boiler:
        return BoilerLink.UNKNOWN
    return BoilerLink.ONLINE if str(boiler["online"]).strip() == "1" else BoilerLink.OFFLINE


def _box_link(reads) -> BoilerLink:
    """Raw link of a wifi box: online if any read says "1", offline if some
    read has the key and none says "1", unknown otherwise."""
    links = {_read_link(data) for data in reads}
    if BoilerLink.ONLINE in links:
        return BoilerLink.ONLINE
    if BoilerLink.OFFLINE in links:
        return BoilerLink.OFFLINE
    return BoilerLink.UNKNOWN


def _same_setting(read, sent) -> bool:
    """PATCH 0.8: "45.0" read back equals "45" sent."""
    read_value, sent_value = parse_value(read), parse_value(sent)
    return (
        read_value is not None
        and sent_value is not None
        and abs(read_value - sent_value) < 1e-6
    )


def _resolve_interval(entry: ConfigEntry) -> timedelta:
    """Read scan_interval from options, clamped to the allowed range."""
    try:
        value = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
    except (TypeError, ValueError):
        value = DEFAULT_SCAN_INTERVAL
    value = max(MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, value))
    return timedelta(seconds=value)


class BesmartDataUpdateCoordinator(DataUpdateCoordinator[BesmartData]):
    """Coordinate a single round of cloud calls for the whole entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: BesmartClient,
        interface_devices: list,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        # PATCH 0.5: topology owned by the coordinator (see module docstring).
        self.interface_devices = interface_devices
        # PATCH 0.7: on-demand technical data per wifi box:
        # {wifi_box: {"values": {endpoint: raw}, "modulation": raw,
        #             "unsupported": [...], "last_read": datetime}}.
        self.technical: dict[str, dict] = {}
        self._technical_locks: dict[str, asyncio.Lock] = {}
        self._last_technical_read: dict[str, float] = {}
        # PATCH 0.7 (b5): last valid set points per (wifi_box, room_id).
        self._last_valid_setpoints: dict[tuple[str, str], dict] = {}
        # PATCH 0.8: one lock per (wifi_box, room_id) for settings writes.
        self._settings_locks: dict[tuple[str, str], asyncio.Lock] = {}
        # PATCH 0.8.1: values chosen in the number entities and not yet
        # confirmed by the polled data, per (wifi_box, room_id, field): the
        # dynamic min/max limits of the other set point follow them.
        self.pending_settings: dict[tuple[str, str, str], float] = {}
        # PATCH 0.7: "Refresh now" button state.
        self._manual_refresh_lock = asyncio.Lock()
        self._last_manual_refresh: float | None = None
        # PATCH 0.10: per wifi box, raw link of the last cycle with fresh
        # thermostat reads, confirmed link and start of the offline streak
        # (monotonic). In memory only: after a restart nothing is confirmed.
        self._boiler_raw: dict[str, BoilerLink] = {}
        self._boiler_link: dict[str, BoilerLink] = {}
        self._offline_since: dict[str, float] = {}
        # PATCH 0.10.2: last valid boiler value per wifi box and cloud field,
        # as (raw value, parsed value, monotonic time). In memory only.
        self._last_valid_boiler: dict[str, dict[str, tuple]] = {}
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=_resolve_interval(entry),
        )

    async def _async_update_data(self) -> BesmartData:
        """Fetch boiler + thermostat data for all WiFi boxes in one cycle."""
        # Pre-flight login so auth failures surface as ConfigEntryAuthFailed
        # (-> reauth) instead of being swallowed as None by the resource methods.
        try:
            await self.client.ensure_login()
        except ConfigEntryAuthFailed:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            # PATCH 0.7: BesmartError messages are already redacted; never
            # chain the original exception (HA may show its text).
            raise UpdateFailed(f"Login failed: {self.client._redact(str(ex))}") from None

        previous: BesmartData = self.data or {}
        result: BesmartData = {}
        # PATCH 0.10.1: did any core read (boiler, thermostat) succeed?
        core_ok = False

        for device in self.interface_devices:
            wifi_box = device.wifi_box
            prev_box = previous.get(wifi_box, {})

            room_ids = [
                t.get("id") for t in device.thermostats if t.get("id") is not None
            ]

            # PATCH 0.7: modulation only for boxes that have a boiler.
            has_boiler = device.boiler is not None

            # PATCH 0.5: fetch boiler + all thermostats of this box concurrently.
            responses = await asyncio.gather(
                self.client.boiler(wifi_box),
                *[self.client.thermostat(wifi_box, rid) for rid in room_ids],
                *([self.client.boiler_modulation(wifi_box)] if has_boiler else []),
                return_exceptions=True,
            )

            # ConfigEntryAuthFailed must always propagate (-> reauth flow).
            for resp in responses:
                if isinstance(resp, ConfigEntryAuthFailed):
                    raise resp

            boiler = responses[0]
            if isinstance(boiler, dict):
                core_ok = True
                boiler = self._sanitize_boiler(wifi_box, boiler)
            if isinstance(boiler, Exception) or boiler is None:
                # Transient error: keep the previous snapshot (no flapping).
                boiler = prev_box.get("boiler")

            thermostats: dict[str, dict] = {}
            fresh: list[dict] = []
            for room_id, data in zip(room_ids, responses[1 : 1 + len(room_ids)]):
                if isinstance(data, Exception) or data is None:
                    data = prev_box.get("thermostats", {}).get(room_id)
                elif isinstance(data, dict):
                    data = self._sanitize_thermostat(wifi_box, room_id, data)
                    fresh.append(data)
                if data is not None:
                    thermostats[room_id] = data
            # PATCH 0.10: only fresh reads count (a failed read reuses the
            # previous data: it neither confirms nor clears offline).
            if fresh:
                core_ok = True
                self._update_boiler_link(wifi_box, _box_link(fresh))

            # PATCH 0.7: optional; failure -> None (unknown), no stale value.
            modulation = None
            if has_boiler:
                modulation = responses[-1]
                if isinstance(modulation, Exception):
                    _LOGGER.debug("modulation read failed: %s", type(modulation).__name__)
                    modulation = None

            result[wifi_box] = {
                "boiler": boiler,
                "modulation": modulation,
                "thermostats": thermostats,
            }

        # PATCH 0.10.1: a transient error no longer resets the login (see
        # BesmartClient._read). Safety net: if no core read succeeded in this
        # cycle, log in again at the next one, whatever the error was.
        if not core_ok:
            _LOGGER.debug("no core read succeeded: logging in again next cycle")
            self.client.reset_login()

        # If nothing at all came back (and we have no previous data to fall back
        # on), mark the update as failed so entities go unavailable.
        # PATCH 0.7: "modulation" deliberately does not count here.
        has_any = any(
            box.get("boiler") is not None or box.get("thermostats")
            for box in result.values()
        )
        if not has_any:
            raise UpdateFailed("No data returned from BeSMART cloud")

        return result

    def _sanitize_boiler(self, wifi_box: str, data: dict) -> dict:
        """PATCH 0.10.2 (candrea77/ha-besmart#20): drop placeholder zeros.

        The cloud sometimes answers HTTP 200 with system pressure, flow and
        outdoor temperature at 0.0 (and once the DHW set point at "0") while
        the boiler works normally. Such a value is replaced by the last valid
        one of the field, or by None (unknown) without history:
        - pressure 0.0, unless the last valid pressure was at most
          BOILER_PRESSURE_LEAK_MAX (a real, gradual loss);
        - flow temperature 0.0;
        - outdoor 0.0 with the pressure at 0.0 in the same read, or after a
          jump of at least OUTDOOR_JUMP from the last valid outdoor value read
          less than OUTDOOR_JUMP_WINDOW s before (a discarded 0.0 does not
          become the last valid value);
        - DHW set point outside DHW_TEMP_MIN..DHW_TEMP_MAX, only in Celsius
          (unit "0", the water heater shows Fahrenheit otherwise): with other
          units the value passes unchanged.
        Exception to "0.0 is a valid 0" (modulation is not affected).
        """
        now = monotonic()
        last = self._last_valid_boiler.setdefault(wifi_box, {})
        values = {
            key: parse_value(data.get(key))
            for key in (
                "system_pressure",
                "heating_current_temp",
                "outdoor_probe_temp",
                "dhw_target_temp",
            )
        }

        def placeholder(key: str, value: float) -> bool:
            previous = last.get(key)
            if key == "system_pressure":
                return value == 0 and (
                    previous is None or previous[1] > BOILER_PRESSURE_LEAK_MAX
                )
            if key == "heating_current_temp":
                return value == 0
            if key == "outdoor_probe_temp":
                return value == 0 and (
                    values["system_pressure"] == 0
                    or (
                        previous is not None
                        and now - previous[2] < OUTDOOR_JUMP_WINDOW
                        and abs(previous[1] - value) >= OUTDOOR_JUMP
                    )
                )
            # dhw_target_temp: the limits are in Celsius.
            return str(data.get("unit", "0")) == "0" and not (
                DHW_TEMP_MIN <= value <= DHW_TEMP_MAX
            )

        clean = dict(data)
        ignored = []
        for key, value in values.items():
            if value is None:
                continue  # missing or invalid: handled by the entities
            if placeholder(key, value):
                previous = last.get(key)
                clean[key] = previous[0] if previous else None
                ignored.append(key)
            else:
                last[key] = (data[key], value, now)
        if ignored:
            _LOGGER.debug(
                "placeholder boiler data for %s: ignored %s (last valid value kept)",
                self.client.mask_wifi_box(wifi_box),
                ", ".join(ignored),
            )
        return clean

    def _sanitize_thermostat(self, wifi_box: str, room_id: str, data: dict) -> dict:
        """PATCH 0.7 (b5): keep the last valid set points on partial reads.

        The cloud sometimes answers with comfort/economy/frost temperatures,
        min/max heating set point and climatic curve all at 0 while the
        current/target temperatures are valid. A 0, invalid or out-of-range
        value of those fields (limits of the official app, see api.py) is
        replaced by the last valid one (or dropped if there is none yet). cmd_stand_status "1" is only an extra hint: it never
        marks a read as partial on its own.
        """
        last = self._last_valid_setpoints.setdefault((wifi_box, room_id), {})
        # PATCH 0.7 (b6): besides 0, values outside the official app's
        # limits are not valid either (min/max set point, climatic curve,
        # sensor influence; min must not exceed max).
        validators = {
            "min_heating_set_point": valid_min_heating_set_point,
            "max_heating_set_point": valid_max_heating_set_point,
            "climatic_curve": valid_climatic_curve,
        }
        invalid = [
            field
            for field in THERMOSTAT_SETPOINT_FIELDS
            if field in data
            and not (validators.get(field, parse_value))(data[field])
        ]
        set_min, set_max = "min_heating_set_point", "max_heating_set_point"
        if (
            set_min in data and set_max in data
            and set_min not in invalid and set_max not in invalid
            and not valid_heating_set_points(data[set_min], data[set_max])
        ):
            invalid += [set_min, set_max]
        stand_by = str(data.get("cmd_stand_status", "")).strip() == "1"
        influence = data.get(THERMOSTAT_SENSOR_INFLUENCE)
        if THERMOSTAT_SENSOR_INFLUENCE in data and (
            not valid_sensor_influence(influence)
            or (invalid and stand_by and not parse_value(influence))
        ):
            invalid.append(THERMOSTAT_SENSOR_INFLUENCE)

        for field in (*THERMOSTAT_SETPOINT_FIELDS, THERMOSTAT_SENSOR_INFLUENCE):
            if field in data and field not in invalid:
                last[field] = data[field]

        if not invalid:
            return data

        data = dict(data)
        for field in invalid:
            if field in last:
                data[field] = last[field]
            else:
                data.pop(field)
        _LOGGER.debug(
            "partial thermostat data for %s (cmd_stand_status=%s): "
            "kept last valid %s",
            mask_id(room_id),
            data.get("cmd_stand_status"),
            ", ".join(invalid),
        )
        return data

    # --- Convenience accessors used by entities -----------------------------

    def thermostat_data(self, wifi_box: str, room_id: str) -> dict | None:
        """Return the latest data dict for a thermostat, or None."""
        return (self.data or {}).get(wifi_box, {}).get("thermostats", {}).get(room_id)

    def boiler_data(self, wifi_box: str) -> dict | None:
        """Return the latest boiler data dict for a wifi box, or None."""
        return (self.data or {}).get(wifi_box, {}).get("boiler")

    def _update_boiler_link(self, wifi_box: str, raw: BoilerLink) -> None:
        """PATCH 0.10: confirm offline after BOILER_OFFLINE_CONFIRM seconds.

        Online and unknown apply at once (unknown also ends an offline
        streak); offline only when it is still reported in a cycle at least
        BOILER_OFFLINE_CONFIRM seconds after the first offline cycle.
        """
        self._boiler_raw[wifi_box] = raw
        previous = self._boiler_link.get(wifi_box, BoilerLink.UNKNOWN)
        if raw is BoilerLink.OFFLINE:
            now = monotonic()
            since = self._offline_since.setdefault(wifi_box, now)
            confirmed = BoilerLink.OFFLINE if now - since >= BOILER_OFFLINE_CONFIRM else previous
        else:
            self._offline_since.pop(wifi_box, None)
            confirmed = raw
        self._boiler_link[wifi_box] = confirmed
        if confirmed is not previous:
            _LOGGER.debug(
                "boiler of %s: %s -> %s",
                self.client.mask_wifi_box(wifi_box),
                previous,
                confirmed,
            )

    def boiler_link(self, wifi_box: str, room_id: str | None = None) -> BoilerLink:
        """PATCH 0.10: boiler reachability (replaces boiler_online()).

        Without room_id: the wifi box state confirmed by _update_boiler_link()
        (boiler entities, climatic curve chart). With room_id: that
        thermostat's latest read, immediately, with the Wifi_boxes/data read
        done at setup as fallback (thermostat settings, PATCH 0.8: like the
        official app, writable only when "1").
        """
        if room_id is None:
            return self._boiler_link.get(wifi_box, BoilerLink.UNKNOWN)
        boiler = (self.thermostat_data(wifi_box, room_id) or {}).get("boiler")
        if not isinstance(boiler, dict):
            boiler = next(
                (d.boiler for d in self.interface_devices if d.wifi_box == wifi_box), None
            )
        return _read_link({"boiler": boiler})

    def boiler_link_raw(self, wifi_box: str) -> BoilerLink:
        """PATCH 0.10: link of the last cycle with fresh reads, unconfirmed."""
        return self._boiler_raw.get(wifi_box, BoilerLink.UNKNOWN)

    def boiler_entity_available(self, wifi_box: str, key: str) -> bool:
        """PATCH 0.10: the single availability rule of the boiler entities.

        False only while the boiler is confirmed offline; a missing
        boiler.online changes nothing. ``key`` (cloud field of the entity)
        is unused for now: 0.11.0 (candrea77/ha-besmart#11) may keep an
        entity available when the local OpenTherm gateway has a valid value
        for it.
        """
        return self.boiler_link(wifi_box) is not BoilerLink.OFFLINE

    def boiler_link_diagnostics(self) -> dict[str, dict]:
        """PATCH 0.10: raw/confirmed link per wifi box, for diagnostics."""
        now = monotonic()
        return {
            box: {
                "raw": self.boiler_link_raw(box).value,
                "confirmed": self.boiler_link(box).value,
                "offline_seconds": (
                    round(now - self._offline_since[box]) if box in self._offline_since else None
                ),
            }
            for box in (d.wifi_box for d in self.interface_devices)
        }

    async def async_set_thermostat_settings(
        self, wifi_box: str, room_id: str, room_name: str, changes: dict
    ) -> None:
        """PATCH 0.8: write thermostat settings, then verify them.

        One write at a time per thermostat. Invalid values raise
        ServiceValidationError, cloud problems HomeAssistantError (fixed,
        translated messages; cloud exceptions are never chained).
        """
        placeholders = {"room": str(room_name)}
        lock = self._settings_locks.setdefault((wifi_box, room_id), asyncio.Lock())
        async with lock:
            season = (self.thermostat_data(wifi_box, room_id) or {}).get("season")
            try:
                written = await self.client.writeThermostatSettings(
                    wifi_box, room_id, changes, season=season
                )
            except BesmartValidationError as ex:
                if ex.translation_key is None:
                    raise ServiceValidationError(str(ex)) from None
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key=ex.translation_key,
                    translation_placeholders={**placeholders, **ex.placeholders},
                ) from None
            except BesmartSettingsError as ex:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=ex.translation_key,
                    translation_placeholders=placeholders,
                ) from None
            await self._verify_thermostat_settings(wifi_box, room_id, written, placeholders)

    async def _verify_thermostat_settings(
        self, wifi_box: str, room_id: str, expected: dict, placeholders: dict
    ) -> None:
        """PATCH 0.8: read the settings back and compare the written fields.

        Equal -> ok. Different while cmd_stand_status is "1" -> the cloud is
        still synchronising the command: no error, the value updates in the
        next cycles. Different otherwise -> up to SETTINGS_VERIFY_RETRIES
        more reads, SETTINGS_VERIFY_DELAY s apart, then HomeAssistantError.
        A season the read does not report is not checked.
        """
        mismatched: dict = {}
        for attempt in range(1 + SETTINGS_VERIFY_RETRIES):
            if attempt:
                await asyncio.sleep(SETTINGS_VERIFY_DELAY)
            settings = await self.client.thermostatSettings(wifi_box, room_id)
            if not isinstance(settings, dict):
                mismatched = {field: None for field in expected}
                continue
            mismatched = {
                field: settings.get(field)
                for field, value in expected.items()
                if not (field == "season" and "season" not in settings)
                and not _same_setting(settings.get(field), value)
            }
            if not mismatched:
                return
            if str(settings.get("cmd_stand_status", "")).strip() == "1":
                _LOGGER.debug(
                    "settings of thermostat %s being synchronised by the cloud: %s",
                    mask_id(room_id),
                    self.client._redact_payload({"sent": expected, "read": mismatched}),
                )
                return
        _LOGGER.debug(
            "settings of thermostat %s not confirmed by the cloud: %s",
            mask_id(room_id),
            self.client._redact_payload({"sent": expected, "read": mismatched}),
        )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="settings_not_confirmed",
            translation_placeholders=placeholders,
        )

    def modulation(self, wifi_box: str):
        """PATCH 0.7: return the latest raw modulation value, or None."""
        return (self.data or {}).get(wifi_box, {}).get("modulation")

    def technical_data(self, wifi_box: str) -> dict | None:
        """PATCH 0.7: return the last on-demand technical reading, or None."""
        return self.technical.get(wifi_box)

    async def async_read_technical(self, wifi_box: str) -> None:
        """PATCH 0.7: read the technical endpoints once (button press).

        Endpoints that fail are stored as missing (None attributes). Raises
        HomeAssistantError (shown in the UI) only when none answered, keeping
        the previous reading untouched. A per-box lock collapses repeated
        presses and presses within TECHNICAL_READ_COOLDOWN seconds are
        ignored. The modulation is taken from the polled data, not re-read.
        """
        lock = self._technical_locks.setdefault(wifi_box, asyncio.Lock())
        now = monotonic()
        last = self._last_technical_read.get(wifi_box)
        if lock.locked() or (last is not None and now - last < TECHNICAL_READ_COOLDOWN):
            _LOGGER.debug("technical data read ignored (in progress or pressed too soon)")
            return
        self._last_technical_read[wifi_box] = now
        async with lock:
            try:
                values = await self.client.boiler_technical(wifi_box)
            except ConfigEntryAuthFailed:
                raise
            except Exception:  # pylint: disable=broad-except
                # PATCH 0.7: fixed message, original exception not chained.
                raise HomeAssistantError(
                    "Could not read technical data from the BeSMART cloud"
                ) from None
            if not values:
                raise HomeAssistantError(
                    "Could not read technical data from the BeSMART cloud"
                )
            self.technical[wifi_box] = {
                "values": values,
                "modulation": self.modulation(wifi_box),
                "unsupported": sorted(self.client.unsupported_endpoints),
                "last_read": dt_util.utcnow(),
            }
        self.async_update_listeners()

    async def async_manual_refresh(self) -> None:
        """PATCH 0.7: immediate refresh of all polled data ("Refresh now").

        Ignored while a manual refresh is running or within
        MANUAL_REFRESH_COOLDOWN seconds of the last accepted press. On failure
        raises HomeAssistantError; entities behave as after a failed poll.
        """
        now = monotonic()
        if self._manual_refresh_lock.locked() or (
            self._last_manual_refresh is not None
            and now - self._last_manual_refresh < MANUAL_REFRESH_COOLDOWN
        ):
            _LOGGER.debug("manual refresh ignored (in progress or pressed too soon)")
            return
        self._last_manual_refresh = now
        async with self._manual_refresh_lock:
            await self.async_refresh()
        if not self.last_update_success:
            raise HomeAssistantError(
                f"BeSMART refresh failed: {self.last_exception or 'no data from the cloud'}"
            )
