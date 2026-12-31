"""Room heating controller for SonTRV.

This module is intentionally free of Home Assistant imports so it can be
unit-tested and simulated in isolation.

Why a dedicated controller?
---------------------------
The integration drives SONOFF TRVZB valves that sit on ClouSet single-room
floor-heating boxes (Multi SK / Multi HK). Each room has its own heating
loop in a screed floor, the valve sits in the supply line and the maximum
flow of the loop is fixed by a pre-setting (kv / flow limiter). All loops
share one supply, so rooms influence each other hydraulically.

That results in a plant with

* a long dead time and large thermal mass (screed): the room keeps warming
  for 1-2 h after the valve closes,
* a strongly non-linear valve: most of the flow change happens in the first
  part of the stroke, above that the pre-setting limits the flow,
* disturbances from neighbouring loops (pressure changes when other rooms
  open or close) and from the sun.

A plain PI(D) controller on the current error either overshoots (fast gains)
or is far too slow (slow gains). The old implementation additionally decayed
and reset the integral close to the set-point, so it could never learn the
steady-state heat demand: the valve fell back to 0 whenever the room reached
its target, the room cooled down, the valve opened again - a limit cycle.

The controller below therefore uses:

1. A trend estimate (linear regression over a time window) of the room
   temperature, which gives a smoothed value and the slope in K/h.
2. **Predictive P-term**: the proportional part acts on the temperature that
   is expected after the dead time (``T + slope * horizon``). While the floor
   is still charging the room, the valve closes early instead of after the
   overshoot happened.
3. **Integral that keeps its value** (no decay, no reset on sign change),
   with conditional integration (only close to the set-point) and
   anti-windup at the output limits. It represents the steady-state demand
   and is persisted across restarts.
4. **Learned weather feed-forward**: during quiet phases the controller learns
   how many percent of demand are needed per Kelvin indoor/outdoor
   difference. Changes of the outdoor temperature then act immediately,
   while the integral only corrects the remainder.
5. Detection of a missing heat supply (valve open for hours, temperature not
   rising) which freezes learning so the integral does not wind up while the
   boiler is off.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

try:  # package import (Home Assistant) or flat import (tests/sim_*.py)
    from .insights import MIN_UPDATES_FOR_FORECAST, ComfortTracker, SkillTracker, ThermalModel
except ImportError:  # pragma: no cover - loaded as a single file by tests/sim_*.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from insights import MIN_UPDATES_FOR_FORECAST, ComfortTracker, SkillTracker, ThermalModel

# --------------------------------------------------------------------------
# Heating profiles
# --------------------------------------------------------------------------

HEATING_TYPE_FLOOR = "floor"
HEATING_TYPE_RADIATOR = "radiator"
HEATING_TYPES = [HEATING_TYPE_FLOOR, HEATING_TYPE_RADIATOR]

CONTROL_MODE_PID = "pid"
CONTROL_MODE_PWM = "pwm"
CONTROL_MODE_BINARY = "binary"
CONTROL_MODE_PROPORTIONAL = "proportional"


@dataclass(frozen=True)
class HeatingProfile:
    """Default parameters for a heating type."""

    kp: float  # % demand per K
    ki: float  # % demand per (K * s)
    horizon_s: float  # prediction horizon (roughly the dead time)
    interval_s: int  # control / valve update interval
    slope_window_s: float  # window for the temperature trend
    integration_band: float  # |error| in K within which the integral learns
    pwm_period_s: int  # period for the PWM mode
    ff_learn_tau_s: float  # time constant for feed-forward learning
    # Fastest rate (K/h) at which the heating itself can move the room air.
    # Faster changes are air disturbances (door, draft, balcony door in an
    # open living room) that the screed evens out by itself within 30-60 min:
    # the controlled temperature is rate limited to this value and the
    # integral does not learn while such a disturbance is visible.
    max_air_rate: float | None = None  # None = no limit (radiators)
    # Air that falls faster than max_air_rate is a draft. A short one is over
    # before the rate limited temperature has moved much. A long one (a
    # window in another room open for two hours with the inner doors open)
    # used to be followed with max_air_rate, so after an hour the loop heated
    # against the open window (26.11.2026: living room 66 % demand, then
    # 0.9 K above the target for the rest of the day). While a draft lasts
    # the controlled temperature therefore falls only with draft_cool_rate,
    # roughly what walls and furniture really lose in that time. After
    # draft_max_s the deficit is taken for real (heating failure, room left
    # open for half a day) and followed with max_air_rate again.
    draft_cool_rate: float = 0.2  # K/h
    draft_max_s: float = 3 * 3600
    # How fast (K/h) the room is expected to follow a raised target. The
    # integral only learns from what the room lags behind this ramp: the
    # heat-up itself says nothing about the steady-state demand (30.12.2026:
    # target 21.0 -> 21.5 C, integral 5 -> 13 % within three hours, then six
    # hours above the target). None = no ramp (radiators).
    setpoint_ramp: float | None = None
    # Time constant (h) of the heat store between valve and room air, used
    # by the learned room model (insights.ThermalModel).
    floor_lag_h: float = 0.25


PROFILES: dict[str, HeatingProfile] = {
    # Screed floor heating (ClouSet Multi SK / HK). Ti = kp/ki = 4 h.
    # Tuned in tests/sim_clouset.py across fast/slow rooms and valve curves.
    HEATING_TYPE_FLOOR: HeatingProfile(
        kp=25.0,
        ki=25.0 / (4 * 3600),
        horizon_s=45 * 60,
        interval_s=15 * 60,
        slope_window_s=60 * 60,
        integration_band=0.8,
        pwm_period_s=60 * 60,
        ff_learn_tau_s=24 * 3600,
        max_air_rate=0.8,
        setpoint_ramp=0.25,
        floor_lag_h=2.0,
    ),
    # Radiator / towel radiator. Ti = 40 min.
    HEATING_TYPE_RADIATOR: HeatingProfile(
        kp=25.0,
        ki=25.0 / (40 * 60),
        horizon_s=12 * 60,
        interval_s=5 * 60,
        slope_window_s=20 * 60,
        integration_band=1.0,
        pwm_period_s=20 * 60,
        ff_learn_tau_s=12 * 3600,
        # A radiator moves the air quickly itself; no rate limit.
        max_air_rate=None,
    ),
}


def get_profile(heating_type: str | None) -> HeatingProfile:
    """Return the profile for a heating type (floor as safe default)."""
    return PROFILES.get(heating_type or HEATING_TYPE_FLOOR, PROFILES[HEATING_TYPE_FLOOR])


# Bounds of the learned integral (% demand). The upper bound is the actuator
# range. A negative integral means "the room has heat gains the feed-forward
# does not know about"; -25 % is plenty for that. Anything lower would only
# be reached during long over-temperature phases (summer, strong sun) and
# then delay the heat-up in autumn by hours.
INTEGRAL_MIN = -25.0
INTEGRAL_MAX = 100.0
# |measured - rate limited temperature| above which a disturbance is assumed.
DISTURBANCE_BAND = 0.3  # K
# A draft: the air is DRAFT_GAP below the rate limited temperature within
# DRAFT_ONSET_S after it started to fall faster than the limit.
DRAFT_GAP = 0.6  # K
DRAFT_ONSET_S = 30 * 60
# How far (K) above the ramp after a raised target the proportional part aims.
SETPOINT_LEAD = 1.5
# After a lowered target the room coasts for a day or two behind the shut
# valve. That is no over-temperature the integral could learn from; after
# this time it counts as one again (neighbours, sun).
COAST_MAX_S = 48 * 3600
# The coasting is over once the room is this close to the new target.
COAST_BAND = 0.1  # K


# Gains that earlier versions wrote into the options as defaults. When the
# stored gains match one of these sets they were never tuned by the user and
# are replaced by the profile defaults during migration.
LEGACY_DEFAULT_GAINS: tuple[tuple[float, float, float], ...] = (
    (10.0, 0.005, 0.0),
    (20.0, 0.01, 500.0),
    (3.0, 0.0, 0.0),
    (3.0, 0.005, 0.0),
    (10.0, 0.01, 0.0),
)


def is_legacy_default_gains(kp: Any, ki: Any, kd: Any) -> bool:
    """Return True if the given gains are an untouched legacy default."""
    try:
        kp_f, ki_f, kd_f = float(kp), float(ki), float(kd)
    except (TypeError, ValueError):
        return True
    for lkp, lki, lkd in LEGACY_DEFAULT_GAINS:
        if abs(kp_f - lkp) < 1e-9 and abs(ki_f - lki) < 1e-9 and abs(kd_f - lkd) < 1e-9:
            return True
    return False


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def clamp(value: float, low: float, high: float) -> float:
    """Clamp a value into [low, high]."""
    return max(low, min(high, value))


class TemperatureTrend:
    """Trend estimator (linear regression over a sliding time window).

    Temperature sensors report on change only (0.1 K steps). A regression over
    the window gives a smooth value and a slope that is robust against the
    quantisation, as long as we assume the value is held between reports.
    """

    def __init__(self, window_s: float, max_samples: int = 240) -> None:
        self.window_s = window_s
        self.max_samples = max_samples
        self._samples: list[tuple[float, float]] = []

    def add(self, ts: float, value: float) -> None:
        """Add a sample (timestamp in seconds, value in °C)."""
        if self._samples and ts < self._samples[-1][0]:
            # Clock went backwards - start over instead of producing garbage.
            self._samples.clear()
        if self._samples and ts - self._samples[-1][0] < 1.0:
            self._samples[-1] = (ts, value)
        else:
            self._samples.append((ts, value))
        self._trim(ts)

    def _trim(self, now: float) -> None:
        # Keep one sample older than the window so the held value at the window
        # start is known.
        cutoff = now - self.window_s
        while len(self._samples) > 2 and self._samples[1][0] <= cutoff:
            self._samples.pop(0)
        if len(self._samples) > self.max_samples:
            self._samples = self._samples[-self.max_samples :]

    def clear(self) -> None:
        """Forget all samples."""
        self._samples.clear()

    @property
    def last(self) -> float | None:
        """Return the last raw value."""
        return self._samples[-1][1] if self._samples else None

    @property
    def last_ts(self) -> float | None:
        """Return the timestamp of the last raw value."""
        return self._samples[-1][0] if self._samples else None

    def estimate(self, now: float) -> tuple[float | None, float]:
        """Return (smoothed temperature at ``now``, slope in K/h).

        The signal is treated as a step function (value held until the next
        report) and sampled on a regular grid, then a least squares line is
        fitted. Too little history yields slope 0.
        """
        if not self._samples:
            return None, 0.0
        start = now - self.window_s
        first_ts = self._samples[0][0]
        if first_ts > start:
            start = first_ts
        span = now - start
        if span < min(600.0, self.window_s / 3):
            return self._samples[-1][1], 0.0

        steps = 30
        step = span / steps
        xs: list[float] = []
        ys: list[float] = []
        idx = 0
        n = len(self._samples)
        for k in range(steps + 1):
            t = start + k * step
            while idx + 1 < n and self._samples[idx + 1][0] <= t:
                idx += 1
            xs.append(t - now)
            ys.append(self._samples[idx][1])

        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        sxx = sum((x - mean_x) ** 2 for x in xs)
        if sxx <= 0:
            return self._samples[-1][1], 0.0
        sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        slope_per_s = sxy / sxx
        # Value of the fitted line at "now" (x = 0), but never further than
        # 0.15 K away from the last measurement - the fit lags on fresh steps.
        fitted = mean_y - slope_per_s * mean_x
        last = self._samples[-1][1]
        smoothed = clamp(fitted, last - 0.15, last + 0.15)
        return smoothed, slope_per_s * 3600.0


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------


@dataclass
class ControllerSettings:
    """Tunable settings (may change at runtime)."""

    heating_type: str = HEATING_TYPE_FLOOR
    kp: float = PROFILES[HEATING_TYPE_FLOOR].kp
    ki: float = PROFILES[HEATING_TYPE_FLOOR].ki
    kd: float = 0.0  # % per (K/h) of slope, extra damping, default off
    ka: float = 0.0  # manual feed-forward %/K; 0 = learn automatically
    horizon_s: float = PROFILES[HEATING_TYPE_FLOOR].horizon_s
    hysteresis: float = 0.15
    adaptive_ff: bool = True

    @property
    def profile(self) -> HeatingProfile:
        return get_profile(self.heating_type)


@dataclass
class ControllerResult:
    """Result of one controller step."""

    demand: float  # 0-100 % heating demand of the room
    error: float
    predicted_error: float
    temperature: float | None
    slope: float  # K/h
    p: float
    i: float
    d: float
    ff: float
    learning: bool
    no_heat_supply: bool
    reason: str = ""
    # measured air temperature deviates from the rate limited (controlled)
    # temperature by more than DISTURBANCE_BAND: draft / door, not heating
    disturbance: bool = False


@dataclass
class RoomController:
    """Shared controller for all circuits of one room and heating type."""

    key: str
    settings: ControllerSettings = field(default_factory=ControllerSettings)
    integral: float = 0.0  # % contribution of the I-term
    ff_coeff: float | None = None  # learned % per K indoor/outdoor difference
    last_time: float | None = None
    last_result: ControllerResult | None = None
    frozen: bool = False  # window open, exercise, ...
    # heat supply supervision
    _saturated_since: float | None = None
    no_heat_supply: bool = False
    _outside_filtered: float | None = None
    _outside_ts: float | None = None
    # rate limited temperature the controller acts on (see max_air_rate)
    _t_ctrl: float | None = None
    _t_ctrl_ts: float | None = None
    # since when the air falls faster than max_air_rate, and since when that
    # counts as a draft (see HeatingProfile.draft_cool_rate)
    _gap_since: float | None = None
    _draft_since: float | None = None
    # Window handling (room level, not persisted): temperature before the
    # first circuit of the room froze, and the start of the recovery phase
    # after the window closed.
    window_ref_temp: float | None = None
    recovery_start: float | None = None
    # Setpoint change being worked off (see setpoint_reference)
    _sp_target: float | None = None
    _sp_ref: float | None = None  # ramp after a raised target
    _sp_ts: float | None = None
    _coast_since: float | None = None  # lowered target, room still above it
    # Another heater warms the room until then (towel radiator next to the
    # floor loop): the slope does not describe this controller's circuit.
    other_heat_until: float | None = None

    def __post_init__(self) -> None:
        self.trend = TemperatureTrend(self.settings.profile.slope_window_s)
        self.model = ThermalModel(floor_lag_h=self.settings.profile.floor_lag_h)
        self.comfort = ComfortTracker()
        self.skill = SkillTracker()

    def reset_transients(self) -> None:
        """Forget the trend and the rate limiter (after a window event)."""
        self.trend.clear()
        self._t_ctrl = None
        self._t_ctrl_ts = None
        self._gap_since = None
        self._draft_since = None

    def _rate_limited(self, now: float, temp: float) -> float:
        """Follow ``temp`` at most with the profile's max_air_rate."""
        profile = self.settings.profile
        rate = profile.max_air_rate
        if rate is None:
            self._t_ctrl = temp
            self._gap_since = None
            self._draft_since = None
        elif (
            self._t_ctrl is None
            or self._t_ctrl_ts is None
            or now < self._t_ctrl_ts
            or now - self._t_ctrl_ts > 2 * 3600
        ):
            self._t_ctrl = temp
            self._gap_since = None
            self._draft_since = None
        else:
            hours = (now - self._t_ctrl_ts) / 3600.0
            step = rate * hours
            down = step
            gap = self._t_ctrl - temp
            if gap <= step:
                self._gap_since = None
                self._draft_since = None
            else:
                if self._gap_since is None or now < self._gap_since:
                    self._gap_since = now
                if (
                    self._draft_since is None
                    and gap >= DRAFT_GAP
                    and now - self._gap_since <= DRAFT_ONSET_S
                ):
                    # The air left the limit by DRAFT_GAP within minutes: a
                    # draft. A room that really cools (set-back, boiler off)
                    # needs far longer to get that far away.
                    self._draft_since = now
                if self._draft_since is not None and now - self._draft_since < profile.draft_max_s:
                    down = min(step, profile.draft_cool_rate * hours)
            self._t_ctrl += clamp(temp - self._t_ctrl, -down, step)
        self._t_ctrl_ts = now
        return self._t_ctrl

    # --- setpoint changes ----------------------------------------------
    def setpoint_reference(self, now: float, target: float, temp: float, rate: float | None) -> float:
        """Temperature the room can be expected to have after a new target.

        Raised target: starts at the current temperature and climbs with
        ``rate`` (K/h) to the target. Otherwise the target itself.
        """
        previous = self._sp_target
        self._sp_target = target
        if rate is None or previous is None:
            self._sp_ref = None
            self._coast_since = None
        elif target > previous + 0.01:
            self._coast_since = None
            if self._sp_ref is None:
                self._sp_ref = temp
        elif target < previous - 0.01:
            self._sp_ref = None
            self._coast_since = now
        elif self._sp_ref is not None and self._sp_ts is not None:
            self._sp_ref += rate * max(0.0, now - self._sp_ts) / 3600.0
        self._sp_ts = now
        if self._sp_ref is not None and self._sp_ref >= target:
            self._sp_ref = None
        if self._coast_since is not None and (
            temp <= target + COAST_BAND or not 0 <= now - self._coast_since <= COAST_MAX_S
        ):
            self._coast_since = None
        return target if self._sp_ref is None else self._sp_ref

    @property
    def setpoint_transition(self) -> str | None:
        """"heat_up", "coast" or None while a new target is worked off."""
        if self._sp_ref is not None:
            return "heat_up"
        return "coast" if self._coast_since is not None else None

    # --- configuration -------------------------------------------------
    def apply_settings(self, settings: ControllerSettings) -> None:
        """Apply new settings, keeping learned state."""
        old_window = self.settings.profile.slope_window_s
        self.settings = settings
        new_window = settings.profile.slope_window_s
        if new_window != old_window:
            self.trend.window_s = new_window

    # --- inputs --------------------------------------------------------
    def add_temperature(self, ts: float, value: float) -> None:
        """Feed a room temperature measurement."""
        self.trend.add(ts, value)

    def add_outside_temperature(self, ts: float, value: float) -> None:
        """Feed an outside temperature measurement (low-pass filtered, 2 h)."""
        if self._outside_filtered is None or self._outside_ts is None:
            self._outside_filtered = value
        else:
            dt = max(0.0, ts - self._outside_ts)
            alpha = clamp(dt / 7200.0, 0.0, 1.0)
            self._outside_filtered += alpha * (value - self._outside_filtered)
        self._outside_ts = ts

    @property
    def outside_temperature(self) -> float | None:
        return self._outside_filtered

    # --- persistence ---------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        """Serialise learned state."""
        return {
            "integral": round(self.integral, 4),
            "ff_coeff": None if self.ff_coeff is None else round(self.ff_coeff, 5),
            "heating_type": self.settings.heating_type,
            "model": self.model.as_dict(),
            "comfort": self.comfort.as_dict(),
            "skill": self.skill.as_dict(),
        }

    def restore(self, data: dict[str, Any] | None) -> None:
        """Restore learned state."""
        if not data:
            return
        try:
            self.integral = clamp(float(data.get("integral", 0.0)), INTEGRAL_MIN, INTEGRAL_MAX)
        except (TypeError, ValueError):
            self.integral = 0.0
        coeff = data.get("ff_coeff")
        try:
            self.ff_coeff = None if coeff is None else clamp(float(coeff), 0.0, 10.0)
        except (TypeError, ValueError):
            self.ff_coeff = None
        model_restored = self.model.restore(data.get("model"))
        self.comfort.restore(data.get("comfort"))
        if model_restored:
            # The skill statistics describe the stored model; with a model
            # that is relearnt (new MODEL_VERSION) they start again as well.
            self.skill.restore(data.get("skill"))

    def reset_learning(self) -> None:
        """Forget the integral, the learned feed-forward and the room model."""
        self.model.reset()
        self.comfort = ComfortTracker()
        self.skill = SkillTracker()
        self.integral = 0.0
        self.ff_coeff = None
        self.no_heat_supply = False
        self._saturated_since = None

    # --- main step -----------------------------------------------------
    def feed_forward(self, target: float) -> float:
        """Current weather feed-forward in % for a target temperature."""
        return self._feed_forward(target)

    def _feed_forward(self, target: float) -> float:
        outside = self._outside_filtered
        if outside is None:
            return 0.0
        delta = target - outside
        if delta <= 0:
            return 0.0
        s = self.settings
        if s.ka > 0:
            return s.ka * delta
        if s.adaptive_ff and self.ff_coeff is not None:
            return self.ff_coeff * delta
        return 0.0

    def compute(
        self,
        now: float,
        target: float,
        *,
        heating_enabled: bool = True,
        mode: str = CONTROL_MODE_PID,
        hysteresis: float | None = None,
        comfort_target: float | None = None,
    ) -> ControllerResult:
        """Run one control step and return the room demand in percent.

        ``hysteresis`` overrides the configured value (binary mode only).
        ``comfort_target`` is the user's target for the statistics when the
        control runs on a shifted target (assist heater).
        """
        s = self.settings
        hyst = s.hysteresis if hysteresis is None else hysteresis
        profile = s.profile
        temp, slope = self.trend.estimate(now)

        dt = 0.0 if self.last_time is None else max(0.0, now - self.last_time)
        self.last_time = now

        if temp is None:
            result = ControllerResult(
                demand=0.0,
                error=0.0,
                predicted_error=0.0,
                temperature=None,
                slope=0.0,
                p=0.0,
                i=self.integral,
                d=0.0,
                ff=0.0,
                learning=False,
                no_heat_supply=self.no_heat_supply,
                reason="no_temperature",
            )
            self.last_result = result
            return result

        measured = temp
        temp = self._rate_limited(now, measured)
        disturbance = abs(measured - temp) > DISTURBANCE_BAND
        self._observe(now, measured, slope, comfort_target if comfort_target is not None else target,
                      heating_enabled=heating_enabled, disturbance=disturbance)
        # The prediction may not extrapolate faster than the heating can
        # move the air - a draft would otherwise look like a 1 K deficit.
        slope = clamp(slope, -3.0, 3.0)
        max_rate = profile.max_air_rate if profile.max_air_rate is not None else 3.0
        pred_slope = clamp(slope, -max_rate, max_rate)
        if disturbance:
            # The trend currently describes the draft, not the floor.
            pred_slope = 0.0
        error = target - temp
        horizon_h = s.horizon_s / 3600.0
        # Limit how far we look ahead so a sensor glitch cannot flip the output.
        predicted_shift = clamp(pred_slope * horizon_h, -1.0, 1.0)
        predicted_error = target - (temp + predicted_shift)
        self._score_model(
            now, measured, predicted_shift, s.horizon_s, disturbance=disturbance, heating_enabled=heating_enabled
        )

        if mode == CONTROL_MODE_PROPORTIONAL:
            demand = clamp(error / 3.0 * 100.0, 0.0, 100.0)
            if error < -s.hysteresis:
                demand = 0.0
            result = ControllerResult(
                demand=demand,
                error=error,
                predicted_error=predicted_error,
                temperature=temp,
                slope=slope,
                p=demand,
                i=0.0,
                d=0.0,
                ff=0.0,
                learning=False,
                no_heat_supply=self.no_heat_supply,
                reason="proportional",
            )
            self.last_result = result
            return result

        if mode == CONTROL_MODE_BINARY:
            previous_on = bool(self.last_result and self.last_result.demand > 0)
            if predicted_error > hyst:
                on = True
            elif predicted_error < -hyst:
                on = False
            else:
                on = previous_on
            demand = 100.0 if on else 0.0
            result = ControllerResult(
                demand=demand,
                error=error,
                predicted_error=predicted_error,
                temperature=temp,
                slope=slope,
                p=demand,
                i=0.0,
                d=0.0,
                ff=0.0,
                learning=False,
                no_heat_supply=self.no_heat_supply,
                reason="binary",
            )
            self.last_result = result
            return result

        # PID (and PWM, which uses the same demand)
        # What the integral learns from while a new target is worked off: only
        # the lag behind the ramp when heating up, nothing while coasting.
        reference = self.setpoint_reference(now, target, temp, profile.setpoint_ramp)
        transition = self.setpoint_transition
        learn_error = error
        if transition == "heat_up" and error > 0:
            learn_error = clamp(reference - temp, 0.0, error)
        elif transition == "coast" and error < 0:
            learn_error = 0.0
        # A large step (back from an absence) would charge the screed at full
        # power until the room arrives, and the stored heat then carries it
        # K above the target. The proportional part therefore never works
        # towards more than SETPOINT_LEAD above the ramp.
        p_error = predicted_error
        if transition == "heat_up":
            p_error = min(predicted_error, predicted_error - target + reference + SETPOINT_LEAD)
        p_term = s.kp * p_error
        d_term = -s.kd * slope  # kd in % per K/h
        ff_term = self._feed_forward(target)

        unclamped = p_term + self.integral + d_term + ff_term

        # Hard over-temperature cut-off (also in PID mode) so a strong sun
        # gain closes the valve even if the integral is high.
        overtemp_limit = max(0.5, 2.0 * s.hysteresis)
        cut_off = error < -overtemp_limit and predicted_error < -overtemp_limit

        learning = False
        can_learn = (
            heating_enabled and not self.frozen and not disturbance and 0 < dt <= 3 * profile.interval_s
        )
        # Conditional integration: learn freely close to the set-point. Further
        # away only learn while the room is not already moving towards the
        # target by itself (otherwise a heat-up after a set-back would wind the
        # integral up and overshoot later), and then at half the rate.
        in_band = abs(error) <= profile.integration_band
        stuck = (error > 0 and slope < 0.1) or (error < 0 and slope > -0.1)
        if can_learn and learn_error != 0.0 and not self.no_heat_supply and (in_band or stuck):
            # Anti-windup: do not integrate further into a saturated output.
            pushing_up = error > 0 and unclamped >= 100.0
            # A positive integral may always be unlearned while the room stays
            # too warm by itself (neighbours, sun, internal gains): otherwise a
            # stale integral is kept for days behind the closed valve and opens
            # it as soon as the room reaches the target again.
            pushing_down = error < 0 and unclamped <= 0.0 and self.integral <= 0.0
            # While the valve is shut by the cut-off there is nothing left to
            # unlearn once the integral is at or below zero (summer, long sunny
            # phases): a further negative integral would only delay the next
            # heat-up.
            if cut_off and error < 0 and self.integral <= 0.0:
                pushing_down = True
            if not (pushing_up or pushing_down):
                rate = 1.0 if in_band else 0.5
                step = s.ki * learn_error * dt * rate
                if error < 0 and unclamped <= 0.0 and self.integral > 0.0:
                    # unlearning behind a closed valve stops at zero
                    self.integral = max(0.0, self.integral + step)
                else:
                    self.integral += step
                learning = True
        # The integral alone may never exceed the actuator range.
        self.integral = clamp(self.integral, INTEGRAL_MIN, INTEGRAL_MAX)

        demand_unclamped = p_term + self.integral + d_term + ff_term
        demand = clamp(demand_unclamped, 0.0, 100.0)

        reason = "pid"
        if cut_off:
            demand = 0.0
            reason = "over_temperature"

        if can_learn:
            self._supervise_supply(now, demand, error, slope)
            if transition is None:
                self._learn_feed_forward(dt, target, demand, error, slope, ff_term)

        result = ControllerResult(
            demand=demand,
            error=error,
            predicted_error=predicted_error,
            temperature=temp,
            slope=slope,
            p=p_term,
            i=self.integral,
            d=d_term,
            ff=ff_term,
            learning=learning,
            no_heat_supply=self.no_heat_supply,
            reason=reason,
            disturbance=disturbance,
        )
        self.last_result = result
        return result

    def _score_model(
        self,
        now: float,
        temp: float,
        trend_shift: float,
        horizon_s: float,
        *,
        disturbance: bool,
        heating_enabled: bool,
    ) -> None:
        """Record model and trend prediction for the horizon (SkillTracker).

        Shadow mode: the controller keeps acting on the trend. Simulations
        (README, v2.5.1) showed no gain from steering with the model; this
        measures whether that also holds in the real rooms.
        """
        skill = self.skill
        if disturbance or self.frozen or not heating_enabled:
            skill.discard_pending()
            return
        skill.resolve(now, temp)
        outside = self._outside_filtered
        if outside is None or self.model.updates < MIN_UPDATES_FOR_FORECAST:
            return
        predicted = self.model.predict(temp, outside, self.model.u_last * 100.0, horizon_s / 3600.0)
        skill.add(now, now + horizon_s, temp + clamp(predicted - temp, -1.0, 1.0), temp + trend_shift)

    def _observe(
        self, now: float, temp: float, slope: float, target: float, *, heating_enabled: bool, disturbance: bool
    ) -> None:
        """Feed the comfort statistics and the learned room model."""
        if not heating_enabled or self.frozen:
            return
        if self._coast_since is None:
            # Cooling down to a lowered target is intended, not bad control.
            self.comfort.add(now, temp - target)
        outside = self._outside_filtered
        other_heat = self.other_heat_until is not None and now < self.other_heat_until
        if outside is not None and not disturbance and not self.no_heat_supply and not other_heat:
            self.model.update(now, temp, slope, outside)

    def observe_idle(self, now: float) -> None:
        """Let the room model learn while the room is switched off.

        The valve is shut and nothing disturbs: the best data there is for
        the heat loss and the foreign heat. No comfort statistics (there is
        no target) and no skill score.
        """
        temp, slope = self.trend.estimate(now)
        outside = self._outside_filtered
        if temp is None or outside is None:
            return
        disturbance = abs(temp - self._rate_limited(now, temp)) > DISTURBANCE_BAND
        if not disturbance:
            self.model.update(now, temp, slope, outside)

    def insights(self, target: float | None, demand: float) -> dict[str, Any]:
        """Learned model + comfort statistics for the UI (see insights.py)."""
        model = self.model
        comfort = self.comfort.stats()
        out: dict[str, Any] = {
            "comfort_in_band_24h": comfort["in_band"],
            "comfort_rms_24h": comfort["rms"],
            "comfort_mean_24h": comfort["mean"],
            "comfort_samples": comfort["samples"],
            "model_updates": model.updates,
            "model_ready": model.updates >= MIN_UPDATES_FOR_FORECAST,
            "model_time_constant_h": round(model.time_constant_h, 1),
            "model_heating_rate": round(model.heating_rate, 2),
            "model_foreign_heat": round(model.foreign_heat, 2),
            "model_confidence": model.confidence(),
            "model_rmse": None if model.rmse is None else round(model.rmse, 3),
            "model_demand": None,
            "model_forecast_3h": None,
            "model_forecast": None,
            "model_pred_error": None if self.skill.rmse_model is None else round(self.skill.rmse_model, 2),
            "trend_pred_error": None if self.skill.rmse_trend is None else round(self.skill.rmse_trend, 2),
            "model_skill": self.skill.skill(),
            "model_skill_samples": self.skill.samples,
        }
        temp = self.trend.last
        outside = self._outside_filtered
        if out["model_ready"] and temp is not None and outside is not None:
            if target is not None:
                out["model_demand"] = model.steady_demand(target, outside)
            scenarios = {
                "hold": model.forecast(temp, outside, demand),
                "off": model.forecast(temp, outside, 0.0),
                "full": model.forecast(temp, outside, 100.0),
            }
            out["model_forecast"] = scenarios
            out["model_forecast_3h"] = next(v for m, v in scenarios["hold"] if m == 180)
        return out

    def _supervise_supply(self, now: float, demand: float, error: float, slope: float) -> None:
        """Detect that the valve is open but no heat arrives (boiler off)."""
        if demand >= 80.0 and error > 0.5:
            if self._saturated_since is None:
                self._saturated_since = now
            elif now - self._saturated_since > 3 * 3600 and slope <= 0.05:
                if not self.no_heat_supply:
                    self.no_heat_supply = True
        else:
            self._saturated_since = None
        if self.no_heat_supply and (slope > 0.2 or demand < 50.0):
            self.no_heat_supply = False
            self._saturated_since = None

    def _learn_feed_forward(
        self,
        dt: float,
        target: float,
        demand: float,
        error: float,
        slope: float,
        ff_term: float,
    ) -> None:
        """Learn % demand per K indoor/outdoor difference in quiet phases."""
        s = self.settings
        if s.ka > 0 or not s.adaptive_ff:
            return
        outside = self._outside_filtered
        if outside is None or self.no_heat_supply:
            return
        delta = target - outside
        if delta < 5.0:
            return  # too warm outside, the ratio is meaningless
        if abs(error) > 0.25 or abs(slope) > 0.15 or demand <= 0.0 or demand >= 100.0:
            return
        observed = clamp(demand / delta, 0.0, 10.0)
        if self.ff_coeff is None:
            # Start conservatively at half of what is observed; the integral
            # keeps the rest so the output stays continuous.
            new_coeff = observed * 0.5
        else:
            alpha = clamp(dt / s.profile.ff_learn_tau_s, 0.0, 0.2)
            new_coeff = self.ff_coeff + alpha * (observed - self.ff_coeff)
        new_ff = new_coeff * delta
        # Bumpless: move the same amount out of the integral.
        self.integral = clamp(self.integral - (new_ff - ff_term), INTEGRAL_MIN, INTEGRAL_MAX)
        self.ff_coeff = new_coeff


