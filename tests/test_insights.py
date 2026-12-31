"""Learned room model and control quality statistics."""
from __future__ import annotations

import math
import random

from custom_components.soncloutrv.controller import RoomController
from custom_components.soncloutrv.insights import MODEL_VERSION, ComfortTracker, ThermalModel


def _drive(model: ThermalModel, *, a: float, b: float, c: float, days: int, heat: bool, seed: int = 1):
    """Simulate dT/dt = a (Tout - T) + b u_f + c and feed the model."""
    random.seed(seed)
    temp, uf, t = 21.0, 0.0, 0.0
    dt_h = 0.25
    k = 1.0 - math.exp(-dt_h / model.floor_lag_h)
    for step in range(int(days * 96)):
        outside = 5.0 + 5.0 * math.sin(2 * math.pi * step / 96)
        u = (0.6 if (step // 24) % 2 else 0.1) if heat else 0.0
        slope = a * (outside - temp) + b * uf + c
        model.track_input(t, u * 100)
        model.update(t, temp, slope + random.gauss(0, 0.02), outside)
        uf += k * (u - uf)
        temp += dt_h * slope
        t += dt_h * 3600
    return temp, outside


def test_model_identifies_a_known_room():
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.05, b=2.0, c=0.15, days=10, heat=True)
    assert 15 < model.time_constant_h < 25  # true 20 h
    assert 1.6 < model.heating_rate < 2.4  # true 2.0 K/h
    assert 0.05 < model.foreign_heat < 0.25  # true 0.15 K/h
    conf = model.confidence()
    assert conf["a"] > 0.5 and conf["b"] > 0.5
    assert model.updates >= 900


def test_shut_valve_keeps_heating_rate_uncertain():
    """October: the valve is closed, b cannot be learned - the model admits it."""
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.04, b=2.0, c=0.3, days=10, heat=False)
    assert model.confidence()["b"] < 0.2
    assert model.steady_demand(22.0, 5.0) is not None
    # bounded covariance: no blow-up without excitation
    assert all(math.isfinite(x) and abs(x) < 10 for row in model.p for x in row)


def _steady_warm_room(model: ThermalModel, *, days: float, temp: float = 23.5, seed: int = 3) -> float:
    """Bedroom of v2.6: valve always shut, held 1 K above target by the
    neighbours, outside 10 -> -5 C. Returns the last outside temperature."""
    random.seed(seed)
    outside = 0.0
    for step in range(int(days * 96)):
        t = step * 900.0
        day = t / 86400
        outside = 5.0 + 5.0 * math.sin(2 * math.pi * (day - 0.375)) - 0.5 * day
        model.track_input(t, 0.0)
        model.update(t, temp + random.gauss(0, 0.05), random.gauss(0, 0.05), outside)
    return outside


def test_steady_room_with_shut_valve_does_not_drift():
    """Loss a and foreign heat c are collinear behind a shut valve. Clamping
    a alone let c drift to -1.9 K/h (real bedroom: 3 h forecast 17.4 C)."""
    model = ThermalModel(floor_lag_h=2.0)
    outside = _steady_warm_room(model, days=10)
    assert abs(model.predict(23.5, outside, 0.0, 3.0) - 23.5) < 0.3
    assert model.rmse is not None and model.rmse < 0.15
    a, _, c = model.theta
    # steady state: a (Tout - T) + c ~ 0
    assert abs(a * (outside - 23.5) + c) < 0.1


def test_diverged_model_recovers():
    """The real bedroom model of v2.6.2 relearns within two days."""
    model = ThermalModel(floor_lag_h=2.0)
    model.restore(
        {
            "v": MODEL_VERSION,
            "theta": [0.005, 1.0, -1.932694],
            "p": [[0.00009427, 0, 0.00169661], [0, 4, 0], [0.00169661, 0, 0.03167369]],
            "u_f": 0,
            "updates": 2091,
            "rmse": 1.6067,
        }
    )
    assert model.predict(23.5, 0.1, 0.0, 3.0) < 18.0  # the broken state
    outside = _steady_warm_room(model, days=3)
    assert abs(model.predict(23.5, outside, 0.0, 3.0) - 23.5) < 0.3


def test_single_outlier_does_not_reopen_the_covariance():
    """A shower or cooking peak must not make a settled model relearn."""
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.05, b=2.0, c=0.15, days=10, heat=True)
    before = [model.p[i][i] for i in range(3)]
    theta = list(model.theta)
    model.update(1e7, 21.0, 1.9, 5.0)  # one wild slope
    assert all(model.p[i][i] <= before[i] * 1.01 for i in range(3))
    assert all(abs(model.theta[i] - theta[i]) < 0.2 for i in range(3))


def test_old_model_also_restarts_the_skill_statistics():
    ctrl = RoomController(key="Schlafzimmer")
    ctrl.restore(
        {
            "integral": 3.0,
            "ff_coeff": 0.5,
            "model": {"v": 1, "theta": [0.005, 1.0, -1.9], "p": [[1, 0, 0], [0, 1, 0], [0, 0, 1]], "updates": 2000},
            "skill": {"m": 0.96, "t": 0.006, "n": 1906},
        }
    )
    assert ctrl.integral == 3.0 and ctrl.ff_coeff == 0.5  # learned demand is kept
    assert ctrl.model.updates == 0 and ctrl.skill.samples == 0


