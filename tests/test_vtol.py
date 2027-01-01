"""
Tests for what only a VTOL has: its flight phases, its transitions, its lift
motors in hover, and a separate look at each set of rate gains.
"""

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers.oscillation import OscillationAnalyser
from flightmd_core.analysers.phases import FORWARD, HOVER, TO_FORWARD, TO_HOVER, vtol_phases
from flightmd_core.analysers.vehicle import Vehicle, vtol_rate_gain_names
from flightmd_core.analysers.vtol import VtolAnalyser

STANDARD = Vehicle("px4", "vtol", "standard")
QUADPLANE = Vehicle("ardupilot", "vtol", "standard")
# hover 0-60 s, to forward 60-70 s, forward 70-130 s, to hover 130-138 s, hover to 200 s
FLIGHT = [(0, HOVER), (60, TO_FORWARD), (70, FORWARD), (130, TO_HOVER), (138, HOVER)]


def status_of(states) -> pd.DataFrame:
    """vehicle_status the way PX4 logs it, armed throughout, from (start_s, state)."""
    return pd.DataFrame({
        "timestamp": [int(t * 1e6) for t, _ in states],
        "arming_state": 2,
        "is_vtol": True,
        "vehicle_type": [2 if s == FORWARD else 1 for _, s in states],
        "in_transition_mode": [s in (TO_FORWARD, TO_HOVER) for _, s in states],
        "in_transition_to_fw": [s == TO_FORWARD for _, s in states],
    })


def flight(states=FLIGHT, seconds=200, **topics) -> dict:
    t = np.arange(0, seconds, 0.1)
    return {
        "vehicle_status": status_of(states),
        "vehicle_local_position": pd.DataFrame({"timestamp": (t * 1e6).astype(int), "z": -30.0}),
        **topics,
    }


def run(topics, vehicle=STANDARD, params=None):
    a = VtolAnalyser()
    a.vehicle = vehicle
    result = a.safe_analyse(topics, params or {})
    assert result.skip_reason is None, result.skip_reason
    return result


# phases

# covers: HLR-ANL-028, LLR-ANL-119
def test_phases_from_px4_status():
    vp = vtol_phases({"vehicle_status": status_of(FLIGHT)}, STANDARD)
    assert [(s, a / 1e6) for s, a, _ in vp.runs] == [(s, float(t)) for t, s in FLIGHT]
    at = np.array([10, 65, 100, 135, 139, 150]) * 1e6
    assert vp.mask(at, HOVER).tolist() == [True, False, False, False, True, True]
    assert vp.mask(at, TO_FORWARD, TO_HOVER).tolist() == [False, True, False, True, False, False]
    # 2 s after the transition the lift motors are up to speed
    assert vp.settled_hover(at).tolist() == [True, False, False, False, False, True]


# covers: HLR-ANL-028, LLR-ANL-119
def test_only_a_vtol_has_phases():
    status = status_of(FLIGHT).assign(is_vtol=False)
    assert vtol_phases({"vehicle_status": status}, Vehicle("px4", "multirotor")) is None
    assert vtol_phases({}, STANDARD) is None
    assert vtol_phases({"vehicle_status": status_of([(0, HOVER)])[["timestamp", "arming_state"]]}, STANDARD) is None


# covers: HLR-ANL-028, LLR-ANL-122
def test_seconds_per_phase():
    v = run(flight()).vtol
    assert (v.hover_s, v.forward_s, v.transition_s) == pytest.approx((121.9, 60.0, 18.0), abs=0.2)
    assert [p.phase for p in v.phases] == ["hover", "to_forward", "forward", "to_hover", "hover"]


# covers: LLR-ANL-122
def test_a_log_that_never_says_is_skipped():
    a = VtolAnalyser()
    a.vehicle = QUADPLANE
    topics = {"vehicle_status": pd.DataFrame({"timestamp": [0, 1], "arming_state": [2, 2]})}
    assert "does not say" in a.safe_analyse(topics, {}).skip_reason


# transitions

