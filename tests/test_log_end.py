"""
Tests for LogEndAnalyser: a recording that stops while the aircraft is flying.
"""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers import registry
from flightmd_core.analysers.log_end import LogEndAnalyser
from flightmd_core.models.findings import Category, Severity

END_S = 60.0


def status(*rows) -> pd.DataFrame:
    """(seconds, arming_state) rows; 2 is armed."""
    return pd.DataFrame([(int(t * 1e6), s) for t, s in rows], columns=["timestamp", "arming_state"])


def land(*rows) -> pd.DataFrame:
    """(seconds, landed) rows."""
    return pd.DataFrame([(int(t * 1e6), v) for t, v in rows], columns=["timestamp", "landed"])


def position(profile, end_s: float = END_S, hz: int = 10) -> pd.DataFrame:
    """Estimator height from (seconds, metres) corner points, as z down."""
    t = np.arange(0, end_s + 1e-9, 1.0 / hz)
    h = np.interp(t, [p[0] for p in profile], [p[1] for p in profile])
    return pd.DataFrame({"timestamp": (t * 1e6).astype("int64"), "z": -h})


def gps(profile, end_s: float = END_S, speed_ms: float = 0.0, hz: int = 5) -> pd.DataFrame:
    t = np.arange(0, end_s + 1e-9, 1.0 / hz)
    h = np.interp(t, [p[0] for p in profile], [p[1] for p in profile])
    north_deg = speed_ms * t / 111_195.0
    return pd.DataFrame({
        "timestamp": (t * 1e6).astype("int64"),
        "lat": ((47.0 + north_deg) * 1e7).round().astype("int64"),
        "lon": np.full(len(t), int(8.0 * 1e7)),
        "alt": ((400.0 + h) * 1000).round(),
        "fix_type": 3,
    })


# takes off at 10 s, flies at 20 m, and the log stops there
CRUISE = [(0, 0.0), (10, 0.0), (15, 20.0), (END_S, 20.0)]
# the same flight landed at 50 s
LANDED = [(0, 0.0), (10, 0.0), (15, 20.0), (40, 20.0), (50, 0.0), (END_S, 0.0)]


def in_flight_topics(**extra) -> dict:
    return {
        "vehicle_status": status((0, 1), (8, 2)),
        "vehicle_land_detected": land((0, True), (10, False)),
        "vehicle_local_position": position(CRUISE),
        **extra,
    }


def run(topics, vehicle_type="Copter", source_format="px4_ulog"):
    a = LogEndAnalyser()
    a.metadata = SimpleNamespace(vehicle_type=vehicle_type, source_format=source_format)
    return a.safe_analyse(topics, {})


# covers: HLR-ANL-027, LLR-ANL-107, LLR-ANL-108, LLR-ANL-109, LLR-ANL-111, LLR-ANL-112
def test_log_that_stops_armed_and_flying_is_critical():
    result = run(in_flight_topics())
    [f] = result.findings
    assert f.kind == "log_end.in_flight"
    assert f.severity == Severity.CRITICAL
    assert f.category == Category.SYSTEM
    assert f.title == "Log Stops in Flight (20.0 m Above Take-off)"
    assert "armed and the land detector's last state is flying" in f.technical_summary
    assert "estimator height was 20.0 m above the take-off point and holding its height" in f.technical_summary
    assert f.t_end_s == END_S
    assert f.confidence == 1.0
    assert result.health_score == 0.0
    assert result.key_metrics == {"ended_in_flight": 1.0, "end_height_m": 20.0}


# covers: HLR-ANL-027, LLR-ANL-111
def test_finding_names_no_cause():
    [f] = run(in_flight_topics()).findings
    text = f"{f.title} {f.technical_summary} {f.recommendation}".lower()
    for word in ("crash", "brown", "failed", "because"):
        assert word not in text
    assert "power path" in f.recommendation


# covers: HLR-ANL-027, LLR-ANL-108, LLR-ANL-112
def test_log_stopped_after_landing_and_disarm_is_clean():
    result = run({
        "vehicle_status": status((0, 1), (8, 2), (52, 1)),
        "vehicle_land_detected": land((0, True), (10, False), (50, True)),
        "vehicle_local_position": position(LANDED),
    })
    assert not result.skipped
    assert result.findings == []
    assert result.health_score == 100.0
    assert result.key_metrics == {"ended_in_flight": 0.0}