def test_models_of_older_versions_are_relearnt():
    model = ThermalModel(floor_lag_h=2.0)
    model.restore({"v": 1, "theta": [0.005, 1.0, -1.9], "p": [[1, 0, 0], [0, 1, 0], [0, 0, 1]], "updates": 2000})
    assert model.updates == 0 and model.theta[2] == 0.0


def test_forecast_scenarios_are_ordered():
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.05, b=2.0, c=0.1, days=5, heat=True)
    hold = model.forecast(21.0, 5.0, 30.0)
    off = model.forecast(21.0, 5.0, 0.0)
    full = model.forecast(21.0, 5.0, 100.0)
    assert hold[0] == [0, 21.0] and len(hold) == 13  # every 30 min for 6 h
    assert off[-1][1] < hold[-1][1] < full[-1][1]
    assert off[-1][1] < 21.0  # cools down without heating at 5 °C outside


def test_model_persistence_roundtrip_and_garbage():
    model = ThermalModel()
    _drive(model, a=0.05, b=2.0, c=0.1, days=2, heat=True)
    data = model.as_dict()
    other = ThermalModel()
    other.restore(data)
    assert other.theta == data["theta"] and other.updates == model.updates
    other.restore({"v": MODEL_VERSION, "theta": ["x"], "p": []})
    assert other.updates == model.updates  # garbage is ignored
    other.restore({"v": 99})  # unknown version is ignored


def test_comfort_tracker_rolling_24h():
    tracker = ComfortTracker()
    for i in range(200):
        tracker.add(i * 900.0, 0.1 if i % 4 else 0.6)
    stats = tracker.stats()
    assert stats["samples"] == 96
    assert stats["in_band"] == 75.0
    assert 0.2 < stats["rms"] < 0.4
    other = ComfortTracker()
    other.restore(tracker.as_dict())
    assert other.stats() == stats


def test_controller_persists_model_and_comfort():
    ctrl = RoomController("r")
    ctrl.add_outside_temperature(0, 5.0)
    now = 0.0
    for i in range(200):
        ctrl.add_temperature(now, 21.5 + 0.1 * math.sin(i / 10))
        res = ctrl.compute(now, 21.5)
        ctrl.model.track_input(now, res.demand)
        now += 900
    assert ctrl.model.updates > 96
    info = ctrl.insights(21.5, 20.0)
    assert info["model_ready"] is True
    assert info["comfort_in_band_24h"] == 100.0
    assert set(info["model_forecast"]) == {"hold", "off", "full"}
    assert info["model_skill_samples"] >= 48 and info["model_skill"] is not None
    assert info["model_pred_error"] is not None and info["trend_pred_error"] is not None
    other = RoomController("r")
    other.restore(ctrl.as_dict())
    assert other.model.updates == ctrl.model.updates
    assert other.comfort.stats() == ctrl.comfort.stats()
    assert abs(other.skill.skill() - ctrl.skill.skill()) <= 5  # rounded on save
    other.reset_learning()
    assert other.model.updates == 0 and other.comfort.stats()["samples"] == 0
    assert other.skill.samples == 0


def test_skill_tracker_scores_due_predictions():
    from custom_components.soncloutrv.insights import SkillTracker

    skill = SkillTracker()
    now = 0.0
    for _ in range(60):
        # model is 0.05 K off, trend 0.2 K
        skill.resolve(now, 21.0)
        skill.add(now, now + 2700, 21.05, 21.2)
        now += 900
    assert skill.samples >= SkillTracker.MIN_SAMPLES
    assert abs(skill.rmse_model - 0.05) < 1e-6 and abs(skill.rmse_trend - 0.2) < 1e-6
    assert skill.skill() == 75
    skill.discard_pending()
    assert skill.pending == []
    other = SkillTracker()
    other.restore(skill.as_dict())
    assert other.skill() == 75
    other.restore({"m": -1, "t": 0.1, "n": 5})  # garbage is ignored
    assert other.skill() == 75


def test_skill_tracker_drops_late_predictions():
    from custom_components.soncloutrv.insights import SkillTracker

    skill = SkillTracker()
    skill.add(0, 2700, 21.0, 21.0)
    skill.resolve(2700 + 3 * 3600, 25.0)  # controller paused for hours
    assert skill.samples == 0 and skill.pending == []


def test_model_predict_matches_forecast():
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.05, b=2.0, c=0.1, days=3, heat=True)
    fc = model.forecast(21.0, 5.0, 40.0)
    assert abs(model.predict(21.0, 5.0, 40.0, 3.0) - next(v for m, v in fc if m == 180)) < 0.01


def test_airing_barely_moves_a_trained_model():
    """31.12.2026: one airing pushed the time constant to its limit."""
    model = ThermalModel(floor_lag_h=2.0)
    temp, outside = _drive(model, a=0.01, b=1.0, c=0.05, days=10, heat=True)
    before = model.predict(temp, outside, 0.0, 24.0)
    t = 10 * 86400.0
    for i, slope in enumerate((-1.5, -1.9, -0.8, 1.2, 1.0, 0.6)):
        model.update(t + i * 900.0, temp, slope, outside)
    assert abs(model.predict(temp, outside, 0.0, 24.0) - before) < 0.4


def test_room_slower_than_200_hours_is_identified():
    model = ThermalModel(floor_lag_h=2.0)
    _drive(model, a=0.003, b=1.0, c=0.03, days=21, heat=True)
    assert 230 < model.time_constant_h < 480  # true 333 h
