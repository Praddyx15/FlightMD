"""
Tests for MotorAnalyser — per-motor balance, dropouts, ESC slots, NaN handling.
"""

import numpy as np
import pandas as pd

from flightmd_core.analysers.motors import MotorAnalyser
from flightmd_core.models.findings import Severity, Category


def make_esc_df(rpms=(5000, 5000, 5000, 5000), seconds=60.0, rate=10.0, slots=None,
                currents=None, seed=0) -> pd.DataFrame:
    """Hover at the given per-motor RPM, with 2% noise. `slots` adds empty
    PX4-style esc[] slots up to that count; esc_count stays the real number."""
    n = int(seconds * rate)
    rng = np.random.default_rng(seed)
    data = {"timestamp": (np.arange(n) * 1e6 / rate).astype(np.int64)}
    for i, r in enumerate(rpms):
        data[f"esc[{i}].esc_rpm"] = r * (1 + rng.normal(0, 0.02, n))
        if currents is not None:
            data[f"esc[{i}].esc_current"] = currents[i] * (1 + rng.normal(0, 0.02, n))
    for i in range(len(rpms), slots or 0):
        data[f"esc[{i}].esc_rpm"] = np.zeros(n)
        data[f"esc[{i}].esc_current"] = np.zeros(n)
    data["esc_count"] = np.full(n, len(rpms))
    return pd.DataFrame(data)


def run(df, **extra):
    return MotorAnalyser().safe_analyse({"esc_status": df, **extra}, {})


