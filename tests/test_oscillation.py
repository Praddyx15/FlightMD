"""
Tests for OscillationAnalyser — spectrogram-based oscillation detection.
"""

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers.oscillation import OscillationAnalyser
from flightmd_core.models.findings import Severity


def make_topics(df: pd.DataFrame) -> dict:
    return {"vehicle_angular_velocity": df}


def make_params() -> dict:
    return {
        "MC_ROLLRATE_P":  0.15,
        "MC_PITCHRATE_P": 0.15,
        "MC_YAWRATE_P":   0.20,
        "MC_ROLLRATE_D":  0.003,
    }


def rates(seconds: float, fs: float = 250.0, seed: int = 0, noise: float = 0.02):
    t = np.arange(0, seconds, 1 / fs)
    rng = np.random.default_rng(seed)
    return t, pd.DataFrame({
        "timestamp":  (t * 1e6).astype(np.int64),
        "rollspeed":  rng.normal(0, noise, len(t)),
        "pitchspeed": rng.normal(0, noise, len(t)),
        "yawspeed":   rng.normal(0, noise, len(t)),
    })


def run(df, params=None):
    return OscillationAnalyser().safe_analyse(make_topics(df), make_params() if params is None else params)


def roll_finding(hz, params):
    t, df = rates(20)
    df["rollspeed"] += 0.5 * np.sin(2 * np.pi * hz * t)
    return next(f for f in run(df, params=params).findings if "roll" in f.title.lower())