def height_and_speed(dip_m=0.0):
    t = np.arange(0, 200, 0.1)
    z = np.full(len(t), -30.0)
    z[(t > 62) & (t < 66)] += dip_m
    speed = np.interp(t, [0, 60, 70, 130, 138, 200], [1, 1, 18, 18, 2, 2])
    return {
        "vehicle_local_position": pd.DataFrame({"timestamp": (t * 1e6).astype(int), "z": z}),
        "airspeed_validated": pd.DataFrame({"timestamp": (t * 1e6).astype(int), "calibrated_airspeed_m_s": speed}),
    }


# covers: HLR-ANL-029, LLR-ANL-123, LLR-ANL-124
def test_transition_numbers():
    there, back = run(flight(**height_and_speed(dip_m=4.0))).vtol.transitions
    assert (there.direction, there.outcome, there.duration_s) == ("to_forward", "completed", 10.0)
    assert there.height_lost_m == 4.0
    assert there.airspeed_start_ms == pytest.approx(1.0, abs=0.2)
    assert there.airspeed_reached_ms == pytest.approx(18.0, abs=0.2)
    assert (back.direction, back.outcome, back.duration_s) == ("to_hover", "completed", 8.0)
    assert back.height_lost_m == 0.0
    assert back.airspeed_reached_ms is None


# covers: HLR-ANL-029, LLR-ANL-124
def test_what_the_log_lacks_is_named_not_guessed():
    topics = flight()
    del topics["vehicle_local_position"]
    topics["sensor_accel"] = pd.DataFrame({"timestamp": [0, 200_000_000]})
    v = run(topics).vtol
    assert all(t.height_lost_m is None and t.airspeed_reached_ms is None for t in v.transitions)
    assert v.motors == [] and v.hover_current_a is None
    text = " ".join(v.not_available)
    for what in ("Height lost", "Airspeed", "Motor outputs", "Battery sag"):
        assert what in text


# covers: LLR-ANL-123, LLR-ANL-124
def test_a_change_without_a_transition_has_no_duration():
    v = run(flight([(0, HOVER), (60, FORWARD), (130, HOVER)])).vtol
    assert [(t.direction, t.outcome, t.duration_s, t.height_lost_m) for t in v.transitions] == [
        ("to_forward", "completed", None, None), ("to_hover", "completed", None, None)]
    assert any("only records the change" in line for line in v.not_available)


# covers: LLR-ANL-123
def test_help_from_the_lift_motors_in_forward_flight_is_not_a_transition():
    v = run(flight([(0, HOVER), (60, TO_FORWARD), (70, FORWARD), (100, TO_FORWARD), (103, FORWARD)])).vtol
    assert len(v.transitions) == 1


def message(t_s, text):
    return pd.DataFrame({"timestamp": [int(t_s * 1e6)], "text": [text]})


ABORTED = [(0, HOVER), (60, TO_FORWARD), (75, HOVER)]


# covers: HLR-ANL-029, LLR-ANL-125
@pytest.mark.parametrize("text", [
    "Transition failed, exceeded time limit", "Quadchute: transition timeout", "Quad-chute triggered"])
def test_failed_transition(text):
    result = run(flight(ABORTED, log_messages=message(75.0, text)))
    assert result.vtol.transitions[0].outcome == "failed"
    [f] = result.findings
    assert (f.kind, f.severity.value) == ("vtol.transition_failed", "critical")
    assert f.t_start_s == 60.0


# covers: HLR-ANL-029, LLR-ANL-125
def test_aborted_transition_is_not_called_a_failure():
    result = run(flight(ABORTED, log_messages=message(20.0, "Quadchute: loss of altitude")))
    assert result.vtol.transitions[0].outcome == "aborted"
    assert [(f.kind, f.severity.value) for f in result.findings] == [("vtol.transition_aborted", "info")]


# covers: LLR-ANL-125
def test_failure_flag_of_px4():
    flag = pd.DataFrame({"timestamp": [0, 74_500_000], "fixed_wing_system_failure": [False, True]})
    assert run(flight(ABORTED, vtol_vehicle_status=flag)).vtol.transitions[0].outcome == "failed"