class TestMotorAnalyser:

    # covers: HLR-ANL-017, HLR-ANL-018, LLR-ANL-058
    def test_balanced_quad_no_findings(self):
        result = run(make_esc_df())
        assert not result.skipped
        assert result.findings == []
        assert result.key_metrics["motor_balance_index"] < 0.02

    # covers: HLR-ANL-017, LLR-ANL-056
    def test_px4_eight_slots_with_four_motors(self):
        """PX4 logs 8 esc[] slots; the 4 empty ones used to halve the mean
        current and block hover detection."""
        df = make_esc_df(slots=8, currents=(10, 10, 10, 10))
        result = run(df)
        assert result.findings == []
        assert "motor_balance_index" in result.key_metrics
        assert "motor_5_rpm_dev_pct" not in result.key_metrics

    # covers: HLR-ANL-018, LLR-ANL-059
    def test_weak_motor_is_named(self):
        result = run(make_esc_df(rpms=(5000, 5000, 5000, 6400)))
        imb = [f for f in result.findings if f.kind == "motors.rpm_imbalance"]
        assert len(imb) == 1
        assert "Motor 4" in imb[0].title
        per_motor = imb[0].chart_data["per_motor"]
        assert [m["motor"] for m in per_motor] == [1, 2, 3, 4]
        assert per_motor[3]["deviation_pct"] > 15
        assert result.key_metrics["motor_4_rpm_dev_pct"] > 15

    # covers: HLR-ANL-018, LLR-ANL-059
    def test_critical_imbalance_is_reachable(self):
        """Hover used to be selected with RPM spread < 0.15, so a spread
        above 0.15 could never be measured."""
        result = run(make_esc_df(rpms=(4000, 4000, 4000, 7000)))
        assert any(f.severity == Severity.CRITICAL and f.kind == "motors.rpm_imbalance"
                   for f in result.findings)

    # covers: HLR-ANL-018, LLR-ANL-060
    def test_current_imbalance_at_hover(self):
        df = make_esc_df(currents=(10, 10, 10, 14))
        result = run(df)
        cur = [f for f in result.findings if f.kind == "motors.current_imbalance"]
        assert len(cur) == 1
        assert "Motor 4" in cur[0].title

    # covers: HLR-ANL-017, HLR-ANL-018, LLR-ANL-062
    def test_missing_telemetry_is_not_a_dropout(self):
        """ArduPilot ESC rows from different instances don't line up;
        NaN means 'no sample', not 'motor stopped'."""
        df = make_esc_df()
        df.loc[df.index % 3 == 0, "esc[2].esc_rpm"] = np.nan
        result = run(df)
        assert not any(f.kind == "motors.dropout" for f in result.findings)

    # covers: HLR-ANL-017, HLR-ANL-018, LLR-ANL-062
    def test_real_dropout_detected(self):
        df = make_esc_df()
        df.loc[300:305, "esc[1].esc_rpm"] = 0.0     # 0.6 s at 10 Hz
        result = run(df)
        drop = [f for f in result.findings if f.kind == "motors.dropout"]
        assert len(drop) == 1
        assert drop[0].severity == Severity.CRITICAL
        assert "Motor 2" in drop[0].title
        assert drop[0].t_start_s == 30.0

    # covers: HLR-ANL-017, LLR-ANL-057
    def test_spin_down_after_landing_is_not_a_dropout(self):
        df = make_esc_df()
        for i in range(4):
            df.loc[500:, f"esc[{i}].esc_rpm"] = 0.0
        result = run(df)
        assert not any(f.kind == "motors.dropout" for f in result.findings)

    # covers: HLR-ANL-017, LLR-ANL-057
    def test_spin_down_after_disarm_ignored_with_arming_data(self):
        df = make_esc_df()
        df.loc[500:, "esc[0].esc_rpm"] = 0.0        # one motor stops first after disarm
        status = pd.DataFrame({"timestamp": [0, 1_000_000, 49_000_000], "arming_state": [1, 2, 1]})
        result = run(df, vehicle_status=status)
        assert not any(f.kind == "motors.dropout" for f in result.findings)

    # covers: HLR-ANL-018, LLR-ANL-061
    def test_esc_thermal(self):
        df = make_esc_df()
        df["esc[0].esc_temperature"] = np.linspace(40, 95, len(df))
        df["esc[1].esc_temperature"] = 50.0
        result = run(df)
        hot = [f for f in result.findings if f.kind == "motors.esc_thermal"]
        assert len(hot) == 1
        assert "Motor 1" in hot[0].title

    # covers: HLR-ANL-017, LLR-ANL-055
    def test_no_rpm_columns_skipped(self):
        df = pd.DataFrame({"timestamp": np.arange(10), "esc_count": 4})
        assert run(df).skipped

    # covers: HLR-ANL-017, LLR-ANL-056
    def test_columns_ordered_numerically(self):
        rpms = [5000] * 10 + [7000, 5000]
        result = run(make_esc_df(rpms=tuple(rpms)))
        imb = [f for f in result.findings if f.kind == "motors.rpm_imbalance"]
        assert imb and "Motor 11" in imb[0].title

    # covers: HLR-ANL-010, HLR-ANL-011, HLR-ANL-012, LLR-ANL-063
    def test_chart_has_no_nan(self):
        df = make_esc_df(rpms=(5000, 5000, 5000, 6400))
        df.loc[::4, "esc[0].esc_rpm"] = np.nan
        result = run(df)
        for f in result.findings:
            for series in f.chart_data["rpm_per_motor"].values():
                assert all(v is None or np.isfinite(v) for v in series)

    # covers: HLR-ANL-017, LLR-ANL-055
    def test_category_is_motors(self):
        for f in run(make_esc_df(rpms=(5000, 5000, 5000, 6400))).findings:
            assert f.category == Category.MOTORS


# covers: HLR-ANL-017, LLR-ANL-064
def test_no_in_air_rows_is_not_a_clean_100():
    """PR-029: motors never spinning and no arming data used to give an assessed 100."""
    result = run(make_esc_df(rpms=(0, 0, 0, 0)))
    assert result.skipped and not result.assessed


# covers: HLR-ANL-017, LLR-ANL-064
def test_esc_rows_all_outside_the_flight_are_not_assessed():
    df = make_esc_df()   # 0-60 s
    armed = pd.DataFrame({"timestamp": [0, 100_000_000, 200_000_000], "arming_state": [1, 2, 1]})
    assert run(df, vehicle_status=armed).skipped


QUADPLANE = {"Q_ENABLE": 1.0, "ARMING_CHECK": 1.0, "RLL_RATE_P": 0.2}


def vtol_status(phases, **extra) -> pd.DataFrame:
    """Armed throughout; phases is [(start_s, vehicle_type)], 1 = hover, 2 = forward flight."""
    df = pd.DataFrame({
        "timestamp": [int(t * 1e6) for t, _ in phases],
        "arming_state": [2] * len(phases),
        "vehicle_type": [v for _, v in phases],
    })
    for k, v in extra.items():
        df[k] = v
    return df


