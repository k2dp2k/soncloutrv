"""Climate platform for SonTRV (SONOFF TRVZB on single-room floor heating).

Version 2 architecture
----------------------
* The heavy lifting (trend, prediction, PI, learning) lives in
  ``controller.py`` and is shared by all circuits of a room and heating type.
* This entity is the actuator/IO layer: it reads the room sensor, keeps the
  TRV in a defined state (mode, external temperature, valve opening and the
  complementary closing degree), handles windows, failures and the valve
  exercise, and exposes everything as attributes.

Robustness rules applied throughout:
* never block the event loop / platform setup (no sleeps during setup),
* never let a failed service call break the control loop,
* write to the TRV only when something actually changes, but re-send
  periodically and whenever the TRV reports something different,
* if the room sensor is gone, fall back to the TRV's own sensor (offset
  corrected) and finally to the learned steady-state demand.
"""
from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timedelta
import logging
import os
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_NAME,
    PRECISION_TENTHS,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from . import runtime
from .const import (
    ATTR_AVG_VALVE_POSITION,
    ATTR_CONTROL_MODE,
    ATTR_EXTERNAL_TEMP,
    ATTR_LAST_VALVE_UPDATE,
    ATTR_PID_D,
    ATTR_PID_I,
    ATTR_PID_INTEGRAL,
    ATTR_PID_P,
    ATTR_TEMP_TREND,
    ATTR_TEMPERATURE_DIFFERENCE,
    ATTR_TIME_CONTROL,
    ATTR_TRV_BATTERY,
    ATTR_TRV_INTERNAL_TEMP,
    ATTR_VALVE_ADJUSTMENTS,
    ATTR_VALVE_POSITION,
    ASSIST_OFF_BELOW,
    ASSIST_ON_BELOW,
    CONF_ADAPTIVE_FF,
    CONF_CONTROL_MODE,
    CONF_HEATER_ROLE,
    CONF_HEATING_TYPE,
    CONF_HYSTERESIS,
    CONF_KA,
    CONF_KD,
    CONF_KI,
    CONF_KP,
    CONF_MAX_TEMP,
    CONF_MAX_VALVE_POSITION,
    CONF_MIN_TEMP,
    CONF_MIN_VALVE_UPDATE_INTERVAL,
    CONF_OUTSIDE_TEMP_SENSOR,
    CONF_PREDICTION_HORIZON,
    CONF_PROPORTIONAL_GAIN,
    CONF_PWM_PERIOD,
    CONF_ROOM_ID,
    CONF_ROOM_LOG_FILE,
    CONF_ROOM_LOGGING_ENABLED,
    CONF_ROOM_POWER_SHARE,
    CONF_SENSOR_TIMEOUT,
    CONF_TARGET_TEMP,
    CONF_TEMP_SENSOR,
    CONF_VALVE_ENTITY,
    CONF_VALVE_MIN_OPENING,
    CONF_VALVE_OPENING_STEP,
    CONF_WEATHER_ENTITY,
    CONF_WINDOW_DROP_THRESHOLD,
    CONF_WINDOW_MAX_FREEZE,
    CONF_WINDOW_OPEN_DELAY,
    CONF_WINDOW_SENSOR_SCOPE,
    CONF_WINDOW_SENSORS,
    CONF_WINDOW_STABLE_BAND,
    CONTROL_MODE_BINARY,
    CONTROL_MODE_PID,
    CONTROL_MODE_PROPORTIONAL,
    CONTROL_MODE_PWM,
    DEFAULT_ADAPTIVE_FF,
    DEFAULT_CONTROL_MODE,
    DEFAULT_HEATER_ROLE,
    DEFAULT_HYSTERESIS,
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    DEFAULT_ROOM_LOG_FILE,
    DEFAULT_ROOM_LOGGING_ENABLED,
    DEFAULT_ROOM_POWER_SHARE,
    DEFAULT_SENSOR_TIMEOUT,
    DEFAULT_TARGET_TEMP,
    DEFAULT_VALVE_MIN_OPENING,
    DEFAULT_WINDOW_DROP_THRESHOLD,
    DEFAULT_WINDOW_MAX_FREEZE,
    DEFAULT_WINDOW_OPEN_DELAY,
    DEFAULT_WINDOW_STABLE_BAND,
    DOMAIN,
    EXT_TEMP_REFRESH_INTERVAL,
    EXT_TEMP_REFRESH_INTERVAL_BOSCH,
    BOSCH_SETPOINT_CLOSED,
    BOSCH_SETPOINT_OPEN,
    TRV_DRIVER_BOSCH,
    TRV_DRIVER_SONOFF,
    HEATER_ROLE_ASSIST,
    HEATER_ROLE_AUTO,
    HEATER_ROLE_PRIMARY,
    HEATING_TYPE_FLOOR,
    HEATING_TYPE_RADIATOR,
    VALVE_OPENING_STEPS,
    VALVE_REFRESH_INTERVAL,
    VALVE_WRITE_DEADBAND,
    VERSION,
    WINDOW_SCOPE_ALL,
    WINDOW_SCOPE_LOCAL,
)
from .controller import (
    ControllerResult,
    ControllerSettings,
    RoomController,
    demand_to_opening,
    get_profile,
    pwm_on_seconds,
)

_LOGGER = logging.getLogger(__name__)

CONTROL_MODES = [
    CONTROL_MODE_PID,
    CONTROL_MODE_PWM,
    CONTROL_MODE_BINARY,
    CONTROL_MODE_PROPORTIONAL,
]
HEATING_TYPES = [HEATING_TYPE_FLOOR, HEATING_TYPE_RADIATOR]

# Window detection by temperature drop
WINDOW_DROP_WINDOW = 300  # seconds to look back
# After a window closed (floor heating): the air recovers from the warm
# screed by itself within 20-60 min (real data: 2 K in ~30 min). The valve is
# held at its pre-window opening and nothing is learned until the air is back
# within RECOVERY_BAND of the pre-window temperature, the recovery stalls
# (slower than RECOVERY_STALL_SLOPE after RECOVERY_STALL_AFTER) or
# RECOVERY_MAX has passed.
RECOVERY_MAX = 3600
RECOVERY_BAND = 0.3  # K
RECOVERY_STALL_AFTER = 1200
RECOVERY_STALL_SLOPE = 0.3  # K/h
# Minimum distance between two controller runs of one room.
MIN_COMPUTE_SPACING = 60
# Exercise timing
EXERCISE_HOLD = 300
# A room sensor that has not reported for longer than the sensor timeout is
# still trusted as long as the TRV's own (offset corrected) sensor agrees
# within this tolerance: sensors that only report on change stay silent in a
# stable room, which is not a failure.
STALE_SENSOR_TOLERANCE = 1.0  # K
# ... but not forever: the TRV sensor can be an echo of the value SonTRV
# writes to it (TRVZB external_temperature_input, Bosch remote_temperature),
# so a dead room sensor (empty battery, v2.7.0 bathroom: 3 days at 22.7 C)
# looks "plausible" indefinitely. After this many sensor timeouts without a
# single report the sensor counts as failed: the controller holds the learned
# demand, an assist heater stays off, and a notification is raised.
SENSOR_DEAD_FACTOR = 3
SENSOR_DEAD_MIN = 12 * 3600  # never earlier than this (short timeouts)
# An assist heater (towel radiator) only bridges short dips. Continuously on
# for longer than this means the controller works on a wrong temperature:
# switch off and lock out for ASSIST_LOCKOUT.
ASSIST_MAX_ON = 3 * 3600
ASSIST_LOCKOUT = 3600
# Absence (service set_away): default set-back and how early the heating starts
# before the announced return. Measured on 30.12.2026: 0.26 K/h for a small
# step; simulated 0.35 K/h for a large one, plus the dead time of the screed.
AWAY_TEMPERATURE = 18.0  # °C
PREHEAT_RATE = 0.3  # K/h
PREHEAT_DEAD_TIME = 3600  # s
PREHEAT_MAX = 24 * 3600  # s
# While an assist heater runs, and this long afterwards, the slope of the room
# does not describe the floor loop (room model).
ASSIST_AFTERGLOW = 3600  # s
# The TRV's own sensor is only usable as a fallback / plausibility reference
# while its offset to the room sensor is stable. A head that sits on the
# return pipe (Bosch on a towel radiator) or inside the ClouSet box next to
# the supply pipe follows the water temperature, not the room; its offset
# then jumps by several K whenever the valve opens.
TRV_SENSOR_MAX_DEVIATION = 0.6  # K (mean absolute deviation of the offset)
# Room CSV log: rotate when the file grows beyond this size.
ROOM_LOG_MAX_BYTES = 20 * 1024 * 1024


def _to_float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _state_float(state: State | None) -> float | None:
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, None, ""):
        return None
    return _to_float(state.state)


def _now_ts() -> float:
    return dt_util.utcnow().timestamp()


def _reported_ts(state: State) -> float:
    """Timestamp of the last report of a state (also without a value change)."""
    reported = getattr(state, "last_reported", None) or state.last_updated
    return reported.timestamp()