# covers: LLR-ANL-123
def test_log_that_ends_in_a_transition():
    [t] = run(flight([(0, HOVER), (195, TO_FORWARD)])).vtol.transitions
    assert (t.outcome, t.duration_s) == ("unfinished", None)


# lift motors

def motor_outputs(levels, full=None):
    """control[i] at 50 Hz; full = (motor index, start_s, end_s) at the limit."""
    t = np.arange(0, 200, 0.02)
    df = pd.DataFrame({"timestamp": (t * 1e6).astype(int), **{f"control[{i}]": v for i, v in enumerate(levels)}})
    if full:
        i, a, b = full
        df.loc[(t >= a) & (t < b), f"control[{i}]"] = 1.0
    return df


# covers: HLR-ANL-029, LLR-ANL-126
def test_motor_headroom_in_hover_leaves_the_pusher_out():
    motors = run(flight(actuator_motors=motor_outputs([0.5, 0.5, 0.6, 0.6, 0.0]))).vtol.motors
    assert [(m.motor, m.output_median_pct, m.headroom_pct) for m in motors] == [
        (1, 50.0, 50.0), (2, 50.0, 50.0), (3, 60.0, 40.0), (4, 60.0, 40.0)]


# covers: HLR-ANL-029, LLR-ANL-126
@pytest.mark.parametrize("full, kinds", [
    ((1, 20, 21.5), ["vtol.motor_saturation"]),
    ((1, 20, 20.6), []),            # a short burst to hold attitude
    ((1, 64, 69), []),              # in the transition
])
def test_motor_at_its_limit(full, kinds):
    result = run(flight(actuator_motors=motor_outputs([0.5] * 4, full)))
    assert [f.kind for f in result.findings] == kinds
    if kinds:
        assert "Lift Motor 2" in result.findings[0].title
        assert result.vtol.motors[1].at_limit_s == pytest.approx(1.5, abs=0.05)


# battery

# covers: HLR-ANL-029, LLR-ANL-127
def test_hover_sag_from_pack_resistance():
    """40 A in hover, 10 A on the wing, 30 mohm and 6 cells: 0.2 V per cell."""
    t = np.arange(0, 200, 0.2)
    amps = np.where((t >= 73) & (t < 127), 10.0, 40.0)
    battery = pd.DataFrame({"timestamp": (t * 1e6).astype(int), "current_a": amps,
                            "voltage_v": 25.0 - 0.002 * t - 0.030 * amps, "cell_count": 6})
    v = run(flight(battery_status=battery)).vtol
    assert v.hover_current_a == 40.0
    assert v.hover_sag_per_cell_v == pytest.approx(0.2, abs=0.01)


# gains

# covers: HLR-DYN-025, LLR-ANL-120
@pytest.mark.parametrize("vehicle, phase, params, names", [
    (QUADPLANE, "hover", ["Q_A_RAT_RLL_P", "Q_A_RAT_RLL_D"], ("Q_A_RAT_RLL_P", "Q_A_RAT_RLL_D")),
    (QUADPLANE, "forward", ["RLL_RATE_P", "RLL_RATE_D"], ("RLL_RATE_P", "RLL_RATE_D")),
    (QUADPLANE, "forward", ["RLL2SRV_P", "RLL2SRV_D"], ("RLL2SRV_P", "RLL2SRV_D")),
    (STANDARD, "hover", ["MC_ROLLRATE_P", "MC_ROLLRATE_D"], ("MC_ROLLRATE_P", "MC_ROLLRATE_D")),
    (STANDARD, "forward", ["FW_RR_P"], ("FW_RR_P", None)),       # no FW_RR_D before PX4 1.14
    (STANDARD, "forward", ["RLL_RATE_P"], (None, None)),
    (Vehicle(None, "vtol"), "hover", ["MC_ROLLRATE_P"], (None, None)),
])
def test_gain_names_per_phase(vehicle, phase, params, names):
    assert vtol_rate_gain_names(vehicle, "roll", phase, dict.fromkeys(params, 0.1)) == names


GAINS = {"Q_A_RAT_RLL_P": 0.2, "RLL_RATE_P": 0.1, "Q_A_RAT_YAW_P": 0.3}