class TestOscillationAnalyser:
    # covers: HLR-DYN-003, LLR-DYN-009
    def test_clean_signal_no_findings(self, clean_angular_velocity):
        result = run(clean_angular_velocity)
        assert not result.skipped
        assert result.findings == []
        assert result.health_score == 100.0

    # covers: HLR-DYN-004, LLR-DYN-011
    def test_key_metrics_populated_even_without_findings(self, clean_angular_velocity):
        result = run(clean_angular_velocity)
        assert result.findings == []
        assert "roll_peak_hz" in result.key_metrics
        assert "roll_norm_amp" in result.key_metrics

    # covers: HLR-DYN-003, HLR-DYN-004, HLR-DYN-005, LLR-DYN-009, LLR-DYN-013
    def test_oscillating_signal_finds_issue(self, oscillating_angular_velocity):
        result = run(oscillating_angular_velocity)
        roll = next((f for f in result.findings if "roll" in f.title.lower()), None)
        assert roll is not None
        assert roll.severity in (Severity.CRITICAL, Severity.WARNING)

    # covers: HLR-DYN-003, LLR-DYN-009
    def test_severe_oscillation_critical_severity(self):
        t, df = rates(20, noise=0.01)
        df["rollspeed"] += 2.0 * np.sin(2 * np.pi * 6.0 * t)
        result = run(df)
        assert any(f.severity == Severity.CRITICAL for f in result.findings)

    # covers: HLR-DYN-002, LLR-DYN-006
    def test_amplitude_estimate_in_deg_per_s(self):
        t, df = rates(20)
        df["rollspeed"] += 0.5 * np.sin(2 * np.pi * 7.0 * t)      # 28.6 deg/s
        result = run(df)
        assert abs(result.key_metrics["roll_osc_amp_dps"] - np.degrees(0.5)) < 3.0

    # covers: HLR-DYN-005, LLR-DYN-014
    def test_param_changes_suggest_reduction(self, oscillating_angular_velocity):
        result = run(oscillating_angular_velocity)
        changes = [pc for f in result.findings for pc in f.param_changes]
        assert changes
        for pc in changes:
            assert pc.param_name == "MC_ROLLRATE_P"
            assert pc.suggested_value < pc.current_value
            assert pc.change_direction == "decrease"

    # covers: HLR-DYN-004, HLR-DYN-005, LLR-DYN-013
    def test_recommendation_keeps_the_numbers(self, oscillating_angular_velocity):
        result = run(oscillating_angular_velocity)
        roll = next(f for f in result.findings if "roll" in f.title.lower())
        assert "MC_ROLLRATE_P" in roll.recommendation
        assert "0.15" in roll.recommendation

    # covers: HLR-DYN-005, LLR-DYN-015
    def test_mid_band_oscillation_recommends_lower_d_not_higher(self):
        t, df = rates(20)
        df["rollspeed"] += 0.5 * np.sin(2 * np.pi * 22.0 * t)
        result = run(df)
        roll = next(f for f in result.findings if "roll" in f.title.lower())
        assert roll.kind == "oscillation.rate_d"
        assert [pc.param_name for pc in roll.param_changes] == ["MC_ROLLRATE_D"]
        assert roll.param_changes[0].change_direction == "decrease"

    # covers: HLR-DYN-005, LLR-DYN-014
    def test_no_param_value_is_invented(self, oscillating_angular_velocity):
        """The old code filled current_value with a 0.15 default when the
        param wasn't in the log."""
        result = run(oscillating_angular_velocity, params={"MPC_XY_P": 0.95})
        assert result.findings
        assert all(f.param_changes == [] for f in result.findings)

    # covers: HLR-DYN-005, LLR-DYN-016
    def test_fixed_wing_gets_fixed_wing_gains(self, oscillating_angular_velocity):
        params = {"MAV_TYPE": 1, "FW_RR_P": 0.05, "MC_ROLLRATE_P": 0.15}
        result = run(oscillating_angular_velocity, params=params)
        names = [pc.param_name for f in result.findings for pc in f.param_changes]
        assert names == ["FW_RR_P"]

    # covers: HLR-DYN-005, LLR-DYN-016
    def test_ardupilot_copter_gets_atc_gains(self, oscillating_angular_velocity):
        params = {"FRAME_CLASS": 1, "ATC_RAT_RLL_P": 0.135}
        result = run(oscillating_angular_velocity, params=params)
        names = [pc.param_name for f in result.findings for pc in f.param_changes]
        assert names == ["ATC_RAT_RLL_P"]

    # covers: HLR-DYN-005, LLR-DYN-016, LLR-ANL-028
    @pytest.mark.parametrize("gains", [("RLL2SRV_P", "RLL2SRV_D"), ("RLL_RATE_P", "RLL_RATE_D")])
    def test_ardupilot_plane_gets_the_names_its_log_has(self, gains):
        """RLL2SRV_* until ArduPlane 4.0, RLL_RATE_* since 4.1."""
        params = {"SERVO1_MIN": 1000, "TECS_CLMB_MAX": 5.0, **dict.fromkeys(gains, 0.1)}
        for hz, gain in ((8.0, gains[0]), (20.0, gains[1])):
            roll = roll_finding(hz, params)
            assert [pc.param_name for pc in roll.param_changes] == [gain]
            assert roll.params == [gain]
            assert gain in roll.recommendation

    # covers: HLR-DYN-005, LLR-DYN-016
    @pytest.mark.parametrize("params", [
        {"SERVO1_MIN": 1000, "TECS_CLMB_MAX": 5.0},                 # an ArduPlane log without its roll gains
        {"MAV_TYPE": 1, "FW_RR_P": 0.05},                           # no FW_RR_D before PX4 1.14
    ])
    def test_a_gain_the_log_does_not_have_is_not_named(self, params):
        roll = roll_finding(20.0, params)
        assert (roll.param_changes, roll.params) == ([], [])
        assert "This log has no roll rate D gain" in roll.recommendation

    # covers: HLR-DYN-005, LLR-DYN-016, LLR-DYN-017, LLR-ANL-128
    @pytest.mark.parametrize("base, hz, names", [
        ({"ATC_RAT_RLL_D": 0.004, "ATC_RAT_RLL_FLTD": 20}, 20.0, ["ATC_RAT_RLL_D", "ATC_RAT_RLL_FLTD"]),
        ({"ATC_RAT_RLL_D": 0.004, "ATC_RAT_RLL_FILT": 20}, 20.0, ["ATC_RAT_RLL_D", "ATC_RAT_RLL_FILT"]),
        ({"RATE_RLL_P": 0.15, "RATE_RLL_D": 0.004, "RATE_RLL_FILT_HZ": 20}, 20.0, ["RATE_RLL_D", "RATE_RLL_FILT_HZ"]),
        ({"MC_ROLLRATE_D": 0.003, "IMU_DGYRO_CUTOFF": 30}, 20.0, ["MC_ROLLRATE_D", "IMU_DGYRO_CUTOFF"]),
        ({"MC_ROLLRATE_D": 0.003, "MC_DTERM_CUTOFF": 30}, 20.0, ["MC_ROLLRATE_D", "MC_DTERM_CUTOFF"]),
        ({"IMU_GYRO_NF0_FRQ": 0}, 50.0, ["IMU_GYRO_NF0_FRQ", "IMU_GYRO_NF0_BW"]),
        ({"IMU_GYRO_NF_FREQ": 0}, 50.0, ["IMU_GYRO_NF_FREQ", "IMU_GYRO_NF_BW"]),
        # ArduPilot hides the rest of a group that is not enabled, so ENABLE alone is enough
        ({"INS_HNTCH_ENABLE": 0, "INS_NOTCH_ENABLE": 0}, 50.0, ["INS_HNTCH_ENABLE", "INS_HNTCH_FREQ"]),
        ({"INS_NOTCH_ENABLE": 0}, 50.0, ["INS_NOTCH_ENABLE", "INS_NOTCH_FREQ"]),
        ({"INS_GYRO_FILTER": 20}, 50.0, []),                        # no notch before ArduPilot 3.6
    ])
    def test_filters_go_by_the_names_in_the_log(self, base, hz, names):
        px4 = any(n.startswith(("MC_", "IMU_")) for n in base)
        frame = {"MAV_TYPE": 2, "MC_ROLLRATE_P": 0.15} if px4 else {"FRAME_CLASS": 1}
        if not px4 and "RATE_RLL_P" not in base:
            frame["ATC_RAT_RLL_P"] = 0.135
        assert roll_finding(hz, {**frame, **base}).params == names

    # covers: HLR-DYN-005, LLR-DYN-016
    def test_rover_gets_no_rate_gain_advice(self, oscillating_angular_velocity):
        params = {"MAV_TYPE": 10, "MC_ROLLRATE_P": 0.15}
        result = run(oscillating_angular_velocity, params=params)
        assert result.findings
        assert all(f.param_changes == [] for f in result.findings)

    # covers: HLR-DYN-001, HLR-DYN-002, HLR-DYN-004, LLR-DYN-004, LLR-DYN-008
    def test_short_burst_in_long_log_is_found(self):
        """A 20 s oscillation in a 20 min flight used to be averaged away."""
        t, df = rates(1200, noise=0.05)
        burst = (t > 600) & (t < 620)
        df.loc[burst, "rollspeed"] += 0.6 * np.sin(2 * np.pi * 8.0 * t[burst])
        result = run(df)
        roll = next((f for f in result.findings if "roll" in f.title.lower()), None)
        assert roll is not None
        assert roll.severity == Severity.WARNING
        assert 595 <= roll.t_start_s <= 605
        assert 615 <= roll.t_end_s <= 625

    # covers: HLR-DYN-002, HLR-DYN-003, LLR-DYN-007
    def test_metric_does_not_grow_with_log_length(self):
        values = []
        for seconds in (30, 300):
            t, df = rates(seconds)
            df["rollspeed"] += 0.3 * np.sin(2 * np.pi * 6.0 * t)
            values.append(run(df).key_metrics["roll_osc_amp_dps"])
        assert abs(values[0] - values[1]) < 0.15 * values[0]

    # covers: HLR-DYN-001, HLR-DYN-002, LLR-DYN-004
    def test_jittered_timestamps_still_give_right_frequency(self):
        t, df = rates(30)
        df["rollspeed"] += 0.8 * np.sin(2 * np.pi * 9.0 * t)
        jitter = np.random.default_rng(5).integers(-800, 800, len(df))
        df["timestamp"] = np.sort(df["timestamp"].to_numpy() + jitter)
        roll = next(f for f in run(df).findings if "roll" in f.title.lower())
        assert abs(roll.chart_data["peak_hz"] - 9.0) < 0.6

    # covers: HLR-DYN-001, LLR-DYN-002
    def test_low_rate_telemetry_is_not_assessed(self):
        """tlog ATTITUDE at 4 Hz can't show a rate-loop oscillation."""
        t, df = rates(120, fs=4.0)
        result = run(df)
        assert result.skipped
        assert "Hz" in result.skip_reason

    # covers: HLR-DYN-001, LLR-DYN-002
    def test_too_short_log_is_not_assessed(self):
        t, df = rates(0.5)
        result = run(df)
        assert result.skipped

    # covers: HLR-DYN-003, LLR-DYN-010
    def test_health_score_penalised(self, oscillating_angular_velocity):
        assert run(oscillating_angular_velocity).health_score < 100.0

    # covers: HLR-DYN-001, LLR-DYN-001
    def test_missing_topic_not_applicable(self):
        assert not OscillationAnalyser().is_applicable(set())

    # covers: HLR-DYN-004, LLR-DYN-012
    def test_chart_data_populated(self, oscillating_angular_velocity):
        result = run(oscillating_angular_velocity)
        assert result.findings
        for f in result.findings:
            assert "frequencies" in f.chart_data
            assert "amplitudes" in f.chart_data
            assert "peak_hz" in f.chart_data
            assert len(f.chart_data["frequencies"]) == len(f.chart_data["amplitudes"])

    # covers: HLR-DYN-004, LLR-DYN-012
    def test_chart_covers_the_peak(self, oscillating_angular_velocity):
        """The chart used to be the first 512 FFT bins, which for long logs
        stopped below 1 Hz."""
        result = run(oscillating_angular_velocity)
        chart = result.findings[0].chart_data
        assert chart["frequencies"][0] <= 1.0
        assert chart["frequencies"][-1] > chart["peak_hz"]

    # covers: LLR-DYN-012
    def test_chart_carries_no_more_digits_than_it_can_show(self, oscillating_angular_velocity):
        chart = run(oscillating_angular_velocity).findings[0].chart_data
        assert all(round(f, 3) == f for f in chart["frequencies"])
        assert all(float(f"{a:.5g}") == a for a in chart["amplitudes"])

    # covers: HLR-DYN-004, LLR-DYN-018, HLR-ANL-009
    def test_confidence_in_range(self, oscillating_angular_velocity):
        for f in run(oscillating_angular_velocity).findings:
            assert 0.0 <= f.confidence <= 1.0

    # covers: HLR-DYN-002, LLR-DYN-005, LLR-DYN-006
    def test_frequency_detection_accuracy(self):
        t, df = rates(20, seed=1)
        df["rollspeed"] += 1.5 * np.sin(2 * np.pi * 8.0 * t)
        roll = next((f for f in run(df).findings if "roll" in f.title.lower()), None)
        assert roll is not None
        assert abs(roll.chart_data["peak_hz"] - 8.0) < 1.0

    # covers: HLR-DYN-001, LLR-DYN-003
    def test_xyz_column_names_supported(self):
        t, df = rates(20)
        df = df.rename(columns={"rollspeed": "xyz[0]", "pitchspeed": "xyz[1]", "yawspeed": "xyz[2]"})
        df["xyz[0]"] += 1.0 * np.sin(2 * np.pi * 5.0 * t)
        result = run(df)
        assert any("roll" in f.title.lower() for f in result.findings)
