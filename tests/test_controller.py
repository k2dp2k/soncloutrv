"""Unit tests for the room controller (no Home Assistant needed)."""
from __future__ import annotations

import pytest

from custom_components.soncloutrv.controller import (
    CONTROL_MODE_BINARY,
    ControllerSettings,
    RoomController,
    TemperatureTrend,
    demand_to_opening,
    is_legacy_default_gains,
    pwm_on_seconds,
)


def test_trend_slope_and_hold():
    trend = TemperatureTrend(3600)
    # 0.1 K steps every 12 minutes -> 0.5 K/h
    for i in range(6):
        trend.add(i * 720.0, 20.0 + i * 0.1)
    value, slope = trend.estimate(3600.0)
    assert 0.3 < slope < 0.7
    assert abs(value - 20.5) <= 0.15
    # held value without new reports -> slope decays towards 0
    _, slope_later = trend.estimate(3 * 3600.0)
    assert abs(slope_later) < 0.05


def test_integral_is_kept_at_setpoint():
    """The old controller decayed the integral near the set-point (limit cycle)."""
    ctrl = RoomController("r")
    ctrl.integral = 30.0
    now = 0.0
    for _ in range(20):
        ctrl.add_temperature(now, 21.5)
        res = ctrl.compute(now, 21.5)
        now += 900
    assert res.demand > 25.0
    assert abs(ctrl.integral - 30.0) < 1.0


def test_prediction_closes_before_overshoot():
    ctrl = RoomController("r")
    ctrl.integral = 20.0
    # rising 0.6 K/h, still 0.2 K below target
    for i in range(7):
        ctrl.add_temperature(i * 600.0, 20.7 + i * 0.1)
    res = ctrl.compute(3600.0, 21.5)
    assert res.predicted_error < res.error
    no_pred = RoomController("r2", settings=ControllerSettings(horizon_s=0))
    no_pred.integral = 20.0
    for i in range(7):
        no_pred.add_temperature(i * 600.0, 20.7 + i * 0.1)
    res2 = no_pred.compute(3600.0, 21.5)
    assert res.demand < res2.demand


def test_anti_windup_and_no_supply():
    ctrl = RoomController("r")
    now = 0.0
    for _ in range(40):  # 10 h cold, valve saturated, no temperature rise
        ctrl.add_temperature(now, 18.0)
        ctrl.compute(now, 21.5)
        now += 900
    assert ctrl.integral <= 100.0
    assert ctrl.no_heat_supply is True


def test_overtemperature_cutoff():
    ctrl = RoomController("r")
    ctrl.integral = 60.0
    for i in range(4):
        ctrl.add_temperature(i * 900.0, 22.3)
    res = ctrl.compute(3600.0, 21.5)
    assert res.demand == 0.0
    assert res.reason == "over_temperature"


def test_cutoff_unlearns_positive_integral_but_not_below_zero():
    """Summer / sun: a high integral is reduced, but never driven far negative."""
    ctrl = RoomController("r")
    ctrl.integral = 60.0
    now = 0.0
    for _ in range(8):  # 2 h at +0.8 K
        ctrl.add_temperature(now, 22.3)
        ctrl.compute(now, 21.5)
        now += 900
    assert ctrl.integral < 60.0
    # weeks of over-temperature (heating left on in summer)
    for _ in range(4 * 24 * 14):
        ctrl.add_temperature(now, 24.0)
        res = ctrl.compute(now, 21.5)
        now += 900
    assert res.demand == 0.0
    assert ctrl.integral >= -0.01
    # a normal winter day afterwards starts from a neutral integral: the room
    # cools down at a realistic 0.3 K/h and the valve opens below the target
    temp = 24.0
    while temp > 20.9:
        temp -= 0.075
        ctrl.add_temperature(now, round(temp, 2))
        res = ctrl.compute(now, 21.5)
        now += 900
    assert res.demand > 0


def test_rate_limiter_ignores_drafts_but_follows_real_cooling():
    """Screed floors cannot move the air faster than ~0.8 K/h."""
    ctrl = RoomController("r")
    ctrl.integral = 10.0
    now = 0.0
    for _ in range(8):
        ctrl.add_temperature(now, 21.5)
        ctrl.compute(now, 21.5)
        now += 900
    integral = ctrl.integral
    # a draft: the air drops by 2 K within one cycle
    ctrl.add_temperature(now - 300, 19.5)
    res = ctrl.compute(now, 21.5)
    assert res.disturbance is True
    assert res.temperature == 21.5 - 0.05  # a draft: 0.2 K/h * 15 min
    assert res.demand < 30.0  # the old controller asked for ~85 %
    assert ctrl.integral == integral  # nothing learned from the draft
    # the air recovers by itself -> back to normal
    ctrl.add_temperature(now + 600, 21.5)
    res = ctrl.compute(now + 900, 21.5)
    assert res.disturbance is False
    # a radiator profile is not limited
    rad = RoomController("x", settings=ControllerSettings(heating_type="radiator"))
    rad.add_temperature(0, 21.5)
    rad.compute(0, 21.5)
    rad.add_temperature(300, 19.5)
    assert abs(rad.compute(600, 21.5).temperature - 19.5) <= 0.15  # trend smoothing only