def _valve_step_to_percent(step: Any) -> int:
    """Convert the stored valve step ("*", "1".."5" or a legacy int) to %."""
    if isinstance(step, (int, float)) and not isinstance(step, bool):
        return int(max(0, min(100, step)))
    return VALVE_OPENING_STEPS.get(str(step), VALVE_OPENING_STEPS["2"])


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the SonTRV climate platform."""
    climate_entity = SonClouTRVClimate(hass, config_entry)

    entry_data = hass.data[DOMAIN].setdefault(config_entry.entry_id, {})
    entry_data.setdefault("entities", []).append(climate_entity)
    entry_data["climate"] = climate_entity

    async_add_entities([climate_entity])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service("calibrate_valve", {}, "async_calibrate_valve")
    platform.async_register_entity_service("reset_learning", {}, "async_reset_learning")
    platform.async_register_entity_service("exercise_valve", {}, "async_trigger_valve_exercise")
    platform.async_register_entity_service(
        "set_away",
        {
            vol.Optional("temperature", default=AWAY_TEMPERATURE): vol.Coerce(float),
            vol.Optional("until"): cv.datetime,
        },
        "async_set_away",
    )
    platform.async_register_entity_service("clear_away", {}, "async_clear_away")


if hasattr(ClimateEntity, "native_current_temperature"):

    class _NativeTemperatures:
        """HA 2026.12 or newer: ClimateEntity reads the native_* names itself."""

else:

    class _NativeTemperatures:
        """Older HA: serve the native_* values under the former names.

        HA 2026.12 deprecates current_temperature, target_temperature and
        temperature_unit of climate entities (removed in 2027.11).
        """

        @property
        def temperature_unit(self) -> str:
            return self._attr_native_temperature_unit

        @property
        def current_temperature(self) -> float | None:
            return self._attr_native_current_temperature

        @property
        def target_temperature(self) -> float | None:
            return self._attr_native_target_temperature


class SonClouTRVClimate(_NativeTemperatures, ClimateEntity, RestoreEntity):
    """SonTRV thermostat."""

    _attr_should_poll = False
    _attr_precision = PRECISION_TENTHS
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.PRESET_MODE
    )
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_preset_modes = ["*", "1", "2", "3", "4", "5"]
    # Forecast curves are for the dashboard only - keep them out of the
    # recorder database (the climate state is written very often).
    _unrecorded_attributes = frozenset({"model_forecast", "model_confidence"})

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the entity."""
        self.hass = hass
        self._entry = entry
        self._entry_id = entry.entry_id
        conf = {**entry.data, **entry.options}

        self._attr_name = conf[CONF_NAME]
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}"
        # Marker used by the other platforms to find this entity.
        self._entity_id_base = f"{DOMAIN}_{entry.entry_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"SonTRV {conf[CONF_NAME]}",
            manufacturer="k2dp2k",
            model="Smart Thermostat Control",
            sw_version=VERSION,
            configuration_url="https://github.com/k2dp2k/soncloutrv",
        )

        # --- wiring (structural, a change reloads the entry) ---------------
        self._valve_entity: str = conf[CONF_VALVE_ENTITY]
        self._temp_sensor: str = conf[CONF_TEMP_SENSOR]
        self._outside_temp_sensor: str | None = conf.get(CONF_OUTSIDE_TEMP_SENSOR) or conf.get(
            CONF_WEATHER_ENTITY
        )
        self._room_id: str | None = conf.get(CONF_ROOM_ID)
        self._room_key: str = self._room_id or self._temp_sensor
        raw_sensors = conf.get(CONF_WINDOW_SENSORS) or []
        self._window_sensors: list[str] = (
            list(raw_sensors) if isinstance(raw_sensors, (list, tuple)) else [raw_sensors]
        )
        self._window_sensor_scope: str = conf.get(CONF_WINDOW_SENSOR_SCOPE, WINDOW_SCOPE_LOCAL)

        base = self._valve_entity.split(".", 1)[1]
        self._device_id = base
        self._sensor_select_entity = f"select.{base}_temperature_sensor_select"
        self._temp_input_entity = f"number.{base}_external_temperature_input"
        self._valve_opening_entity = f"number.{base}_valve_opening_degree"
        self._valve_closing_entity = f"number.{base}_valve_closing_degree"
        self._calibration_entity = f"select.{base}_valve_calibration"
        # Bosch Radiator Thermostat II (BTH-RA / RBSH-TRV0-ZB-EU)
        self._pi_demand_entity = f"number.{base}_pi_heating_demand"
        self._remote_temp_entity = f"number.{base}_remote_temperature"
        self._adapt_button_entity = f"button.{base}_valve_adapt_process"
        self._operating_mode_entity = f"select.{base}_operating_mode"
        # SONOFF TRVZB: its own open-window detection would close the valve
        # behind our back; windows are handled here.
        self._open_window_switch_entity = f"switch.{base}_open_window"
        self._last_settings_check_ts: float | None = None
        self._driver: str | None = None
        self._local_temp_entity: str | None = None  # resolved in async_added_to_hass
        self._mqtt_topic_base = f"zigbee2mqtt/{base}/set"

        self._attr_min_temp = float(conf.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP))
        self._attr_max_temp = float(conf.get(CONF_MAX_TEMP, DEFAULT_MAX_TEMP))
        self._attr_native_target_temperature = float(conf.get(CONF_TARGET_TEMP, DEFAULT_TARGET_TEMP))
        self._configured_target = self._attr_native_target_temperature
        # Absence: target to return to and (optional) time of the return
        self._away_return_target: float | None = None
        self._away_until: float | None = None
        self._attr_hvac_mode = HVACMode.HEAT
        self._attr_native_current_temperature: float | None = None

        # --- live settings (filled by _load_settings) ----------------------
        self._heating_type = HEATING_TYPE_FLOOR
        self._control_mode = DEFAULT_CONTROL_MODE
        self._kp = self._ki = self._kd = self._ka = 0.0
        self._hysteresis = DEFAULT_HYSTERESIS
        self._min_valve_update_interval = 900
        self._horizon_s = 2700.0
        self._max_valve_position = 40
        self._current_valve_step = "2"
        self._valve_min_opening = DEFAULT_VALVE_MIN_OPENING
        self._room_power_share = DEFAULT_ROOM_POWER_SHARE
        self._sensor_timeout_s = DEFAULT_SENSOR_TIMEOUT * 60
        self._adaptive_ff = DEFAULT_ADAPTIVE_FF
        self._heater_role = DEFAULT_HEATER_ROLE
        self._pwm_period_s = 3600
        self._window_drop_threshold = DEFAULT_WINDOW_DROP_THRESHOLD
        self._window_stable_band = DEFAULT_WINDOW_STABLE_BAND
        self._window_max_freeze = DEFAULT_WINDOW_MAX_FREEZE
        self._window_open_delay = DEFAULT_WINDOW_OPEN_DELAY
        self._room_logging_enabled = DEFAULT_ROOM_LOGGING_ENABLED
        self._room_log_path = hass.config.path(DEFAULT_ROOM_LOG_FILE)
        self._load_settings()

        # --- runtime state -------------------------------------------------
        self._controller: RoomController | None = None
        self._last_result: ControllerResult | None = None
        self._demand = 0.0
        self._valve_position = 0  # commanded opening
        self._last_written: int | None = None
        self._last_valve_update = None  # datetime of last write
        self._last_write_ts: float | None = None
        self._valve_mismatch_count = 0
        self._valve_write_errors = 0
        self._reported_opening: float | None = None
        self._valve_adjustments_count = 0
        self._valve_position_history: list[int] = []
        self._active = False
        self._is_exercising = False
        self._exercise_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._next_run_unsub: CALLBACK_TYPE | None = None
        self._next_update_time = None
        self._pwm_period_start: float | None = None
        self._pwm_on_s = 0.0
        self._pwm_unsub: CALLBACK_TYPE | None = None
        self._remove_listeners: list[CALLBACK_TYPE] = []
        self._started = False
        self._removed = False
        self._temp_source = "sensor"
        self._sensor_stale = False
        self._sensor_failed = False
        self._sensor_notified = False
        self._assist_on_since: float | None = None
        self._assist_lockout_until: float | None = None
        self._local_offset: float | None = None
        self._local_offset_dev: float | None = None  # mean |offset - mean offset|
        self._valve_resend_count = 0
        self._last_ext_sync_value: float | None = None
        self._last_ext_sync_ts: float | None = None
        self._last_select_try_ts: float | None = None
        self._outside_temperature: float | None = None
        self._trv_internal_temp: float | None = None
        self._trv_battery: float | None = None
        self._temp_history: list[float] = []
        self._temp_time_history: list[float] = []

        # Window state
        self._window_freeze_active = False
        self._window_freeze_start = None
        self._window_by_sensor = False
        self._window_min_temp: float | None = None
        self._pre_window_valve_opening: int | None = None
        self._window_check_unsub: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @callback
    def _load_settings(self) -> None:
        """(Re-)read all live settings from data + options."""
        conf = {**self._entry.data, **self._entry.options}

        heating_type = conf.get(CONF_HEATING_TYPE, HEATING_TYPE_FLOOR)
        self._heating_type = heating_type if heating_type in HEATING_TYPES else HEATING_TYPE_FLOOR
        profile = get_profile(self._heating_type)

        mode = conf.get(CONF_CONTROL_MODE, DEFAULT_CONTROL_MODE)
        self._control_mode = mode if mode in CONTROL_MODES else DEFAULT_CONTROL_MODE

        legacy_p = conf.get(CONF_PROPORTIONAL_GAIN)
        self._kp = max(0.0, _to_float(conf.get(CONF_KP, legacy_p), profile.kp) or 0.0)
        self._ki = max(0.0, _to_float(conf.get(CONF_KI), profile.ki) or 0.0)
        self._kd = max(0.0, _to_float(conf.get(CONF_KD), 0.0) or 0.0)
        self._ka = max(0.0, _to_float(conf.get(CONF_KA), 0.0) or 0.0)
        self._hysteresis = max(0.05, _to_float(conf.get(CONF_HYSTERESIS), DEFAULT_HYSTERESIS))

        interval_min = _to_float(conf.get(CONF_MIN_VALVE_UPDATE_INTERVAL))
        interval_s = interval_min * 60 if interval_min else profile.interval_s
        self._min_valve_update_interval = int(max(60, min(3600, interval_s)))

        horizon_min = _to_float(conf.get(CONF_PREDICTION_HORIZON))
        self._horizon_s = horizon_min * 60 if horizon_min is not None else profile.horizon_s
        self._horizon_s = max(0.0, min(4 * 3600.0, self._horizon_s))

        step = conf.get(CONF_VALVE_OPENING_STEP, conf.get(CONF_MAX_VALVE_POSITION, "2"))
        self._max_valve_position = _valve_step_to_percent(step)
        self._current_valve_step = (
            str(step) if str(step) in VALVE_OPENING_STEPS else self._step_for_percent(self._max_valve_position)
        )
        self._attr_preset_mode = self._current_valve_step

        self._valve_min_opening = int(
            max(0, min(50, _to_float(conf.get(CONF_VALVE_MIN_OPENING), DEFAULT_VALVE_MIN_OPENING)))
        )
        self._room_power_share = max(
            0.0, min(2.0, _to_float(conf.get(CONF_ROOM_POWER_SHARE), DEFAULT_ROOM_POWER_SHARE))
        )
        self._sensor_timeout_s = max(
            600.0, (_to_float(conf.get(CONF_SENSOR_TIMEOUT), DEFAULT_SENSOR_TIMEOUT) or 0) * 60
        )
        self._adaptive_ff = bool(conf.get(CONF_ADAPTIVE_FF, DEFAULT_ADAPTIVE_FF))
        role = conf.get(CONF_HEATER_ROLE, DEFAULT_HEATER_ROLE)
        self._heater_role = role if role in (HEATER_ROLE_AUTO, HEATER_ROLE_PRIMARY, HEATER_ROLE_ASSIST) else DEFAULT_HEATER_ROLE
        pwm_min = _to_float(conf.get(CONF_PWM_PERIOD))
        self._pwm_period_s = int(pwm_min * 60) if pwm_min else profile.pwm_period_s
        self._pwm_period_s = max(600, min(4 * 3600, self._pwm_period_s))

        self._window_drop_threshold = _to_float(
            conf.get(CONF_WINDOW_DROP_THRESHOLD), DEFAULT_WINDOW_DROP_THRESHOLD
        )
        self._window_stable_band = _to_float(
            conf.get(CONF_WINDOW_STABLE_BAND), DEFAULT_WINDOW_STABLE_BAND
        )
        self._window_max_freeze = int(
            _to_float(conf.get(CONF_WINDOW_MAX_FREEZE), DEFAULT_WINDOW_MAX_FREEZE)
        )
        self._window_open_delay = int(
            max(0, min(1800, _to_float(conf.get(CONF_WINDOW_OPEN_DELAY), DEFAULT_WINDOW_OPEN_DELAY)))
        )
        self._room_logging_enabled = bool(
            conf.get(CONF_ROOM_LOGGING_ENABLED, DEFAULT_ROOM_LOGGING_ENABLED)
        )
        self._room_log_path = self.hass.config.path(
            conf.get(CONF_ROOM_LOG_FILE) or DEFAULT_ROOM_LOG_FILE
        )

    def _controller_settings(self) -> ControllerSettings:
        return ControllerSettings(
            heating_type=self._heating_type,
            kp=self._kp,
            ki=self._ki,
            kd=self._kd,
            ka=self._ka,
            horizon_s=self._horizon_s,
            hysteresis=self._hysteresis,
            adaptive_ff=self._adaptive_ff,
        )

    @staticmethod
    def _step_for_percent(percent: int) -> str:
        for step, value in VALVE_OPENING_STEPS.items():
            if value == percent:
                return step
        return "2"

    @callback
    def async_options_updated(self) -> None:
        """Apply non-structural option changes live."""
        self._load_settings()
        # A target temperature entered in the options dialog is applied like a
        # set_temperature call (the thermostat card / automations still win
        # afterwards, so the restored value is not overwritten on reload).
        conf = {**self._entry.data, **self._entry.options}
        configured = _to_float(conf.get(CONF_TARGET_TEMP))
        if configured is not None and configured != self._configured_target:
            self._configured_target = configured
            self._end_away()
            self._attr_native_target_temperature = min(
                self._attr_max_temp, max(self._attr_min_temp, configured)
            )
        if self._controller is not None:
            self._controller = runtime.get_controller(
                self.hass, self._room_key, self._controller_settings()
            )
        self._warn_on_room_settings_mismatch()
        self._request_control("options")

    @callback
    def async_update_setting(self, key: str, value: Any) -> None:
        """Set a single live setting (called by number/select entities)."""
        # The number/select entities persist the value in the options; the
        # options update listener re-reads everything. Apply immediately too.
        self._load_settings()
        overrides = {
            CONF_KP: "_kp",
            CONF_KI: "_ki",
            CONF_KD: "_kd",
            CONF_KA: "_ka",
            CONF_HYSTERESIS: "_hysteresis",
            CONF_ROOM_POWER_SHARE: "_room_power_share",
        }
        if key in overrides:
            setattr(self, overrides[key], float(value))
        if self._controller is not None:
            self._controller.apply_settings(self._controller_settings())
        self._warn_on_room_settings_mismatch()
        self._update_extra_attributes()
        self.async_write_ha_state()

    @callback
    def _persist_options(self, **changes: Any) -> None:
        """Persist values into the config entry options (no reload)."""
        options = {**self._entry.options, **changes}
        if options != dict(self._entry.options):
            self.hass.config_entries.async_update_entry(self._entry, options=options)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_added_to_hass(self) -> None:
        """Run when the entity is added."""
        await super().async_added_to_hass()

        self._controller = runtime.get_controller(
            self.hass, self._room_key, self._controller_settings()
        )
        runtime.register_climate(self.hass, self._room_key, self)
        self._resolve_local_temp_entity()

        if (last_state := await self.async_get_last_state()) is not None:
            if last_state.state in (HVACMode.HEAT, HVACMode.OFF):
                self._attr_hvac_mode = HVACMode(last_state.state)
            restored_target = _to_float(last_state.attributes.get(ATTR_TEMPERATURE))
            restored_configured = _to_float(last_state.attributes.get("configured_target_temperature"))
            if restored_configured is not None and restored_configured != self._configured_target:
                # The target in the options changed while the entity was not
                # running (options dialog + reload): the new option wins.
                pass
            elif restored_target is not None:
                self._attr_native_target_temperature = min(
                    self._attr_max_temp, max(self._attr_min_temp, restored_target)
                )
                self._restore_away(last_state)
            offset = _to_float(last_state.attributes.get("sensor_fallback_offset"))
            if offset is not None and abs(offset) < 5:
                self._local_offset = offset
                deviation = _to_float(last_state.attributes.get("sensor_fallback_deviation"))
                if deviation is not None and 0 <= deviation < 20:
                    self._local_offset_dev = deviation

        # Prime the trend with the current values so the first run has data.
        self._ingest_room_temperature(self.hass.states.get(self._temp_sensor))
        if self._outside_temp_sensor:
            self._ingest_outside_temperature(self.hass.states.get(self._outside_temp_sensor))
        self._read_trv_attributes(self.hass.states.get(self._valve_entity))

        self._remove_listeners.append(
            async_track_state_change_event(
                self.hass, [self._temp_sensor], self._async_sensor_changed
            )
        )
        if self._outside_temp_sensor:
            self._remove_listeners.append(
                async_track_state_change_event(
                    self.hass, [self._outside_temp_sensor], self._async_outside_sensor_changed
                )
            )
        trv_entities = [self._valve_entity, self._valve_opening_entity, self._pi_demand_entity]
        self._remove_listeners.append(
            async_track_state_change_event(self.hass, trv_entities, self._async_trv_changed)
        )
        if self._window_sensors:
            self._remove_listeners.append(
                async_track_state_change_event(
                    self.hass, self._window_sensors, self._async_window_sensor_changed
                )
            )

        self._update_extra_attributes()

        # Start the control loop once HA is up; stagger the circuits so the
        # valves of all rooms do not move at the same moment (they share one
        # supply and influence each other hydraulically).
        stagger = 20 + (sum(ord(c) for c in self._entry_id) % 90)

        @callback
        def _start(_hass: HomeAssistant) -> None:
            self._started = True
            # A window that was already open before the (re)start never
            # produces a state change event - check the sensors now.
            if self._any_window_open():
                self.hass.async_create_task(self._async_evaluate_windows())
            self._schedule_next(stagger)

        self.async_on_remove(async_at_started(self.hass, _start))

    async def async_will_remove_from_hass(self) -> None:
        """Clean up."""
        self._removed = True
        self._cancel_next()
        self._cancel_pwm()
        self._cancel_window_check()
        if self._exercise_task is not None:
            self._exercise_task.cancel()
            self._exercise_task = None
        for remove in self._remove_listeners:
            remove()
        self._remove_listeners.clear()
        runtime.unregister_climate(self.hass, self._room_key, self)
        runtime.schedule_save(self.hass)

    @callback
    def _resolve_local_temp_entity(self) -> None:
        """Find the TRV's own temperature sensor (fallback source)."""
        registry = er.async_get(self.hass)
        valve_entry = registry.async_get(self._valve_entity)
        if valve_entry and valve_entry.device_id:
            for entry in er.async_entries_for_device(registry, valve_entry.device_id):
                if entry.domain == "sensor" and entry.entity_id.endswith("local_temperature"):
                    self._local_temp_entity = entry.entity_id
                    return
        candidate = f"sensor.{self._device_id}_local_temperature"
        if self.hass.states.get(candidate) is not None:
            self._local_temp_entity = candidate

    @property
    def trv_driver(self) -> str:
        """TRV type, detected from the Zigbee2MQTT entities of the device."""
        if self._driver is None:
            registry = er.async_get(self.hass)
            if (
                self.hass.states.get(self._valve_opening_entity) is not None
                or registry.async_get(self._valve_opening_entity) is not None
            ):
                self._driver = TRV_DRIVER_SONOFF
            elif (
                self.hass.states.get(self._pi_demand_entity) is not None
                or registry.async_get(self._pi_demand_entity) is not None
            ):
                self._driver = TRV_DRIVER_BOSCH
            else:
                # Unknown yet (Z2M still starting) - behave like a TRVZB but
                # detect again next time.
                return TRV_DRIVER_SONOFF
        return self._driver

    @property
    def _valve_report_entity(self) -> str:
        return self._pi_demand_entity if self.trv_driver == TRV_DRIVER_BOSCH else self._valve_opening_entity

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------
    @callback
    def _cancel_next(self) -> None:
        if self._next_run_unsub is not None:
            self._next_run_unsub()
            self._next_run_unsub = None

    @callback
    def _schedule_next(self, delay: float | None = None) -> None:
        self._cancel_next()
        if delay is None:
            delay = self._min_valve_update_interval
        self._next_update_time = dt_util.now() + timedelta(seconds=delay)

        @callback
        def _run(_now) -> None:
            self._next_run_unsub = None
            self.hass.async_create_task(self._async_control("interval"))

        self._next_run_unsub = async_call_later(self.hass, delay, _run)

    @callback
    def _request_control(self, reason: str, *, force_write: bool = False) -> None:
        """Run the control loop soon (event driven)."""
        if not self._started or self._removed:
            return
        self.hass.async_create_task(self._async_control(reason, force_write=force_write))

    # ------------------------------------------------------------------
    # Input handling
    # ------------------------------------------------------------------
    @callback
    def _ingest_room_temperature(self, state: State | None) -> None:
        value = _state_float(state)
        if value is None or state is None:
            return
        if not -30.0 < value < 60.0:
            _LOGGER.debug("%s: ignoring implausible temperature %s", self.name, value)
            return
        ts = _reported_ts(state)
        self._attr_native_current_temperature = value
        self._temp_source = "sensor"
        if self._controller is not None:
            self._controller.add_temperature(ts, value)
        self._temp_history.append(value)
        self._temp_time_history.append(ts)
        if len(self._temp_history) > 30:
            self._temp_history.pop(0)
            self._temp_time_history.pop(0)
        if self._window_freeze_active:
            if self._window_min_temp is None or value < self._window_min_temp:
                self._window_min_temp = value
        # Learn the offset between room sensor and TRV sensor for the fallback.
        local = _state_float(self.hass.states.get(self._local_temp_entity)) if self._local_temp_entity else None
        if local is not None:
            offset = value - local
            if self._local_offset is None:
                self._local_offset = offset
                self._local_offset_dev = 0.0
            else:
                deviation = abs(offset - self._local_offset)
                dev = self._local_offset_dev if self._local_offset_dev is not None else 0.0
                self._local_offset_dev = dev + 0.05 * (deviation - dev)
                self._local_offset += 0.05 * (offset - self._local_offset)

    @callback
    def _ingest_outside_temperature(self, state: State | None) -> None:
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if state.domain == "weather":
            value = _to_float(state.attributes.get("temperature"))
            if value is None:
                value = _to_float(state.attributes.get("current_temperature"))
        else:
            value = _to_float(state.state)
        if value is None or not -50.0 < value < 60.0:
            return
        self._outside_temperature = value
        if self._controller is not None:
            self._controller.add_outside_temperature(_reported_ts(state), value)

    async def _async_outside_sensor_changed(self, event: Event) -> None:
        self._ingest_outside_temperature(event.data.get("new_state"))

    async def _async_sensor_changed(self, event: Event) -> None:
        """Room temperature changed: feed the trend, detect windows, sync TRV."""
        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        self._ingest_room_temperature(new_state)

        old_temp = _state_float(old_state)
        new_temp = _state_float(new_state)
        if (
            not self._window_sensors
            and old_temp is not None
            and new_temp is not None
            and self._attr_hvac_mode == HVACMode.HEAT
            and not self._window_freeze_active
        ):
            drop = old_temp - new_temp
            now = _now_ts()
            recent = [
                v for v, ts in zip(self._temp_history, self._temp_time_history)
                if ts >= now - WINDOW_DROP_WINDOW
            ]
            if drop >= self._window_drop_threshold or (
                recent and max(recent) - new_temp >= self._window_drop_threshold
            ):
                _LOGGER.info("%s: sudden temperature drop - assuming open window", self.name)
                await self._async_start_window_freeze(by_sensor=False)

        if new_temp is not None:
            await self._async_sync_external_temperature()
        self._update_extra_attributes()
        self.async_write_ha_state()

    async def _async_trv_changed(self, event: Event) -> None:
        """TRV or its valve number changed."""
        new_state: State | None = event.data.get("new_state")
        old_state: State | None = event.data.get("old_state")
        if new_state is None:
            return
        if new_state.entity_id in (self._valve_opening_entity, self._pi_demand_entity):
            if new_state.entity_id == self._valve_report_entity:
                self._reported_opening = _state_float(new_state)
            return
        self._read_trv_attributes(new_state)
        was_unavailable = old_state is None or old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        if was_unavailable and new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            _LOGGER.info("%s: TRV %s available again - resyncing", self.name, self._valve_entity)
            self._last_ext_sync_ts = None
            self._last_settings_check_ts = None
            self._request_control("trv_available", force_write=True)
        self._update_extra_attributes()
        self.async_write_ha_state()

    @callback
    def _read_trv_attributes(self, state: State | None) -> None:
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        attributes = state.attributes
        for key in ("_battery", "battery"):
            raw = attributes.get(key)
            if raw is None:
                continue
            value = _to_float(str(raw).replace("%", "").strip()) if isinstance(raw, str) else _to_float(raw)
            if value is not None:
                self._trv_battery = value
                break
        if self._local_temp_entity:
            local = _state_float(self.hass.states.get(self._local_temp_entity))
            if local is not None:
                self._trv_internal_temp = local
                return
        for key in ("local_temperature", "current_temperature"):
            value = _to_float(attributes.get(key))
            if value is not None:
                self._trv_internal_temp = value
                break

    # ------------------------------------------------------------------
    # Temperature source (with fallback)
    # ------------------------------------------------------------------
    @property
    def _trv_sensor_trusted(self) -> bool:
        """True if the TRV sensor tracks the room (stable offset)."""
        return (
            self._local_offset is not None
            and self._local_offset_dev is not None
            and self._local_offset_dev <= TRV_SENSOR_MAX_DEVIATION
        )

    def _trv_sensor_temperature(self, now: float) -> float | None:
        """Offset corrected temperature of the TRV's own sensor (fallback)."""
        if not self._local_temp_entity or not self._trv_sensor_trusted:
            return None
        local_state = self.hass.states.get(self._local_temp_entity)
        local = _state_float(local_state)
        if local is None or local_state is None:
            return None
        if now - _reported_ts(local_state) > self._sensor_timeout_s:
            return None
        return local + (self._local_offset or 0.0)

    @property
    def _sensor_dead_after_s(self) -> float:
        return max(SENSOR_DEAD_MIN, SENSOR_DEAD_FACTOR * self._sensor_timeout_s)

    @callback
    def _notify_sensor_failure(self) -> None:
        """Raise / dismiss a notification for a dead room sensor (once)."""
        notification_id = f"{DOMAIN}_sensor_failed_{self._entry_id}"
        if self._sensor_failed and not self._sensor_notified:
            self._sensor_notified = True
            _LOGGER.warning(
                "%s: room sensor %s has not reported for more than %d h - "
                "holding the learned demand until it reports again",
                self.name,
                self._temp_sensor,
                self._sensor_dead_after_s // 3600,
            )
            persistent_notification.async_create(
                self.hass,
                (
                    f"Der Raumsensor `{self._temp_sensor}` von **{self.name}** meldet seit mehr als "
                    f"{self._sensor_dead_after_s // 3600:.0f} Stunden nichts "
                    "(Batterie leer oder Funkverbindung verloren). SonTRV hält solange den gelernten "
                    "Grundbedarf, ein Zusatzheizkörper bleibt aus."
                ),
                title="SonTRV: Raumsensor ausgefallen",
                notification_id=notification_id,
            )
        elif not self._sensor_failed and self._sensor_notified:
            self._sensor_notified = False
            persistent_notification.async_dismiss(self.hass, notification_id)

    def _current_room_temperature(self, now: float) -> tuple[float | None, str]:
        """Return the room temperature to control on and its source.

        Order: room sensor (fresh) -> room sensor (silent but plausible) ->
        TRV sensor with learned offset -> nothing.
        """
        state = self.hass.states.get(self._temp_sensor)
        value = _state_float(state)
        self._sensor_stale = False
        self._sensor_failed = False
        fallback = self._trv_sensor_temperature(now)
        if value is not None and state is not None:
            age = now - _reported_ts(state)
            if age <= self._sensor_timeout_s:
                return value, "sensor"
            # No report for a long time. Many sensors only report on change
            # (0.1 K steps), so a silent sensor in a stable room is normal.
            # Only distrust it when the TRV sensor says the room moved.
            self._sensor_stale = True
            if age > self._sensor_dead_after_s:
                # Dead (battery, lost from the network) while Home Assistant
                # still shows the last value. The TRV sensor may only echo
                # that value back, so do not use it either.
                self._sensor_failed = True
                return None, "none"
            if fallback is None or abs(fallback - value) <= STALE_SENSOR_TOLERANCE:
                return value, "sensor"
        if fallback is not None:
            return fallback, "trv_sensor"
        return None, "none"

    # ------------------------------------------------------------------
    # Control loop
    # ------------------------------------------------------------------
    def _trv_available(self) -> bool:
        state = self.hass.states.get(self._valve_entity)
        return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    async def _async_control(self, reason: str, *, force_write: bool = False) -> None:
        """One control cycle. Never raises."""
        async with self._lock:
            try:
                await self._async_control_locked(reason, force_write)
            except Exception:  # never let the loop die
                _LOGGER.exception("%s: control cycle failed", self.name)
            finally:
                if not self._removed:
                    self._track_applied_demand()
                    self._schedule_next()
                    self._update_extra_attributes()
                    self.async_write_ha_state()

    @callback
    def _track_applied_demand(self) -> None:
        """Tell the learned room model what the valve really did."""
        ctrl = self._controller
        if ctrl is None or self._is_exercising:
            return
        applied = 0.0
        if self._attr_hvac_mode == HVACMode.HEAT and self._max_valve_position > 0:
            applied = 100.0 * min(1.0, self._valve_position / self._max_valve_position)
        ctrl.model.track_input(_now_ts(), applied)

    async def _async_control_locked(self, reason: str, force_write: bool) -> None:
        now = _now_ts()
        if self._is_exercising:
            return
        self._check_away_return(now)

        # ----- OFF -----
        if self._attr_hvac_mode == HVACMode.OFF:
            self._demand = 0.0
            self._assist_on_since = None
            self._cancel_pwm()
            if self._controller is not None and self._room_all_off():
                self._controller.frozen = False
                if not any(
                    c._window_freeze_active for c in runtime.room_climates(self.hass, self._room_key)
                ):
                    self._controller.observe_idle(now)
                    runtime.schedule_save(self.hass)
            await self._async_write_valve(0, force=force_write)
            await self._async_ensure_trv_mode(HVACMode.OFF)
            self._active = False
            return

        await self._async_ensure_trv_mode(HVACMode.HEAT)
        await self._async_ensure_trv_settings(now)

        # ----- temperature -----
        temp, source = self._current_room_temperature(now)
        self._temp_source = source
        self._notify_sensor_failure()
        if source == "trv_sensor" and temp is not None and self._controller is not None:
            self._controller.add_temperature(now, temp)
            self._attr_native_current_temperature = round(temp, 2)
        elif source == "sensor" and temp is not None:
            self._attr_native_current_temperature = temp
            ctrl = self._controller
            if (
                self._sensor_stale
                and ctrl is not None
                and (ctrl.trend.last is None or abs(ctrl.trend.last - temp) > 1e-6)
            ):
                # The trend only gets room sensor values from state events.
                # After a phase on the TRV sensor its last value is the TRV
                # value; a silent room sensor sends no new event, so the
                # controller kept acting on that value for days (v2.7.0
                # bathroom: towel radiator 2.5 days at 100 %). Only for a
                # silent sensor: a fresh one delivers its value with the
                # state event, and an extra sample here could come before it.
                ctrl.add_temperature(max(now, ctrl.trend.last_ts or now), temp)

        # ----- window -----
        if not self._window_freeze_active and self._any_window_open():
            # Missed event (restart, Zigbee hiccup): the sensors are the truth
            # (still honouring the open delay).
            await self._async_evaluate_windows()
        if self._window_freeze_active:
            if self._is_window_freeze_over(now):
                await self._async_end_window_freeze()
            else:
                self._demand = 0.0
                self._assist_on_since = None
                await self._async_write_valve(0, force=force_write)
                self._active = False
                self._log_row(now)
                return
        if self._controller is not None and self._controller.frozen and self._room_mate_frozen():
            # A circuit of the same room is still in a window freeze.
            self._demand = 0.0
            await self._async_write_valve(0, force=force_write)
            self._active = False
            self._log_row(now)
            return
        if self._recovery_active(now):
            opening = min(self._pre_window_valve_opening or 0, self._max_valve_position)
            await self._async_write_valve(opening, force=force_write)
            self._active = opening > 0
            await self._async_sync_external_temperature()
            await self._async_sync_target_temperature()
            self._log_row(now)
            return

        # ----- controller -----
        ctrl = self._controller
        target = self._attr_native_target_temperature
        if ctrl is None or target is None:
            return
        compute_mode = self._control_mode if self._control_mode in (
            CONTROL_MODE_BINARY, CONTROL_MODE_PROPORTIONAL
        ) else CONTROL_MODE_PID
        assist = self.effective_role == HEATER_ROLE_ASSIST
        if assist and source != "none":
            # Two-point on the predicted error, asymmetric around the target:
            # on below target - ASSIST_ON_BELOW, off above target - ASSIST_OFF_BELOW.
            centre = (ASSIST_ON_BELOW + ASSIST_OFF_BELOW) / 2
            # A raised target is the job of the floor loop: the assist heater
            # only joins in when the room lags behind the floor's ramp.
            measured = temp if temp is not None else target
            reference = ctrl.setpoint_reference(
                now, target, measured, get_profile(HEATING_TYPE_FLOOR).setpoint_ramp
            )
            result = ctrl.compute(
                now,
                reference - centre,
                heating_enabled=True,
                mode=CONTROL_MODE_BINARY,
                hysteresis=(ASSIST_ON_BELOW - ASSIST_OFF_BELOW) / 2,
                comfort_target=target,
            )
            result.reason = "assist"
            if (
                result.demand > 0
                and self._assist_on_since is None
                and measured > reference - ASSIST_ON_BELOW
            ):
                # Switch on for a measured deficit only. A single sensor step
                # extrapolated over the horizon looked like one (26.12.2026:
                # on at 0.1 K below the target).
                result.demand = 0.0
            if result.demand > 0:
                if self._assist_lockout_until is not None and now < self._assist_lockout_until:
                    result.demand = 0.0
                    result.reason = "assist_lockout"
                elif self._assist_on_since is None:
                    self._assist_on_since = now
                elif now - self._assist_on_since > ASSIST_MAX_ON:
                    _LOGGER.warning(
                        "%s: assist heater was on for more than %d h without reaching the "
                        "target - switched off for %d min. Check the room temperature sensor.",
                        self.name,
                        ASSIST_MAX_ON // 3600,
                        ASSIST_LOCKOUT // 60,
                    )
                    self._assist_on_since = None
                    self._assist_lockout_until = now + ASSIST_LOCKOUT
                    result.demand = 0.0
                    result.reason = "assist_lockout"
            else:
                self._assist_on_since = None
            if result.demand > 0:
                for other in runtime.room_climates(self.hass, self._room_key):
                    if other._controller is not None and other._controller is not ctrl:
                        other._controller.other_heat_until = now + ASSIST_AFTERGLOW
            self._last_result = result
            self._demand = result.demand
        elif source == "none":
            # No usable temperature: do not learn from a stale trend, hold the
            # learned steady-state demand (integral + weather feed-forward).
            ff = ctrl.feed_forward(target)
            self._demand = 0.0 if assist else max(0.0, min(60.0, ctrl.integral + ff))
            self._assist_on_since = None
            self._temp_source = "hold"
            ctrl.last_time = now
        elif (
            ctrl.last_result is None
            or ctrl.last_time is None
            or now - ctrl.last_time >= MIN_COMPUTE_SPACING
            or reason in ("target", "options", "mode")
        ):
            result = ctrl.compute(now, target, heating_enabled=True, mode=compute_mode)
            runtime.schedule_save(self.hass)
            self._last_result = result
            self._demand = result.demand
        else:
            self._last_result = ctrl.last_result
            self._demand = ctrl.last_result.demand

        # ----- output -----
        if self._control_mode == CONTROL_MODE_PWM:
            await self._async_run_pwm(now, force_write)
            self._log_row(now)
            return

        opening = demand_to_opening(
            self._demand,
            self._max_valve_position,
            share=self._room_power_share,
            min_opening=self._valve_min_opening,
        )
        if self._control_mode == CONTROL_MODE_BINARY or assist:
            opening = self._max_valve_position if self._demand > 0 else 0
        await self._async_write_valve(opening, force=force_write)
        self._active = opening > 0
        await self._async_sync_external_temperature()
        await self._async_sync_target_temperature()
        self._log_row(now)

    @callback
    def _warn_on_room_settings_mismatch(self) -> None:
        """Circuits of one room share one controller: their tuning must match.

        The last circuit that (re)applied its settings wins silently, so
        tell the user when e.g. Kp was changed on trv_wohn but not trv_kuche.
        """
        mine = self._controller_settings()
        for other in runtime.room_climates(self.hass, self._room_key):
            if other is self or other._heating_type != self._heating_type:
                continue
            if other._controller_settings() != mine:
                _LOGGER.warning(
                    "%s and %s share the room controller '%s' but have different tuning "
                    "(Kp/Ki/Kd/Ka, hysteresis, horizon): the values of the circuit changed "
                    "last are used for both. Set them identically on both circuits.",
                    self.name,
                    other.name,
                    self._room_key,
                )
                return

    @property
    def effective_role(self) -> str:
        """primary or assist.

        auto: a radiator in a room that also has a floor loop assists; the
        slow floor carries the base load and learns the demand, the radiator
        only catches fast dips (shower, door) so it does not take over.
        """
        if self._heater_role != HEATER_ROLE_AUTO:
            return self._heater_role
        if self._heating_type != HEATING_TYPE_RADIATOR:
            return HEATER_ROLE_PRIMARY
        for other in runtime.room_climates(self.hass, self._room_key):
            if other is not self and other._heating_type == HEATING_TYPE_FLOOR:
                return HEATER_ROLE_ASSIST
        return HEATER_ROLE_PRIMARY

    @callback
    def _room_all_off(self) -> bool:
        return all(
            c._attr_hvac_mode == HVACMode.OFF for c in runtime.room_climates(self.hass, self._room_key)
        )

    def _room_mate_frozen(self) -> bool:
        """A circuit sharing this controller is still in a window freeze.

        Only circuits with the same controller count: in the bathroom the
        floor loop and the towel radiator share the room but not the
        controller, and the radiator must not keep the floor frozen.
        """
        return any(
            c._window_freeze_active
            for c in runtime.room_climates(self.hass, self._room_key)
            if c is not self and c._controller is self._controller
        )

    @property
    def _recovery_running(self) -> bool:
        ctrl = self._controller
        return bool(ctrl is not None and ctrl.recovery_start is not None)

    def _recovery_active(self, now: float) -> bool:
        """Post-window recovery of a floor circuit (see RECOVERY_*)."""
        ctrl = self._controller
        if ctrl is None or ctrl.recovery_start is None:
            return False
        elapsed = now - ctrl.recovery_start
        temp = self._attr_native_current_temperature
        ref = ctrl.window_ref_temp
        _, slope = ctrl.trend.estimate(now)
        done = (
            elapsed >= RECOVERY_MAX
            or elapsed < 0
            or temp is None
            or ref is None
            or temp >= ref - RECOVERY_BAND
            or (elapsed >= RECOVERY_STALL_AFTER and slope < RECOVERY_STALL_SLOPE)
        )
        if not done:
            return True
        _LOGGER.info("%s: air recovered after the window (%.0f min) - resuming control", self.name, elapsed / 60)
        ctrl.recovery_start = None
        ctrl.window_ref_temp = None
        # Start the trend and the rate limiter from the recovered air: the
        # recovery ramp is not a property of the floor.
        ctrl.reset_transients()
        self._ingest_room_temperature(self.hass.states.get(self._temp_sensor))
        return False

    # ----- PWM ---------------------------------------------------------
    @callback
    def _cancel_pwm(self) -> None:
        if self._pwm_unsub is not None:
            self._pwm_unsub()
            self._pwm_unsub = None

    async def _async_run_pwm(self, now: float, force_write: bool) -> None:
        """Time proportional control: open fully for a share of the period."""
        if self._pwm_period_start is None or now - self._pwm_period_start >= self._pwm_period_s:
            self._pwm_period_start = now
            share_demand = max(0.0, min(100.0, self._demand * self._room_power_share))
            self._pwm_on_s = pwm_on_seconds(share_demand, self._pwm_period_s)
            self._cancel_pwm()
            if 0 < self._pwm_on_s < self._pwm_period_s:
                @callback
                def _pwm_off(_now) -> None:
                    self._pwm_unsub = None
                    self.hass.async_create_task(self._async_pwm_switch_off())

                self._pwm_unsub = async_call_later(self.hass, self._pwm_on_s, _pwm_off)
        elapsed = now - self._pwm_period_start
        opening = self._max_valve_position if elapsed < self._pwm_on_s else 0
        await self._async_write_valve(opening, force=force_write, deadband=0)
        self._active = opening > 0
        await self._async_sync_external_temperature()
        await self._async_sync_target_temperature()

    async def _async_pwm_switch_off(self) -> None:
        async with self._lock:
            if self._control_mode != CONTROL_MODE_PWM or self._is_exercising:
                return
            if self._attr_hvac_mode == HVACMode.HEAT:
                await self._async_write_valve(0, deadband=0)
                self._active = False
            self._update_extra_attributes()
            self.async_write_ha_state()

    # ------------------------------------------------------------------
    # Window handling
    # ------------------------------------------------------------------
    async def _async_window_sensor_changed(self, event: Event) -> None:
        if self._window_sensor_scope == WINDOW_SCOPE_ALL:
            targets = runtime.all_climates(self.hass)
        else:
            targets = runtime.room_climates(self.hass, self._room_key) or [self]
        # Handle all circuits of the room in one go: none of them may run a
        # control cycle while a room mate still believes the window is open
        # (shared controller: wohn + kuche).
        for entity in targets:
            await entity._async_evaluate_windows()

    def _relevant_window_sensors(self) -> list[str]:
        """Own sensors, room mates' sensors and sensors with global scope."""
        ids = list(self._window_sensors)
        for other in runtime.all_climates(self.hass):
            if other is self:
                continue
            if other._room_key == self._room_key or other._window_sensor_scope == WINDOW_SCOPE_ALL:
                ids.extend(e for e in other._window_sensors if e not in ids)
        return ids

    def _window_open_duration(self, now: float) -> float | None:
        """How long the longest open relevant sensor has been open, else None."""
        durations = []
        for entity_id in self._relevant_window_sensors():
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == "on":
                durations.append(max(0.0, now - state.last_changed.timestamp()))
        return max(durations) if durations else None

    def _own_window_open(self) -> bool:
        for entity_id in self._window_sensors:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == "on":
                return True
        return False

    def _any_window_open(self) -> bool:
        """Own sensors, room mates' sensors, or any sensor with global scope."""
        return self._window_open_duration(_now_ts()) is not None

    @callback
    def _cancel_window_check(self) -> None:
        if self._window_check_unsub is not None:
            self._window_check_unsub()
            self._window_check_unsub = None

    async def _async_evaluate_windows(self) -> None:
        """Start / end the window freeze from the sensor states (debounced).

        A window has to be open for ``window_open_delay`` seconds before the
        valve closes; shorter openings (front door, bouncing contacts) are
        ignored. Closing ends the freeze at once.
        """
        if self._removed:
            return
        now = _now_ts()
        duration = self._window_open_duration(now)
        self._cancel_window_check()
        if duration is None:
            if self._window_freeze_active and self._window_by_sensor:
                await self._async_end_window_freeze()
                self._request_control("window_closed")
            return
        if self._window_freeze_active:
            self._window_by_sensor = True
            return
        if duration >= self._window_open_delay:
            await self._async_start_window_freeze(by_sensor=True)
            return

        @callback
        def _check(_now) -> None:
            self._window_check_unsub = None
            self.hass.async_create_task(self._async_evaluate_windows())

        self._window_check_unsub = async_call_later(
            self.hass, self._window_open_delay - duration + 1, _check
        )
        self._update_extra_attributes()
        self.async_write_ha_state()

    async def _async_start_window_freeze(self, *, by_sensor: bool) -> None:
        if not self._window_freeze_active:
            if not self._recovery_running:
                self._pre_window_valve_opening = self._valve_position
            self._window_freeze_active = True
            self._window_by_sensor = by_sensor
            self._window_freeze_start = dt_util.now()
            self._window_min_temp = self._attr_native_current_temperature
            ctrl = self._controller
            if ctrl is not None:
                if ctrl.recovery_start is not None:
                    # Window again during the recovery: keep the original
                    # reference temperature and the opening from before.
                    self._pre_window_valve_opening = (
                        self._pre_window_valve_opening if self._pre_window_valve_opening is not None else 0
                    )
                    ctrl.recovery_start = None
                elif not ctrl.frozen or ctrl.window_ref_temp is None:
                    ctrl.window_ref_temp = self._attr_native_current_temperature
                ctrl.frozen = True
            _LOGGER.info("%s: window open -> valve closed, learning frozen", self.name)
        elif by_sensor:
            self._window_by_sensor = True
        if self._attr_hvac_mode == HVACMode.HEAT and not self._is_exercising:
            await self._async_write_valve(0, deadband=0)
            self._active = False
        self._update_extra_attributes()
        self.async_write_ha_state()

    async def _async_end_window_freeze(self) -> None:
        if not self._window_freeze_active:
            return
        self._window_freeze_active = False
        self._window_by_sensor = False
        self._window_freeze_start = None
        self._window_min_temp = None
        ctrl = self._controller
        if ctrl is not None and not self._room_mate_frozen():
            ctrl.frozen = False
            # The trend saw the window dip - forget it so the prediction does
            # not over-react to the recovery slope.
            ctrl.reset_transients()
            self._ingest_room_temperature(self.hass.states.get(self._temp_sensor))
            if self._heating_type == HEATING_TYPE_FLOOR and ctrl.window_ref_temp is not None:
                # The screed is still warm, only the air cooled: hold the
                # valve until the air has recovered by itself.
                ctrl.recovery_start = _now_ts()
            else:
                ctrl.window_ref_temp = None
        _LOGGER.info("%s: window closed -> resuming control", self.name)

    def _is_window_freeze_over(self, now: float) -> bool:
        if not self._window_freeze_active:
            return True
        if self._window_by_sensor:
            return not self._any_window_open()
        start = self._window_freeze_start
        if start is not None and (dt_util.now() - start).total_seconds() > self._window_max_freeze:
            _LOGGER.info("%s: window freeze exceeded max duration - resuming", self.name)
            return True
        # temperature based: recovered and stable again
        if len(self._temp_history) >= 3 and self._window_min_temp is not None:
            recent = self._temp_history[-3:]
            if (
                max(recent) - min(recent) <= self._window_stable_band
                and recent[-1] >= self._window_min_temp + self._window_stable_band
            ):
                return True
        return False

    # ------------------------------------------------------------------
    # TRV output
    # ------------------------------------------------------------------
    async def _async_call(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        """Call a service, return success, never raise."""
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except Exception as err:
            _LOGGER.warning("%s: %s.%s failed: %s", self.name, domain, service, err)
            return False

    async def _async_set_number(self, entity_id: str, topic_suffix: str, value: float) -> bool:
        if self.hass.states.get(entity_id) is not None:
            return await self._async_call("number", "set_value", {"entity_id": entity_id, "value": value})
        if self.hass.services.has_service("mqtt", "publish"):
            return await self._async_call(
                "mqtt",
                "publish",
                {"topic": f"{self._mqtt_topic_base}/{topic_suffix}", "payload": str(value)},
            )
        return False

    def _valve_reported_mismatch(self) -> bool:
        if self._last_written is None:
            return False
        reported = _state_float(self.hass.states.get(self._valve_report_entity))
        if reported is None:
            return False
        return abs(reported - self._last_written) >= 1

    async def _async_write_valve(self, opening: int, *, force: bool = False, deadband: int | None = None) -> None:
        """Write opening + complementary closing degree if needed."""
        opening = int(max(0, min(100, opening)))
        self._valve_position = opening
        if deadband is None:
            deadband = VALVE_WRITE_DEADBAND
        now = _now_ts()
        last = self._last_written

        mismatch = self._valve_reported_mismatch()
        if mismatch:
            self._valve_mismatch_count += 1
        else:
            self._valve_mismatch_count = 0

        should_write = force or last is None
        if not should_write:
            if (opening == 0) != (last == 0):
                should_write = True
            elif abs(opening - last) >= max(1, deadband):
                should_write = True
            elif self._last_write_ts is None or now - self._last_write_ts >= VALVE_REFRESH_INTERVAL:
                should_write = True
            elif self._valve_mismatch_count >= 2:
                self._valve_resend_count += 1
                if self._valve_resend_count in (5, 50, 500):
                    _LOGGER.warning(
                        "%s: the TRV keeps changing the valve position on its own "
                        "(%s re-sends so far, reports %s%% instead of %s%%). Its internal "
                        "regulation seems to override the commanded position.",
                        self.name,
                        self._valve_resend_count,
                        self._reported_opening,
                        last,
                    )
                else:
                    _LOGGER.info(
                        "%s: TRV reports %s%% but %s%% was commanded - re-sending",
                        self.name,
                        self._reported_opening,
                        last,
                    )
                should_write = True
        if not should_write:
            # keep the commanded value stable for the attributes
            self._valve_position = last if last is not None else opening
            return
        if not self._trv_available():
            _LOGGER.debug("%s: TRV unavailable, postponing valve write", self.name)
            return

        closing = 100 - opening
        if self.trv_driver == TRV_DRIVER_BOSCH:
            # Bosch BTH-RA: the valve position is written directly as PI
            # heating demand. The device only holds it until its own
            # regulation acts again (~15 min), so its set-point follows the
            # commanded position (see _async_sync_target_temperature).
            ok = await self._async_set_number(self._pi_demand_entity, "pi_heating_demand", opening)
            if ok:
                await self._async_sync_target_temperature()
        # Close first when reducing, open first when increasing: the valve
        # never passes through a wider position than intended.
        elif last is not None and opening < last:
            ok = await self._async_set_number(self._valve_closing_entity, "valve_closing_degree", closing)
            ok = await self._async_set_number(self._valve_opening_entity, "valve_opening_degree", opening) and ok
        else:
            ok = await self._async_set_number(self._valve_opening_entity, "valve_opening_degree", opening)
            ok = await self._async_set_number(self._valve_closing_entity, "valve_closing_degree", closing) and ok
        if not ok:
            self._valve_write_errors += 1
            return
        if last != opening:
            self._valve_adjustments_count += 1
            self._valve_position_history.append(opening)
            if len(self._valve_position_history) > 10:
                self._valve_position_history.pop(0)
        self._last_written = opening
        self._last_write_ts = now
        self._last_valve_update = dt_util.now()
        self._valve_mismatch_count = 0
        _LOGGER.debug("%s: valve opening %s%% (closing %s%%)", self.name, opening, closing)

    async def _async_ensure_trv_mode(self, mode: HVACMode) -> None:
        state = self.hass.states.get(self._valve_entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if state.state == mode:
            return
        supported = state.attributes.get("hvac_modes") or []
        if supported and mode not in supported:
            return
        _LOGGER.info("%s: setting TRV %s to %s", self.name, self._valve_entity, mode)
        await self._async_call(
            "climate", "set_hvac_mode", {"entity_id": self._valve_entity, "hvac_mode": mode}
        )

    async def _async_ensure_trv_settings(self, now: float) -> None:
        """Keep device settings that would fight this controller switched off.

        Checked once per hour and whenever the TRV comes back. Only settings
        the TRV exposes are touched, and only when they are wrong.
        """
        if self._last_settings_check_ts is not None and now - self._last_settings_check_ts < 3600:
            return
        if not self._trv_available():
            return
        self._last_settings_check_ts = now
        if self.trv_driver == TRV_DRIVER_BOSCH:
            # "schedule" lets the TRV change its set-point on its own and
            # "pause" is frost protection - both override the heating demand.
            state = self.hass.states.get(self._operating_mode_entity)
            if state is not None and state.state in ("schedule", "pause"):
                _LOGGER.info("%s: Bosch operating mode %s -> manual", self.name, state.state)
                await self._async_call(
                    "select", "select_option", {"entity_id": self._operating_mode_entity, "option": "manual"}
                )
            return
        state = self.hass.states.get(self._open_window_switch_entity)
        if state is not None and state.state == "on":
            _LOGGER.info("%s: switching the TRV's own open-window detection off", self.name)
            await self._async_call("switch", "turn_off", {"entity_id": self._open_window_switch_entity})

    async def _async_sync_external_temperature(self) -> None:
        """Send the room temperature to the TRV (external sensor input)."""
        temp = self._attr_native_current_temperature
        # "hold" (no usable sensor) still re-sends the last known value: the
        # Bosch would otherwise fall back to its own sensor on the return pipe
        # and regulate on the water temperature.
        if temp is None or self._temp_source not in ("sensor", "trv_sensor", "hold"):
            return
        if not self._trv_available():
            return
        value = round(float(temp), 1)
        now = _now_ts()
        bosch = self.trv_driver == TRV_DRIVER_BOSCH
        refresh = EXT_TEMP_REFRESH_INTERVAL_BOSCH if bosch else EXT_TEMP_REFRESH_INTERVAL
        due = (
            self._last_ext_sync_value is None
            or abs(value - self._last_ext_sync_value) >= 0.1
            or self._last_ext_sync_ts is None
            or now - self._last_ext_sync_ts >= refresh
        )
        if not due:
            return
        if bosch:
            # remote_temperature: 0-35 °C, must be refreshed every < 30 min
            clamped = max(0.0, min(35.0, value))
            if await self._async_set_number(self._remote_temp_entity, "remote_temperature", clamped):
                self._last_ext_sync_value = value
                self._last_ext_sync_ts = now
            return
        select_state = self.hass.states.get(self._sensor_select_entity)
        wanted = self._external_sensor_option(select_state)
        if (
            select_state is not None
            and wanted is not None
            and select_state.state != wanted
            # at most once per hour: a device that rejects it is not spammed
            and (self._last_select_try_ts is None or now - self._last_select_try_ts >= 3600)
        ):
            self._last_select_try_ts = now
            await self._async_call(
                "select", "select_option", {"entity_id": self._sensor_select_entity, "option": wanted}
            )
        elif select_state is None and self.hass.services.has_service("mqtt", "publish") and self._last_ext_sync_ts is None:
            await self._async_call(
                "mqtt",
                "publish",
                {"topic": f"{self._mqtt_topic_base}/temperature_sensor_select", "payload": "external"},
            )
        if await self._async_set_number(self._temp_input_entity, "external_temperature_input", value):
            self._last_ext_sync_value = value
            self._last_ext_sync_ts = now

    @staticmethod
    def _external_sensor_option(state: State | None) -> str | None:
        """Option of the TRVZB sensor select that means "use the external value".

        Older Zigbee2MQTT versions call it ``external``, newer ones
        ``remote_temperature`` (next to ``local_temperature`` and
        ``remote_source_offline``). Take it from the entity's own options.
        """
        if state is None:
            return None
        options = state.attributes.get("options") or []
        if not options:
            return "external"
        for candidate in ("external", "remote_temperature"):
            if candidate in options:
                return candidate
        for option in options:
            name = str(option).lower()
            if ("external" in name or "remote" in name) and "offline" not in name:
                return option
        return None

    async def _async_sync_target_temperature(self) -> None:
        """Keep the TRV set-point in line (TRV step is 0.5 K).

        The Bosch BTH-RA keeps regulating to its own set-point in manual mode
        and overrides the written heating demand after ~15 min (seen in the
        real flat: valve ramped to 76 % while 0 % was commanded). Its
        set-point therefore follows the commanded position: shut -> minimum,
        fully open -> maximum, so both agree; in between the room target.
        """
        target = self._attr_native_target_temperature
        state = self.hass.states.get(self._valve_entity)
        if target is None or state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if self.trv_driver == TRV_DRIVER_BOSCH:
            if self._valve_position <= 0:
                target = _to_float(state.attributes.get("min_temp")) or BOSCH_SETPOINT_CLOSED
            elif self._valve_position >= 100:
                target = _to_float(state.attributes.get("max_temp")) or BOSCH_SETPOINT_OPEN
        rounded = round(target * 2) / 2
        current = _to_float(state.attributes.get(ATTR_TEMPERATURE))
        if current is not None and abs(current - rounded) < 0.01:
            return
        await self._async_call(
            "climate", "set_temperature", {"entity_id": self._valve_entity, "temperature": rounded}
        )

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    _LOG_HEADER = [
        "timestamp", "room_key", "climate_entity", "heating_type", "control_mode",
        "room_temp", "temp_source", "target_temp", "error", "predicted_error",
        "slope_k_per_h", "room_demand_percent", "valve_opening_percent",
        "max_valve_position", "outside_temp", "hvac_mode", "kp", "ki", "kd", "ka",
        "pid_p", "pid_i", "pid_d", "pid_ff", "ff_learned", "learning",
        "no_heat_supply", "window_freeze_active", "post_window_soft_active",
        # v2.2: the TRV's own sensor sits next to the pipe (ClouSet box /
        # return of a radiator) and rises when water flows - together with the
        # opening this shows at which opening the valve actually passes water.
        "trv_local_temp", "valve_reported_percent", "trv_sensor_trusted",
    ]

    @callback
    def _log_row(self, now: float) -> None:
        if not self._room_logging_enabled:
            return
        r = self._last_result
        ctrl = self._controller
        row = [
            dt_util.utc_from_timestamp(now).isoformat(),
            self._room_key,
            self.entity_id,
            self._heating_type,
            self._control_mode,
            self._attr_native_current_temperature,
            self._temp_source,
            self._attr_native_target_temperature,
            None if r is None else round(r.error, 3),
            None if r is None else round(r.predicted_error, 3),
            None if r is None else round(r.slope, 3),
            round(self._demand, 2),
            self._valve_position,
            self._max_valve_position,
            self._outside_temperature,
            self._attr_hvac_mode,
            self._kp, self._ki, self._kd, self._ka,
            None if r is None else round(r.p, 2),
            None if r is None else round(r.i, 2),
            None if r is None else round(r.d, 2),
            None if r is None else round(r.ff, 2),
            None if ctrl is None or ctrl.ff_coeff is None else round(ctrl.ff_coeff, 4),
            int(bool(r and r.learning)),
            int(bool(ctrl and ctrl.no_heat_supply)),
            int(self._window_freeze_active),
            int(self._recovery_running),
            self._trv_internal_temp,
            self._reported_opening,
            int(self._trv_sensor_trusted),
        ]
        self.hass.async_add_executor_job(self._append_log_row, self._room_log_path, row)

    @classmethod
    def _append_log_row(cls, path: str, row: list[Any]) -> None:
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            write_header = True
            if os.path.isfile(path):
                with open(path, newline="", encoding="utf-8") as handle:
                    first = handle.readline().strip()
                if first != ",".join(cls._LOG_HEADER):
                    # Older column layout: keep it, start a new file.
                    stamp = dt_util.now().strftime("%Y%m%d-%H%M%S")
                    os.replace(path, f"{path}.{stamp}.bak")
                elif os.path.getsize(path) > ROOM_LOG_MAX_BYTES:
                    # Rotate once so the log cannot fill the disk over a
                    # winter (7 circuits x 96 rows/day ~ 50 MB per season).
                    os.replace(path, path + ".1")
                else:
                    write_header = False
            with open(path, "a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if write_header:
                    writer.writerow(cls._LOG_HEADER)
                writer.writerow(row)
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.error("Failed to append SonTRV room log row: %s", err)

    # ------------------------------------------------------------------
    # State / attributes
    # ------------------------------------------------------------------
    @property
    def hvac_action(self) -> HVACAction:
        """Return the current action."""
        if self._attr_hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        if self._active and self._valve_position > 0:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @callback
    def _update_extra_attributes(self) -> None:
        r = self._last_result
        ctrl = self._controller
        attrs: dict[str, Any] = {
            ATTR_VALVE_POSITION: self._valve_position,
            "valve_reported_opening": self._reported_opening,
            ATTR_CONTROL_MODE: self._control_mode,
            "heating_type": self._heating_type,
            "heater_role": self.effective_role,
            ATTR_TIME_CONTROL: False,
            ATTR_LAST_VALVE_UPDATE: self._last_valve_update.isoformat() if self._last_valve_update else None,
            ATTR_VALVE_ADJUSTMENTS: self._valve_adjustments_count,
            "valve_write_errors": self._valve_write_errors,
            "valve_resend_count": self._valve_resend_count,
            "hysteresis": self._hysteresis,
            "min_valve_update_interval": self._min_valve_update_interval,
            "prediction_horizon_min": round(self._horizon_s / 60),
            "room_key": self._room_key,
            "configured_target_temperature": self._configured_target,
            "trv_type": self.trv_driver,
            "room_demand": round(self._demand, 1),
            ATTR_PID_P: round(r.p, 1) if r else 0.0,
            ATTR_PID_I: round(r.i, 1) if r else round(ctrl.integral, 1) if ctrl else 0.0,
            ATTR_PID_D: round(r.d, 1) if r else 0.0,
            ATTR_PID_INTEGRAL: round(ctrl.integral, 2) if ctrl else 0.0,
            "pid_ff": round(r.ff, 1) if r else 0.0,
            "ff_learned": None if ctrl is None or ctrl.ff_coeff is None else round(ctrl.ff_coeff, 3),
            "predicted_error": round(r.predicted_error, 2) if r else None,
            "temperature_slope": round(r.slope, 2) if r else None,
            "control_reason": r.reason if r else None,
            "learning": bool(r and r.learning),
            "no_heat_supply": bool(ctrl and ctrl.no_heat_supply),
            "temperature_source": self._temp_source,
            "sensor_stale": self._sensor_stale,
            "sensor_failed": self._sensor_failed,
            "sensor_fallback_offset": None if self._local_offset is None else round(self._local_offset, 2),
            "sensor_fallback_deviation": None if self._local_offset_dev is None else round(self._local_offset_dev, 2),
            "trv_sensor_trusted": self._trv_sensor_trusted,
            "outside_temperature": self._outside_temperature,
            "next_update": self._next_update_time.isoformat() if self._next_update_time else None,
            "is_exercising": self._is_exercising,
            "window_open": self._window_freeze_active,
            "window_freeze_since": self._window_freeze_start.isoformat() if self._window_freeze_start else None,
            "window_drop_threshold": self._window_drop_threshold,
            "window_stable_band": self._window_stable_band,
            "window_max_freeze": self._window_max_freeze,
            "post_window_soft_active": self._recovery_running,
            "window_open_pending": self._window_check_unsub is not None,
            "window_open_delay": self._window_open_delay,
            "disturbance": bool(r and getattr(r, "disturbance", False)),
            "setpoint_transition": None if ctrl is None else ctrl.setpoint_transition,
            "away": self._away_return_target is not None,
            "away_return_target": self._away_return_target,
            "away_until": None
            if self._away_until is None
            else dt_util.as_local(dt_util.utc_from_timestamp(self._away_until)).isoformat(),
        }
        if ctrl is not None:
            try:
                attrs.update(ctrl.insights(self._attr_native_target_temperature, self._demand))
            except Exception:  # pragma: no cover - insights must never break the entity
                _LOGGER.debug("%s: insights not available", self.name, exc_info=True)
        if self._attr_native_current_temperature is not None and self._attr_native_target_temperature is not None:
            attrs[ATTR_TEMPERATURE_DIFFERENCE] = round(
                self._attr_native_target_temperature - self._attr_native_current_temperature, 1
            )
            attrs[ATTR_EXTERNAL_TEMP] = self._attr_native_current_temperature
        if self._trv_internal_temp is not None:
            attrs[ATTR_TRV_INTERNAL_TEMP] = self._trv_internal_temp
        if self._trv_battery is not None:
            attrs[ATTR_TRV_BATTERY] = self._trv_battery
        if self._valve_position_history:
            attrs[ATTR_AVG_VALVE_POSITION] = round(
                sum(self._valve_position_history) / len(self._valve_position_history), 1
            )
        if r is not None:
            attrs[ATTR_TEMP_TREND] = round(r.slope, 2)
        self._attr_extra_state_attributes = attrs

    # ------------------------------------------------------------------
    # User actions
    # ------------------------------------------------------------------
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set a new target temperature."""
        temperature = _to_float(kwargs.get(ATTR_TEMPERATURE))
        if temperature is None:
            return
        self._end_away()  # a target set by hand ends the absence
        self._attr_native_target_temperature = min(self._attr_max_temp, max(self._attr_min_temp, temperature))
        self.async_write_ha_state()
        await self._async_control("target", force_write=False)

    # ----- absence -----------------------------------------------------
    async def async_set_away(self, temperature: float = AWAY_TEMPERATURE, until: datetime | None = None) -> None:
        """Lower the target for an absence and remember the current one.

        With ``until`` the heating starts early enough to be back at the old
        target at that time. Circuits that are switched off stay untouched.
        """
        if self._attr_hvac_mode == HVACMode.OFF:
            return
        until_ts = None if until is None else dt_util.as_utc(until).timestamp()
        if until_ts is not None and until_ts <= _now_ts():
            raise ServiceValidationError(f"{self.name}: the return time {until} is in the past")
        if self._away_return_target is None:
            self._away_return_target = self._attr_native_target_temperature
        self._away_until = until_ts
        # never warmer than before
        away = min(temperature, self._away_return_target)
        self._attr_native_target_temperature = min(self._attr_max_temp, max(self._attr_min_temp, away))
        _LOGGER.info("%s: absence, target %.1f until %s", self.name, away, until or "further notice")
        await self._async_control("target")

    async def async_clear_away(self) -> None:
        """End the absence and return to the target from before."""
        if self._away_return_target is None:
            return
        self._attr_native_target_temperature = self._away_return_target
        self._end_away()
        await self._async_control("target")

    @callback
    def _end_away(self) -> None:
        self._away_return_target = None
        self._away_until = None

    @callback
    def _restore_away(self, last_state: State) -> None:
        target = _to_float(last_state.attributes.get("away_return_target"))
        if target is None:
            return
        self._away_return_target = min(self._attr_max_temp, max(self._attr_min_temp, target))
        until = dt_util.parse_datetime(str(last_state.attributes.get("away_until")))
        self._away_until = None if until is None else until.timestamp()

    @callback
    def _check_away_return(self, now: float) -> None:
        """Return to the old target in time for the announced return."""
        if self._away_return_target is None or self._away_until is None:
            return
        temp = self._attr_native_current_temperature
        lead = 0.0
        if temp is None or temp < self._away_return_target:
            deficit = self._away_return_target - (
                temp if temp is not None else self._attr_native_target_temperature
            )
            lead = min(PREHEAT_MAX, PREHEAT_DEAD_TIME + deficit / PREHEAT_RATE * 3600)
        if now < self._away_until - lead:
            return
        _LOGGER.info("%s: absence ends, heating up to %.1f", self.name, self._away_return_target)
        self._attr_native_target_temperature = self._away_return_target
        self._end_away()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the HVAC mode."""
        if hvac_mode not in self._attr_hvac_modes:
            _LOGGER.warning("%s: unsupported hvac_mode %s", self.name, hvac_mode)
            return
        if hvac_mode == HVACMode.OFF and self._away_return_target is not None:
            self._attr_native_target_temperature = self._away_return_target
            self._end_away()
        self._attr_hvac_mode = hvac_mode
        self.async_write_ha_state()
        await self._async_control("mode", force_write=True)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set the maximum valve opening (step)."""
        if preset_mode not in self._attr_preset_modes:
            _LOGGER.warning("%s: unsupported preset %s", self.name, preset_mode)
            return
        # Persisting triggers the options listener which reloads the settings.
        self._persist_options(**{CONF_VALVE_OPENING_STEP: preset_mode})
        self._current_valve_step = preset_mode
        self._attr_preset_mode = preset_mode
        self._max_valve_position = VALVE_OPENING_STEPS.get(preset_mode, 40)
        await self._async_control("options")

    async def async_set_control_mode(self, mode: str) -> None:
        """Change the control mode live (used by the select entity)."""
        if mode not in CONTROL_MODES:
            return
        self._persist_options(**{CONF_CONTROL_MODE: mode})
        self._control_mode = mode
        self._pwm_period_start = None
        self._cancel_pwm()
        await self._async_control("mode", force_write=True)

    async def async_set_heating_type(self, heating_type: str) -> None:
        """Change the heating type; resets gains to the type's defaults."""
        if heating_type not in HEATING_TYPES:
            return
        profile = get_profile(heating_type)
        changes = {
            CONF_HEATING_TYPE: heating_type,
            CONF_KP: profile.kp,
            CONF_KI: round(profile.ki, 6),
            CONF_KD: 0.0,
        }
        options = {**self._entry.options, **changes}
        options.pop(CONF_MIN_VALVE_UPDATE_INTERVAL, None)
        options.pop(CONF_PREDICTION_HORIZON, None)
        options.pop(CONF_PWM_PERIOD, None)
        self.hass.config_entries.async_update_entry(self._entry, options=options)
        self._load_settings()
        self._controller = runtime.get_controller(self.hass, self._room_key, self._controller_settings())
        await self._async_control("options")

    async def async_reset_learning(self) -> None:
        """Forget the learned demand of this room."""
        if self._controller is not None:
            self._controller.reset_learning()
            runtime.schedule_save(self.hass)
        _LOGGER.info("%s: learned state reset", self.name)
        await self._async_control("options")

    async def async_calibrate_valve(self) -> None:
        """Trigger the TRV valve calibration."""
        if self.trv_driver == TRV_DRIVER_BOSCH:
            if self.hass.states.get(self._adapt_button_entity) is not None:
                await self._async_call("button", "press", {"entity_id": self._adapt_button_entity})
            elif self.hass.services.has_service("mqtt", "publish"):
                await self._async_call(
                    "mqtt", "publish", {"topic": f"{self._mqtt_topic_base}/valve_adapt_process", "payload": "adapt"}
                )
        elif self.hass.states.get(self._calibration_entity) is not None:
            await self._async_call(
                "select", "select_option", {"entity_id": self._calibration_entity, "option": "calibrate"}
            )
        elif self.hass.services.has_service("mqtt", "publish"):
            await self._async_call(
                "mqtt", "publish", {"topic": f"{self._mqtt_topic_base}/calibration", "payload": "run"}
            )
        # The TRV loses the positions during calibration - re-send afterwards.
        self._last_written = None

    async def async_trigger_valve_exercise(self) -> None:
        """Anti-seize exercise: 5 min open, 5 min closed, then back."""
        if self._exercise_task is not None and not self._exercise_task.done():
            _LOGGER.info("%s: valve exercise already running", self.name)
            return
        self._exercise_task = self.hass.async_create_background_task(
            self._async_exercise(), f"{DOMAIN}_exercise_{self._entry_id}"
        )

    async def _async_exercise(self) -> None:
        self._is_exercising = True
        self._update_extra_attributes()
        self.async_write_ha_state()
        state = self.hass.states.get(self._valve_entity)
        original_mode = state.state if state is not None else None
        cancelled = False
        try:
            _LOGGER.info("%s: valve exercise started", self.name)
            # The TRV must be in heat mode, otherwise it keeps the valve shut.
            await self._async_ensure_trv_mode(HVACMode.HEAT)
            await self._async_write_valve(100, force=True)
            await asyncio.sleep(EXERCISE_HOLD)
            await self._async_write_valve(0, force=True)
            await asyncio.sleep(EXERCISE_HOLD)
            self.hass.data.setdefault(DOMAIN, {}).setdefault(self._entry_id, {})[
                "last_exercise"
            ] = dt_util.now()
            _LOGGER.info("%s: valve exercise finished", self.name)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            _LOGGER.exception("%s: valve exercise failed", self.name)
        finally:
            self._is_exercising = False
            self._last_written = None  # force a fresh write of the real position
            if cancelled or self._removed:
                pass
            elif self._attr_hvac_mode == HVACMode.OFF and original_mode == HVACMode.OFF:
                await self._async_write_valve(0, force=True)
                await self._async_ensure_trv_mode(HVACMode.OFF)
            else:
                self._request_control("exercise_done", force_write=True)
            self._update_extra_attributes()
            self.async_write_ha_state()

    # ------------------------------------------------------------------
    # Diagnostics helper
    # ------------------------------------------------------------------
    def diagnostics(self) -> dict[str, Any]:
        """Return internal state for the diagnostics download."""
        ctrl = self._controller
        return {
            "room_key": self._room_key,
            "trv_type": self.trv_driver,
            "heating_type": self._heating_type,
            "heater_role": self.effective_role,
            "control_mode": self._control_mode,
            "gains": {"kp": self._kp, "ki": self._ki, "kd": self._kd, "ka": self._ka},
            "horizon_s": self._horizon_s,
            "interval_s": self._min_valve_update_interval,
            "max_valve_position": self._max_valve_position,
            "valve_min_opening": self._valve_min_opening,
            "last_written": self._last_written,
            "reported_opening": self._reported_opening,
            "valve_write_errors": self._valve_write_errors,
            "temperature_source": self._temp_source,
            "sensor_stale": self._sensor_stale,
            "sensor_failed": self._sensor_failed,
            "assist_on_since": self._assist_on_since,
            "assist_lockout_until": self._assist_lockout_until,
            "local_temp_entity": self._local_temp_entity,
            "local_offset": self._local_offset,
            "local_offset_deviation": self._local_offset_dev,
            "trv_sensor_trusted": self._trv_sensor_trusted,
            "valve_resend_count": self._valve_resend_count,
            "window_freeze_active": self._window_freeze_active,
            "window_open_delay": self._window_open_delay,
            "window_check_pending": self._window_check_unsub is not None,
            "recovery_running": self._recovery_running,
            "controller": None if ctrl is None else {
                **ctrl.as_dict(),
                "no_heat_supply": ctrl.no_heat_supply,
                "frozen": ctrl.frozen,
                "outside_filtered": ctrl.outside_temperature,
                "last_result": None if ctrl.last_result is None else vars(ctrl.last_result),
            },
        }