# covers: HLR-ANL-027, LLR-ANL-108
def test_power_pulled_on_the_ground_while_armed_is_clean():
    # landed on a hill 12 m above the take-off, never disarmed
    hill = [(0, 0.0), (10, 0.0), (15, 20.0), (40, 20.0), (50, 12.0), (END_S, 12.0)]
    result = run({
        "vehicle_status": status((0, 1), (8, 2)),
        "vehicle_land_detected": land((0, True), (10, False), (50, True)),
        "vehicle_local_position": position(hill),
    })
    assert result.findings == []
    assert not result.skipped


# covers: HLR-ANL-027, LLR-ANL-108
def test_disarm_in_the_air_just_before_the_end_is_not_a_finding():
    topics = in_flight_topics()
    topics["vehicle_status"] = status((0, 1), (8, 2), (END_S - 0.5, 1))
    result = run(topics)
    assert result.findings == []
    assert not result.skipped


# covers: HLR-ANL-027, LLR-ANL-108
def test_possible_landing_at_the_end_is_not_flying():
    topics = in_flight_topics()
    ld = land((0, True), (10, False), (END_S - 0.2, False))
    ld["maybe_landed"] = [1, 0, 1]
    topics["vehicle_land_detected"] = ld
    assert run(topics).findings == []


# covers: HLR-ANL-027, LLR-ANL-107, LLR-ANL-108
def test_bench_log_is_clean_and_a_log_with_no_record_is_not_assessed():
    bench = run({"vehicle_status": status((0, 1), (30, 1)), "vehicle_local_position": position([(0, 0.0)])})
    assert bench.findings == [] and not bench.skipped

    unknown = run({"vehicle_local_position": position(CRUISE)})
    assert unknown.skipped
    assert "No arming or landing record" in unknown.skip_reason


# covers: HLR-ANL-027, LLR-ANL-109
def test_no_height_data_is_not_assessed():
    topics = in_flight_topics()
    del topics["vehicle_local_position"]
    result = run(topics)
    assert result.skipped
    assert "No height data" in result.skip_reason


# covers: HLR-ANL-027, LLR-ANL-109
def test_height_record_that_stops_early_is_not_assessed():
    topics = in_flight_topics()
    topics["vehicle_local_position"] = position(CRUISE, end_s=END_S - 10)
    topics["battery_status"] = pd.DataFrame({"timestamp": [int(END_S * 1e6)], "voltage_v": [15.0]})
    result = run(topics)
    assert result.skipped
    assert "stops before the log does" in result.skip_reason


# covers: HLR-ANL-027, LLR-ANL-107
@pytest.mark.parametrize("vehicle_type", ["Rover", "Boat", "Sub"])
def test_ground_and_water_vehicles_are_not_assessed(vehicle_type):
    result = run(in_flight_topics(), vehicle_type=vehicle_type)
    assert result.skipped
    assert result.findings == []


# covers: HLR-ANL-027, LLR-ANL-107
def test_telemetry_log_is_not_assessed():
    result = run(in_flight_topics(), source_format="mavlink_tlog")
    assert result.skipped
    assert result.skip_reason == "Not available for mavlink_tlog logs."


# covers: HLR-ANL-027, LLR-ANL-110
def test_low_hover_at_the_end_is_not_a_finding():
    topics = in_flight_topics()
    topics["vehicle_local_position"] = position([(0, 0.0), (10, 0.0), (15, 3.0), (END_S, 3.0)])
    result = run(topics)
    assert result.findings == []
    assert result.key_metrics == {"ended_in_flight": 0.0, "end_height_m": 3.0}


# covers: HLR-ANL-027, LLR-ANL-110
def test_height_is_the_lowest_of_the_last_second():
    topics = in_flight_topics()
    # dropping through the threshold as the log ends
    topics["vehicle_local_position"] = position([(0, 0.0), (10, 0.0), (15, 20.0), (END_S - 2, 20.0), (END_S, 4.5)])
    assert run(topics).findings == []