def test_stale_integral_is_unlearned_while_room_stays_warm():
    """Neighbours heat the room: the closed valve must not keep a high integral."""
    ctrl = RoomController("r")
    ctrl.integral = 13.0
    now = 0.0
    for _ in range(4 * 12):  # 12 h at +1.2 K, valve shut
        ctrl.add_temperature(now, 23.7)
        res = ctrl.compute(now, 22.5)
        now += 900
    assert res.demand == 0.0
    assert ctrl.integral < 3.0
    assert ctrl.integral >= 0.0


def test_binary_mode_hysteresis():
    ctrl = RoomController("r", settings=ControllerSettings(hysteresis=0.3))
    ctrl.add_temperature(0, 20.0)
    assert ctrl.compute(0, 21.5, mode=CONTROL_MODE_BINARY).demand == 100.0
    ctrl.add_temperature(3600, 21.6)
    # inside band -> keep state
    assert ctrl.compute(3600, 21.5, mode=CONTROL_MODE_BINARY).demand == 100.0


def test_feed_forward_learning_is_bumpless():
    ctrl = RoomController("r")
    ctrl.integral = 40.0
    ctrl.add_outside_temperature(0, 1.5)
    now = 0.0
    last_demand = None
    for _ in range(12):
        ctrl.add_temperature(now, 21.5)
        res = ctrl.compute(now, 21.5)
        if last_demand is not None:
            assert abs(res.demand - last_demand) < 2.0
        last_demand = res.demand
        now += 900
    assert ctrl.ff_coeff is not None and ctrl.ff_coeff > 0


def test_persistence_roundtrip():
    ctrl = RoomController("r")
    ctrl.integral = 12.3
    ctrl.ff_coeff = 1.5
    other = RoomController("r")
    other.restore(ctrl.as_dict())
    assert other.integral == 12.3 and other.ff_coeff == 1.5
    other.restore({"integral": "garbage", "ff_coeff": "x"})
    assert other.integral == 0.0 and other.ff_coeff is None
    # a stored value from an older version is clamped into the new bounds
    other.restore({"integral": -50.0, "ff_coeff": None})
    assert other.integral == -25.0


def test_demand_to_opening():
    assert demand_to_opening(0, 40) == 0
    assert demand_to_opening(1.0, 40) == 0
    assert demand_to_opening(100, 40) == 40
    assert demand_to_opening(50, 40) == 20
    assert demand_to_opening(5, 40, min_opening=8) >= 8
    assert demand_to_opening(50, 0) == 0
    assert demand_to_opening(80, 40, share=2.0) == 40


def test_pwm_on_seconds():
    assert pwm_on_seconds(0, 3600) == 0
    assert pwm_on_seconds(5, 3600) == 0  # below minimum switching time
    assert pwm_on_seconds(50, 3600) == 1800
    assert pwm_on_seconds(95, 3600) == 3600


def test_legacy_gain_detection():
    assert is_legacy_default_gains(10.0, 0.005, 0.0)
    assert is_legacy_default_gains(20, 0.01, 500)
    assert not is_legacy_default_gains(15.0, 0.002, 0.0)


def _settled(target: float = 22.2, integral: float = 8.0) -> tuple[RoomController, float]:
    ctrl = RoomController("r")
    ctrl.integral = integral
    now = 0.0
    for _ in range(8):
        ctrl.add_temperature(now, target)
        ctrl.compute(now, target)
        now += 900
    return ctrl, now - 900  # time of the last control step


def test_long_draft_does_not_heat_against_the_open_window():
    """26.11.2026: bedroom window open for 2 h, living room air 2 K down.

    The old limiter followed the draft with 0.8 K/h: 30 % demand after an
    hour, 66 % at the end, and the room 0.9 K too warm for the rest of the
    day. The air came back by itself within an hour after the window closed.
    """
    ctrl, now = _settled()
    base = ctrl.last_result.demand
    demands = []
    for k in range(8):  # 2 h
        now += 900
        ctrl.add_temperature(now - 600, 21.0)
        ctrl.add_temperature(now - 300, 20.2)
        res = ctrl.compute(now, 22.2)
        demands.append(res.demand)
        assert res.disturbance is True
    assert res.temperature == pytest.approx(22.2 - 0.4, abs=0.01)  # 0.2 K/h for 2 h
    assert max(demands) < base + 12.0
    assert ctrl.integral == 8.0  # nothing learned from the draft
    # window closed, the air is back -> normal control without a kick
    now += 900
    ctrl.add_temperature(now - 300, 22.0)
    res = ctrl.compute(now, 22.2)
    assert res.disturbance is False
    assert res.demand < base + 12.0


