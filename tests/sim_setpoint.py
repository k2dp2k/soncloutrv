"""Setpoint changes: absence with set-back, small steps, night set-back.

Run: python3 tests/sim_setpoint.py [path/to/controller.py ...]

Observed in December 2026: target 22.2 -> 21.0 °C for a few days, then
21.5 °C. The integral treated the heat-up as missing base load (5 ->
13 % within three hours) and the living room stayed 0.3-0.4 K above the
target for six hours.

Scenarios (ClouSet screed model, flat between heated neighbours as in
sim_airing.py, outside 3 °C +- 3 K):

* ``absence``  - 22.2, day 3: 21.0, 3.6 days later 21.5 °C (as observed).
* ``deep``     - the same absence with 18 °C, then 22.2 °C again.
* ``night``    - every night 22-6 h 1.5 K lower.
* ``steady``   - no change. Must be identical.
"""
from __future__ import annotations

import math
import pathlib
import random
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from sim_airing import H_ROOM_OUTSIDE  # noqa: E402
from sim_clouset import DT, Room, Sensor  # noqa: E402
from sim_disturbances import DEFAULT_CONTROLLER, Circuit, load_controller  # noqa: E402

BASE = 22.2
LEAVE, RETURN = 3.0, 6.6  # days


def target(t: float, scenario: str) -> float:
    day, hour = t / 86400, (t % 86400) / 3600
    if scenario == "absence":
        return BASE if day < LEAVE else 21.0 if day < RETURN else 21.5
    if scenario == "deep":
        return 18.0 if LEAVE <= day < RETURN else BASE
    if scenario == "night":
        return BASE - 1.5 if hour >= 22 or hour < 6 else BASE
    return BASE


def run(ctrl_mod, scenario: str, *, days: float = 9.0, seed: int = 3) -> dict:
    random.seed(seed)
    room = Room(t0=BASE, supply=36.0)
    room.h_ro = H_ROOM_OUTSIDE
    room.tf = BASE + 1.0
    sensor = Sensor()
    circuit = Circuit(ctrl_mod)
    circuit.c.integral = 8.0
    over = under = demand = 0.0
    max_over = 0.0
    n = 0
    changed_at = 0.0
    raised = False
    reach: list[float] = []
    last = target(0.0, scenario)
    t = 0.0
    while t < days * 86400:
        goal = target(t, scenario)
        if goal != last:
            changed_at, raised, last = t, goal > last, goal
        t_out = 3.0 + 3.0 * math.sin(2 * math.pi * (t / 86400 - 0.375))
        val, _ = sensor.read(t, room.tr)
        c = circuit.c
        if val is not None:
            c.add_temperature(t, val)
        c.add_outside_temperature(t, t_out)
        if t >= circuit.next_run:
            circuit.next_run = t + c.settings.profile.interval_s
            res = c.compute(t, goal)
            desired = ctrl_mod.demand_to_opening(res.demand, 40)
            if abs(desired - circuit.opening) < 3 and not (desired == 0) != (circuit.opening == 0):
                desired = circuit.opening
            circuit.opening = desired
        room.step(circuit.opening, t_out, 0.0)
        if raised and room.tr >= goal - 0.2:
            reach.append((t - changed_at) / 3600.0)
            raised = False
        if t >= 86400:
            n += 1
            demand += circuit.opening / 40 * 100
            err = room.tr - goal
            # above the target only counts where the heating caused it, not
            # while the room coasts down after a set-back
            if goal >= 21.5 or scenario == "steady":
                over += err > 0.3
                max_over = max(max_over, err)
            under += err < -0.3
        t += DT
    h = DT / 3600.0
    return {
        "h_over": round(over * h, 1),
        "max_over_K": round(max_over, 2),
        "h_under": round(under * h, 1),
        "h_to_reach": round(sum(reach) / len(reach), 1) if reach else None,
        "opening_mean": round(demand / n, 1),
        "I_end": round(circuit.c.integral, 1),
    }


if __name__ == "__main__":
    paths = [pathlib.Path(p) for p in sys.argv[1:]] or [DEFAULT_CONTROLLER]
    mods = [(p, load_controller(p)) for p in paths]
    for scenario in ("absence", "deep", "night", "steady"):
        print(f"\n=== {scenario} ===")
        for path, mod in mods:
            print(f"{str(path)[-40:]:40s}", run(mod, scenario))