# --------------------------------------------------------------------------
# Output stage: demand -> valve opening
# --------------------------------------------------------------------------


def demand_to_opening(
    demand: float,
    max_opening: int,
    *,
    share: float = 1.0,
    min_opening: int = 0,
    close_below: float = 2.0,
) -> int:
    """Map a room demand (0-100 %) to a TRV opening degree (0-100 %).

    ``max_opening`` is the configured valve step (e.g. 40 % for step 2),
    ``share`` weights this circuit within the room and ``min_opening`` is the
    opening at which the valve actually starts to pass water.
    """
    if max_opening <= 0:
        return 0
    effective = clamp(demand * clamp(share, 0.0, 2.0), 0.0, 100.0)
    if effective < close_below:
        return 0
    low = clamp(min_opening, 0, max_opening)
    opening = low + (max_opening - low) * effective / 100.0
    return int(round(clamp(opening, 1 if low == 0 else low, max_opening)))


def pwm_on_seconds(demand: float, period_s: float, min_switch_s: float = 300.0) -> float:
    """Return the on-time within a PWM period for a demand in percent."""
    on = clamp(demand, 0.0, 100.0) / 100.0 * period_s
    if on < min_switch_s:
        return 0.0
    if period_s - on < min_switch_s:
        return period_s
    return on