def test_draft_that_never_ends_is_a_real_deficit_after_three_hours():
    ctrl, now = _settled()
    for _ in range(12):  # 3 h of draft
        now += 900
        ctrl.add_temperature(now - 300, 20.2)
        res = ctrl.compute(now, 22.2)
    assert res.temperature == pytest.approx(22.2 - 0.6, abs=0.01)
    for _ in range(4):  # from now on with max_air_rate (0.8 K/h)
        now += 900
        ctrl.add_temperature(now - 300, 20.2)
        res = ctrl.compute(now, 22.2)
    assert res.temperature == pytest.approx(22.2 - 0.6 - 0.8, abs=0.01)
    assert res.demand > 40.0


def test_room_that_really_cools_is_not_a_draft():
    """Boiler off / set-back: the air falls by 1 K/h, not within minutes."""
    ctrl, now = _settled()
    temp = 22.2
    for _ in range(8):
        for _ in range(15):
            now += 60
            temp -= 1.0 / 60
            ctrl.add_temperature(now, temp)
        res = ctrl.compute(now, 22.2)
    # followed with the full 0.8 K/h as before (a draft would give 21.8)
    assert res.temperature < 20.8
    assert res.demand > 40.0


def _cycles(ctrl: RoomController, start: float, hours: float, target: float, temp) -> float:
    """15 min control cycles; ``temp`` is a function of the hours passed."""
    t = start
    for i in range(int(hours * 4)):
        t = start + i * 900.0
        ctrl.add_temperature(t, temp(i / 4))
        ctrl.compute(t, target)
    return t + 900.0


def test_heat_up_does_not_wind_up_the_integral():
    """30.12.2026: target 21.0 -> 21.5, the room follows after two hours."""
    ctrl = RoomController("r")
    ctrl.integral = 5.0
    t = _cycles(ctrl, 0.0, 4, 21.0, lambda h: 21.0)
    before = ctrl.integral
    t = _cycles(ctrl, t, 3, 21.5, lambda h: 21.0 + 0.2 * h)
    assert ctrl.last_result.demand > 0
    assert ctrl.integral - before < 1.5  # was about +5


def test_room_that_does_not_follow_the_new_target_is_learned():
    ctrl = RoomController("r")
    ctrl.integral = 5.0
    t = _cycles(ctrl, 0.0, 4, 21.0, lambda h: 21.0)
    before = ctrl.integral
    _cycles(ctrl, t, 8, 21.5, lambda h: 21.0)
    assert ctrl.integral - before > 10.0
    assert ctrl.setpoint_transition is None  # ramp finished


def test_coasting_after_a_set_back_unlearns_nothing():
    ctrl = RoomController("r")
    ctrl.integral = 8.0
    t = _cycles(ctrl, 0.0, 4, 22.2, lambda h: 22.2)
    before = ctrl.integral
    samples = ctrl.comfort.stats()["samples"]
    t = _cycles(ctrl, t, 24, 21.0, lambda h: 22.2 - 0.03 * h)
    assert ctrl.setpoint_transition == "coast"
    assert ctrl.integral == pytest.approx(before)
    assert ctrl.last_result.demand == 0.0
    assert ctrl.comfort.stats()["samples"] <= samples + 1  # intended, not bad control
    # still too warm after two days: that is foreign heat, learn again
    _cycles(ctrl, t, 30, 21.0, lambda h: 21.5)
    assert ctrl.setpoint_transition is None
    assert ctrl.integral < before


def test_large_step_does_not_open_fully_for_hours():
    ctrl = RoomController("r")
    ctrl.integral = 5.0
    t = _cycles(ctrl, 0.0, 4, 18.0, lambda h: 18.0)
    _cycles(ctrl, t, 1, 22.2, lambda h: 18.0)
    assert 30.0 < ctrl.last_result.demand < 60.0  # 100 % without the ramp


def test_room_model_learns_while_switched_off():
    ctrl = RoomController("r")
    for i in range(48):
        t = i * 900.0
        ctrl.add_outside_temperature(t, 5.0)
        ctrl.add_temperature(t, 22.0 - 0.01 * i)
        ctrl.model.track_input(t, 0.0)
        ctrl.observe_idle(t)
    assert ctrl.model.updates == 48
    assert ctrl.comfort.stats()["samples"] == 0


def test_room_model_ignores_the_heat_of_another_heater():
    ctrl = RoomController("r")
    ctrl.add_outside_temperature(0.0, 5.0)
    ctrl.other_heat_until = 3600.0
    _cycles(ctrl, 0.0, 1, 21.0, lambda h: 21.0)
    assert ctrl.model.updates == 0
    _cycles(ctrl, 3600.0, 1, 21.0, lambda h: 21.0)
    assert ctrl.model.updates == 4