# covers: HLR-ANL-027, LLR-ANL-110
def test_height_is_measured_from_the_take_off_not_from_the_origin():
    # the estimator's origin is 30 m below the field: on the ground it reads 30 m
    topics = {
        "vehicle_status": status((0, 1), (8, 2)),
        "vehicle_land_detected": land((0, True), (10, False)),
        "vehicle_local_position": position([(0, 30.0), (10, 30.0), (15, 33.0), (END_S, 33.0)]),
    }
    result = run(topics)
    assert result.findings == []
    assert result.key_metrics["end_height_m"] == 3.0


# covers: HLR-ANL-027, LLR-ANL-109
def test_gps_height_needs_a_wider_margin():
    def gps_only(height):
        return {
            "vehicle_status": status((0, 1), (8, 2)),
            "vehicle_land_detected": land((0, True), (10, False)),
            "vehicle_gps_position": gps([(0, 0.0), (10, 0.0), (15, height), (END_S, height)]),
        }

    assert run(gps_only(10.0)).findings == []
    [f] = run(gps_only(30.0)).findings
    assert "GPS height was 30.0 m" in f.technical_summary


# covers: HLR-ANL-027, LLR-ANL-109
def test_estimator_height_marked_invalid_falls_back_to_gps():
    topics = in_flight_topics(vehicle_gps_position=gps([(0, 0.0), (10, 0.0), (15, 8.0), (END_S, 8.0)]))
    topics["vehicle_local_position"]["z_valid"] = 0
    result = run(topics)
    assert result.findings == []
    assert result.key_metrics["end_height_m"] == 8.0


# covers: HLR-ANL-027, LLR-ANL-108, LLR-ANL-111
def test_log_with_no_arming_record_fires_on_the_land_detector():
    # an ArduPilot log that began after arming: one "not landed" event and nothing else
    result = run({
        "vehicle_status": pd.DataFrame({"timestamp": [0], "nav_state": [2.0]}),
        "vehicle_land_detected": land((4, False)),
        "vehicle_local_position": position([(0, 0.0), (4, 0.0), (15, 80.0), (40, 80.0), (END_S, 9.0)]),
    }, source_format="ardupilot_bin")
    [f] = result.findings
    assert "this log has no arming record" in f.technical_summary
    assert "descending at 3.6 m/s" in f.technical_summary
    assert f.confidence == 0.72


# covers: HLR-ANL-027, LLR-ANL-110, LLR-ANL-111
def test_armed_with_no_landing_record_needs_ground_speed():
    def plane(speed_ms):
        return {
            "vehicle_status": status((0, 1), (8, 2)),
            "vehicle_local_position": position(CRUISE),
            "vehicle_gps_position": gps(CRUISE, speed_ms=speed_ms),
        }

    [f] = run(plane(15.0), vehicle_type="Plane", source_format="ardupilot_bin").findings
    assert "moving at 15.0 m/s over the ground (this log has no landing record)" in f.technical_summary

    parked = run(plane(0.0), vehicle_type="Plane", source_format="ardupilot_bin")
    assert parked.skipped
    assert parked.findings == []
    assert "cannot be told from a landing on higher ground" in parked.skip_reason


# covers: HLR-ANL-027, LLR-ANL-112
def test_last_battery_and_board_readings_are_quoted():
    t = (np.arange(0, END_S, 0.5) * 1e6).astype("int64")
    [f] = run(in_flight_topics(
        battery_status=pd.DataFrame({"timestamp": t, "voltage_v": 12.52, "current_a": 26.0}),
        system_power=pd.DataFrame({"timestamp": t, "voltage5v_v": 5.05}),
    )).findings
    assert f.technical_summary.endswith("Last readings: battery 12.52 V at 26.0 A, board supply 5.05 V.")
    assert "Last readings" not in run(in_flight_topics()).findings[0].technical_summary


# covers: HLR-ANL-027, LLR-ANL-107
def test_module_is_built_in_and_carries_no_weight():
    assert LogEndAnalyser in registry.BUILTINS
    assert "log_end" not in registry.module_weights()


# covers: HLR-ANL-006, HLR-ANL-027, LLR-ANL-113
def test_module_declares_the_only_built_in_score_ceiling():
    assert registry.module_ceilings() == {"log_end": 49.0}