def set_rpm(df, motor, start_s, end_s, value):
    t = df["timestamp"] / 1e6
    df.loc[(t >= start_s) & (t < end_s), f"esc[{motor}].esc_rpm"] = value


class TestVtol:
    """A tiltrotor's rear lift motor is stopped in forward flight. On a
    public ArduPlane log it was a critical "Motor 3 Dropout (81759ms)"."""

    # covers: HLR-ANL-017, HLR-ANL-018, LLR-ANL-062, LLR-ANL-096, LLR-ANL-097
    def test_lift_motor_stopped_in_forward_flight_is_not_a_dropout(self):
        df = make_esc_df(rpms=(7000, 7000, 7000), seconds=120.0)
        set_rpm(df, 2, 20.0, 80.5, 0.0)       # stops at the transition, back 0.5 s after it
        status = vtol_status([(0, 1), (20, 2), (80, 1)])
        result = MotorAnalyser().safe_analyse({"esc_status": df, "vehicle_status": status}, QUADPLANE)
        assert not result.skipped
        assert [f.kind for f in result.findings] == []

    # covers: HLR-ANL-018, LLR-ANL-062, LLR-ANL-096
    def test_dropout_in_hover_on_a_vtol_is_still_found(self):
        df = make_esc_df(rpms=(7000, 7000, 7000), seconds=120.0)
        set_rpm(df, 2, 20.0, 80.5, 0.0)
        set_rpm(df, 1, 100.0, 101.0, 0.0)     # 1 s, well inside the second hover
        status = vtol_status([(0, 1), (20, 2), (80, 1)])
        result = MotorAnalyser().safe_analyse({"esc_status": df, "vehicle_status": status}, QUADPLANE)
        drops = [f for f in result.findings if f.kind == "motors.dropout"]
        assert len(drops) == 1 and "Motor 2" in drops[0].title
        assert drops[0].severity == Severity.CRITICAL

    # covers: HLR-ANL-017, LLR-ANL-096, LLR-ANL-097
    def test_px4_standard_vtol_pusher_and_transition(self):
        """Four lift motors and a pusher (motor 5): the pusher is off in hover,
        the lift motors are off in forward flight and spin up in the back
        transition, which PX4 flags."""
        df = make_esc_df(rpms=(6000, 6000, 6000, 6000, 6000), seconds=120.0)
        set_rpm(df, 4, 0.0, 28.0, 0.0)
        set_rpm(df, 4, 82.0, 120.0, 0.0)
        for m in range(4):
            set_rpm(df, m, 32.0, 81.0, 0.0)
        status = vtol_status(
            [(0, 1), (28, 1), (32, 2), (80, 1), (84, 1)],
            is_vtol=True, in_transition_mode=[False, True, False, True, False])
        result = MotorAnalyser().safe_analyse({"esc_status": df, "vehicle_status": status}, {})
        assert not result.skipped
        assert result.findings == []

    # covers: HLR-ANL-017, LLR-ANL-096, LLR-ANL-097
    def test_vtol_without_phase_data_is_not_assessed(self):
        df = make_esc_df(rpms=(7000, 7000, 7000), seconds=60.0)
        set_rpm(df, 2, 20.0, 50.0, 0.0)
        result = MotorAnalyser().safe_analyse({"esc_status": df}, QUADPLANE)
        assert result.skipped and "VTOL" in result.skip_reason

    # covers: LLR-ANL-096
    def test_hover_mask(self):
        from flightmd_core.analysers.phases import vtol_hover_mask
        from flightmd_core.analysers.vehicle import Vehicle
        ts = np.arange(0, 100, 1.0) * 1e6
        assert vtol_hover_mask({}, Vehicle("ardupilot", "multirotor"), ts) is None
        status = vtol_status([(0, 1), (20, 2), (80, 1)])
        hover = vtol_hover_mask({"vehicle_status": status}, Vehicle("ardupilot", "vtol"), ts)
        assert hover[:20].all()                  # hovering from the start: no settle time
        assert not hover[20:82].any()            # forward flight, then 2 s to spin up
        assert hover[82:].all()