def wobble(axis, start_s, end_s, amp=0.5, hz=5.0):
    t = np.arange(0, 200, 1 / 100)
    rng = np.random.default_rng(1)
    df = pd.DataFrame({"timestamp": (t * 1e6).astype(int),
                       **{c: rng.normal(0, 0.01, len(t)) for c in ("rollspeed", "pitchspeed", "yawspeed")}})
    df[axis] += np.where((t >= start_s) & (t < end_s), amp * np.sin(2 * np.pi * hz * t), 0.0)
    return {"vehicle_status": status_of(FLIGHT), "vehicle_angular_velocity": df}


def oscillation(topics, vehicle=QUADPLANE, params=GAINS):
    a = OscillationAnalyser()
    a.vehicle = vehicle
    return a.safe_analyse(topics, params)


# covers: HLR-DYN-025, LLR-DYN-069, LLR-ANL-120
@pytest.mark.parametrize("window, title, gain", [
    ((10, 50), "in Hover", "Q_A_RAT_RLL_P"), ((75, 125), "in Forward Flight", "RLL_RATE_P")])
def test_advice_is_for_the_gain_that_was_flying(window, title, gain):
    result = oscillation(wobble("rollspeed", *window))
    [f] = result.findings
    assert f.title.endswith(title)
    assert [p.param_name for p in f.param_changes] == [gain]
    assert f.chart_data["phase"] == title.split()[1].lower()
    assert window[0] - 4 <= f.t_start_s <= f.t_end_s <= window[1] + 4


# covers: HLR-DYN-025, LLR-DYN-070
def test_oscillation_in_transition_gets_no_gain_advice():
    states = [(0, HOVER), (60, TO_FORWARD), (100, FORWARD)]
    topics = wobble("rollspeed", 62, 98, amp=0.5)     # 29 deg/s, a warning in steady flight
    topics["vehicle_status"] = status_of(states)
    [f] = oscillation(topics).findings
    assert (f.kind, f.severity.value) == ("oscillation.transition", "info")
    assert f.param_changes == [] and f.params == []


# covers: LLR-DYN-070
def test_the_end_of_a_short_transition_is_looked_at():
    topics = wobble("rollspeed", 63, 67, amp=0.5)
    topics["vehicle_status"] = status_of([(0, HOVER), (60, TO_FORWARD), (67, FORWARD)])
    assert oscillation(topics).key_metrics["transition_roll_osc_amp_dps"] > 20


# covers: LLR-DYN-069
def test_one_axis_costs_its_worst_phase_once():
    topics = wobble("rollspeed", 10, 50, amp=0.5)
    topics["vehicle_angular_velocity"]["rollspeed"] += wobble("rollspeed", 75, 125, amp=0.5)[
        "vehicle_angular_velocity"]["rollspeed"]
    result = oscillation(topics)
    assert len(result.findings) == 2
    assert result.health_score == 85.0
    assert result.key_metrics["hover_roll_osc_amp_dps"] == pytest.approx(28.6, abs=3)


# covers: LLR-DYN-071
@pytest.mark.parametrize("vehicle, window, axis", [
    (Vehicle("ardupilot", "vtol", "tailsitter"), (10, 50), "Roll"),      # hover, logged in the plane's frame
    (Vehicle("ardupilot", "vtol", "tailsitter"), (75, 125), "Yaw"),
    (Vehicle("px4", "vtol", "tailsitter"), (10, 50), "Yaw"),
    (Vehicle("px4", "vtol", "tailsitter"), (75, 125), "Roll"),           # forward, logged in the hover frame
])
def test_tailsitter_axes_follow_the_way_it_flies(vehicle, window, axis):
    [f] = oscillation(wobble("yawspeed", *window), vehicle).findings
    assert f.title.startswith(f"{axis}-Axis")


# covers: LLR-DYN-069
def test_a_vtol_log_without_phases_is_looked_at_whole():
    topics = wobble("rollspeed", 10, 50)
    topics["vehicle_status"] = topics["vehicle_status"][["timestamp", "arming_state"]]
    [f] = oscillation(topics).findings
    assert f.title.endswith("Hz") and f.param_changes == []
    assert "does not say" in f.recommendation
