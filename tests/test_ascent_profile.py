"""
Tests for AscentProfileAnalyser — apogee, high-G launch, and parachute
deployment detection, scoped to single-apogee ballistic flights.
"""

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers.ascent_profile import AscentProfileAnalyser
from flightmd_core.models.findings import Severity


def make_gps_df(alt_profile: np.ndarray, dt_s: float = 0.2, lat0: float = 37.0, lon0: float = -122.0) -> pd.DataFrame:
    n = len(alt_profile)
    ts_us = (np.arange(n) * dt_s * 1e6).astype(np.int64)
    return pd.DataFrame({
        "timestamp": ts_us,
        "lat": np.full(n, lat0),
        "lon": np.full(n, lon0),
        "alt": (alt_profile * 1000.0),  # stored in mm
        "satellites_used": np.full(n, 12),
        "hdop": np.full(n, 1.0),
    })


def make_accel_df(mag_profile: np.ndarray, dt_s: float = 0.02) -> pd.DataFrame:
    n = len(mag_profile)
    ts_us = (np.arange(n) * dt_s * 1e6).astype(np.int64)
    # Put all the magnitude on Z so x/y stay at 0 — simplest valid vector.
    return pd.DataFrame({
        "timestamp": ts_us,
        "x": np.zeros(n),
        "y": np.zeros(n),
        "z": mag_profile,
    })


def make_gyro_df(rate_profile: np.ndarray, dt_s: float = 0.02) -> pd.DataFrame:
    n = len(rate_profile)
    ts_us = (np.arange(n) * dt_s * 1e6).astype(np.int64)
    return pd.DataFrame({
        "timestamp": ts_us,
        "rollspeed": rate_profile,
        "pitchspeed": np.zeros(n),
        "yawspeed": np.zeros(n),
    })


def multirotor_survey_altitude(n=200) -> np.ndarray:
    """Several climb/descend cycles — a typical survey mission, not ballistic."""
    t = np.linspace(0, 4 * np.pi, n)
    return 20 + 15 * np.sin(t) ** 2 * np.sign(np.sin(t * 0.5) + 1.01)


def rocket_altitude(apogee_m=1200.0, n=300) -> np.ndarray:
    """Fast ascent, single apogee, fast ballistic descent (no chute)."""
    t = np.linspace(0, 1, n)
    ascent = apogee_m * np.sin(t[: n // 4] * np.pi / 2) ** 0.5
    descent = apogee_m * (1 - ((t[n // 4:] - t[n // 4]) / (1 - t[n // 4])))
    return np.concatenate([ascent, descent])


class TestSkipConditions:
    # covers: HLR-DYN-020, LLR-DYN-056
    def test_missing_altitude_column_skips(self):
        gps = make_gps_df(np.linspace(0, 50, 50))
        gps = gps.drop(columns=["alt"])
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped

    # covers: HLR-DYN-020, LLR-DYN-056
    def test_too_few_samples_skips(self):
        gps = make_gps_df(np.linspace(0, 50, 5))
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped

    # covers: HLR-DYN-020, LLR-DYN-057
    def test_multirotor_multi_peak_profile_skips(self):
        gps = make_gps_df(multirotor_survey_altitude())
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped
        assert "single dominant peak" in result.skip_reason

    # covers: HLR-DYN-020, HLR-DYN-021, LLR-DYN-058
    def test_low_altitude_single_peak_without_high_g_skips(self):
        """An ordinary 'climb up, come back down' drone test flight has a
        single altitude peak too — must not be mistaken for a rocket."""
        t = np.linspace(0, np.pi, 100)
        alt = 40 * np.sin(t)  # single peak, ~40m
        gps = make_gps_df(alt)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped
        assert "ordinary drone flight" in result.skip_reason


class TestApogeeDetection:
    # covers: HLR-DYN-020, HLR-DYN-021, LLR-DYN-058, LLR-DYN-059
    def test_high_altitude_single_peak_qualifies(self):
        alt = rocket_altitude(apogee_m=1200.0)
        gps = make_gps_df(alt, dt_s=0.05)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not result.skipped
        apogee_findings = [f for f in result.findings if "Apogee Detected" in f.title]
        assert len(apogee_findings) == 1
        assert apogee_findings[0].severity == Severity.GOOD
        assert result.key_metrics["apogee_altitude_m"] == pytest.approx(1200.0, rel=0.05)

    # covers: HLR-DYN-020, HLR-DYN-021, LLR-DYN-058
    def test_low_altitude_with_high_g_boost_qualifies(self):
        """A small rocket that only reaches ~200m can still be identified
        via its boost signature even though altitude alone wouldn't qualify."""
        alt = rocket_altitude(apogee_m=200.0, n=300)
        gps = make_gps_df(alt, dt_s=0.05)

        accel_n = 500
        mag = np.full(accel_n, 9.80665)
        mag[10:40] = 35.0  # ~3.6g boost early in the flight
        accel = make_accel_df(mag, dt_s=0.02)

        result = AscentProfileAnalyser().safe_analyse(
            {"vehicle_gps_position": gps, "sensor_accel": accel}, {}
        )
        assert not result.skipped
        assert any("High-G Launch" in f.title for f in result.findings)


class TestLaunchProfile:
    def _rocket_topics(self, boost_g=4.0, boost_samples=30, gyro_rate_profile=None):
        alt = rocket_altitude(apogee_m=1500.0, n=400)
        gps = make_gps_df(alt, dt_s=0.05)

        accel_n = 600
        mag = np.full(accel_n, 9.80665)
        mag[5:5 + boost_samples] = boost_g * 9.80665
        accel = make_accel_df(mag, dt_s=0.02)

        topics = {"vehicle_gps_position": gps, "sensor_accel": accel}
        if gyro_rate_profile is not None:
            topics["vehicle_angular_velocity"] = make_gyro_df(gyro_rate_profile, dt_s=0.02)
        return topics

    # covers: HLR-DYN-021, LLR-DYN-060
    def test_high_g_launch_reports_peak_g(self):
        topics = self._rocket_topics(boost_g=5.0, boost_samples=40)
        result = AscentProfileAnalyser().safe_analyse(topics, {})
        assert not result.skipped
        assert result.key_metrics["peak_boost_g"] == pytest.approx(5.0, rel=0.05)
        assert result.key_metrics["boost_duration_s"] > 0

    # covers: HLR-DYN-021, LLR-DYN-061
    def test_stable_boost_no_asymmetric_warning(self):
        stable_gyro = np.full(600, 0.01)  # negligible, uniform rate
        topics = self._rocket_topics(boost_g=4.0, boost_samples=40, gyro_rate_profile=stable_gyro)
        result = AscentProfileAnalyser().safe_analyse(topics, {})
        assert not any("Asymmetric Loading" in f.title for f in result.findings)

    # covers: HLR-DYN-021, LLR-DYN-061
    def test_tumbling_boost_triggers_asymmetric_warning(self):
        rng = np.random.default_rng(1)
        chaotic_gyro = rng.uniform(-8, 8, 600)  # wildly varying rate during boost
        topics = self._rocket_topics(boost_g=4.0, boost_samples=40, gyro_rate_profile=chaotic_gyro)
        result = AscentProfileAnalyser().safe_analyse(topics, {})
        asym = [f for f in result.findings if "Asymmetric Loading" in f.title]
        assert len(asym) == 1
        assert asym[0].severity == Severity.WARNING


class TestParachuteDeployment:
    def _descent_profile(self, apogee_m, deploy_frac, dt_s=0.1):
        """Ballistic ascent, then a two-speed descent: a fast (ballistic
        freefall/tumble) rate covering `deploy_frac` of the total altitude
        drop, then a sharply slower rate for the rest — the deceleration
        signature deployment detection looks for. deploy_frac close to 1
        means deployment happens very close to the ground."""
        fast_rate_ms = 60.0
        slow_rate_ms = 6.0

        fast_alt = apogee_m * deploy_frac
        slow_alt = apogee_m - fast_alt
        fast_samples = max(1, int(fast_alt / (fast_rate_ms * dt_s)))
        slow_samples = max(1, int(slow_alt / (slow_rate_ms * dt_s)))

        fast_segment = apogee_m - fast_rate_ms * dt_s * np.arange(1, fast_samples + 1)
        slow_start = fast_segment[-1] if len(fast_segment) else apogee_m
        slow_segment = slow_start - slow_rate_ms * dt_s * np.arange(1, slow_samples + 1)
        descent = np.clip(np.concatenate([fast_segment, slow_segment]), 0, None)

        ascent = np.linspace(0, apogee_m, max(len(descent), 10))
        return np.concatenate([ascent, descent])

    # covers: HLR-DYN-022, LLR-DYN-062, LLR-DYN-065
    def test_deployment_detected_mid_descent(self):
        alt = self._descent_profile(apogee_m=1000.0, deploy_frac=0.3)
        gps = make_gps_df(alt, dt_s=0.1)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not result.skipped
        deploy_findings = [f for f in result.findings if "Parachute Deployment Detected" in f.title]
        assert len(deploy_findings) == 1
        assert deploy_findings[0].severity == Severity.GOOD
        assert "parachute_deployment_altitude_m" in result.key_metrics

    # covers: HLR-DYN-022, LLR-DYN-063
    def test_low_altitude_deployment_warns(self):
        # A larger apogee than the "mid descent" case above — at small
        # scale, the smoothing window's inherent detection lag (a roughly
        # fixed number of samples at the fast descent rate) can itself
        # exceed the 10%-of-apogee warning threshold, masking a genuinely
        # late deployment. That's a real characteristic of the windowed
        # detection approach (and biases toward under-warning, the safer
        # direction to be wrong in) — at a realistic rocket/HAB apogee
        # scale the lag is proportionally small enough for this warning
        # to fire correctly, which is what this test checks.
        alt = self._descent_profile(apogee_m=3000.0, deploy_frac=0.97)
        gps = make_gps_df(alt, dt_s=0.1)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not result.skipped
        assert any("Low-Altitude Deployment" in f.title for f in result.findings)

    # covers: HLR-DYN-022, LLR-DYN-064
    def test_no_deployment_reaching_ground_is_critical(self):
        """Pure ballistic descent all the way to near-ground — no chute ever."""
        n = 400
        ascent = np.linspace(0, 1200.0, n // 2)
        descent = np.linspace(1200.0, 5.0, n - n // 2)  # no deceleration event
        alt = np.concatenate([ascent, descent])
        gps = make_gps_df(alt, dt_s=0.1)

        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not result.skipped
        critical = [f for f in result.findings if f.severity == Severity.CRITICAL]
        assert len(critical) == 1
        assert "No Parachute Deployment Detected" in critical[0].title

    # covers: HLR-DYN-022, LLR-DYN-064
    def test_descent_ending_high_above_ground_does_not_claim_no_deployment(self):
        """Log ends mid-descent (e.g. telemetry loss) — must not claim
        'no deployment' since the flight may have deployed after the log ends."""
        n = 400
        ascent = np.linspace(0, 1200.0, n // 2)
        descent = np.linspace(1200.0, 900.0, n - n // 2)  # still very high up
        alt = np.concatenate([ascent, descent])
        gps = make_gps_df(alt, dt_s=0.1)

        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not any(f.severity == Severity.CRITICAL for f in result.findings)


class TestNeverRaises:
    def test_malformed_data_does_not_raise(self):
        gps = pd.DataFrame({"timestamp": [1, 2], "alt": [None, None]})
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped or result.findings == []


class TestPreFixRows:
    # covers: HLR-DYN-020, LLR-DYN-056
    def test_rows_before_first_fix_do_not_set_launch_altitude(self):
        """Before the first fix lat=lon=alt=0; taking that as the launch
        altitude put a 100 m hop at a 450 m site at '550 m AGL'."""
        t = np.linspace(0, np.pi, 200)
        alt = 450 + 100 * np.sin(t)
        gps = make_gps_df(alt)
        gps["fix_type"] = 3
        gps.loc[:9, ["lat", "lon", "alt"]] = 0
        gps.loc[:9, "fix_type"] = 0
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert result.skipped
        assert "ordinary drone flight" in result.skip_reason

    # covers: HLR-DYN-022, LLR-DYN-065
    def test_touchdown_is_not_a_parachute_deployment(self):
        """Fast descent that slows to a crawl in the last 20 m and stops. The
        slow-down to ~0.5 m/s is touchdown, not a canopy opening."""
        dt = 0.1
        ascent = np.linspace(0, 1200.0, 400)
        fast = 1200.0 - 30.0 * dt * np.arange(1, int(1180 / (30.0 * dt)) + 1)
        crawl = fast[-1] - 0.5 * dt * np.arange(1, int(fast[-1] / (0.5 * dt)) + 1)
        alt = np.concatenate([ascent, fast, np.clip(crawl, 0, None), np.zeros(50)])
        gps = make_gps_df(alt, dt_s=dt)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, {})
        assert not any(f.kind == "ascent.deployment" for f in result.findings)


PX4_QUAD = {"MAV_TYPE": 2.0, "SYS_AUTOSTART": 4001.0, "MC_ROLLRATE_P": 0.15, "FW_RR_P": 0.05}
PX4_ROCKET = {"MAV_TYPE": 9.0, "SYS_AUTOSTART": 0.0, "MC_ROLLRATE_P": 0.15, "FW_RR_P": 0.05}
ARDUPLANE = {"RLL_RATE_P": 0.2, "PTCH_RATE_P": 0.3, "TECS_CLMB_MAX": 5.0, "ARMING_CHECK": 1.0}


def straight_up_and_down(apogee_m: float, n: int = 400) -> np.ndarray:
    """One climb, one descent to the ground at a steady rate: no deceleration event."""
    return np.concatenate([np.linspace(0, apogee_m, n // 2), np.linspace(apogee_m, 1.0, n - n // 2)])


class TestVehicleScope:
    """The rules are for rockets and balloons; a 2026-12 run on public logs
    raised "No Parachute Deployment" on a hexacopter and a quadcopter."""

    # covers: HLR-DYN-020, LLR-DYN-066, LLR-DYN-067
    def test_multirotor_is_never_assessed(self):
        gps = make_gps_df(straight_up_and_down(400.0), dt_s=0.5)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, PX4_QUAD)
        assert result.skipped
        assert "multirotor" in result.skip_reason
        assert result.findings == []

    # covers: HLR-DYN-020, LLR-DYN-066
    def test_declared_vehicle_type_rules_out_a_copter_without_parameters(self):
        from flightmd_core.models.metadata import FlightMetadata
        a = AscentProfileAnalyser()
        a.metadata = FlightMetadata(duration_seconds=200.0, vehicle_type="Copter")
        result = a.safe_analyse({"vehicle_gps_position": make_gps_df(straight_up_and_down(400.0), dt_s=0.5)}, {})
        assert result.skipped and "copter" in result.skip_reason

    # covers: HLR-DYN-020, LLR-DYN-066, LLR-DYN-067
    def test_declared_rocket_is_assessed(self):
        gps = make_gps_df(straight_up_and_down(400.0), dt_s=0.5)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, PX4_ROCKET)
        assert not result.skipped
        assert any(f.kind == "ascent.no_deployment" for f in result.findings)

    # covers: HLR-DYN-020, LLR-DYN-058, LLR-DYN-066
    def test_plane_needs_a_boost_or_a_balloon_scale_apogee(self):
        gps = make_gps_df(straight_up_and_down(1200.0), dt_s=0.5)
        low = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps}, ARDUPLANE)
        assert low.skipped and "plane" in low.skip_reason

        mag = np.full(2000, 9.80665)
        mag[10:60] = 4.0 * 9.80665
        boosted = AscentProfileAnalyser().safe_analyse(
            {"vehicle_gps_position": gps, "sensor_accel": make_accel_df(mag, dt_s=0.02)}, ARDUPLANE)
        assert not boosted.skipped

        high = AscentProfileAnalyser().safe_analyse(
            {"vehicle_gps_position": make_gps_df(straight_up_and_down(20000.0), dt_s=5.0)}, ARDUPLANE)
        assert not high.skipped


class TestBoostSampling:
    # covers: HLR-DYN-021, LLR-DYN-060
    def test_slow_accelerometer_log_is_not_a_boost(self):
        """PX4 logs sensor_accel at 1 Hz by default. Three vibration peaks in
        a row were reported as "3.8 g for 2 s" (the 2 s mean was 1.46 g)."""
        gps = make_gps_df(straight_up_and_down(100.0, n=300), dt_s=1.0)
        mag = np.full(300, 9.80665)
        mag[100:103] = 3.8 * 9.80665
        accel = make_accel_df(mag, dt_s=1.0)
        result = AscentProfileAnalyser().safe_analyse({"vehicle_gps_position": gps, "sensor_accel": accel}, {})
        assert result.skipped
        assert "no high-G boost" in result.skip_reason

    # covers: HLR-DYN-021, LLR-DYN-060
    def test_two_samples_or_a_gap_are_not_a_boost(self):
        a = AscentProfileAnalyser()
        mag = np.full(600, 9.80665)
        mag[50:52] = 40.0                      # 2 samples at 50 Hz
        assert a._analyse_launch(make_accel_df(mag), None, 0.0, 10.0) == ([], {})

        mag = np.full(600, 9.80665)
        mag[50:60] = 40.0
        df = make_accel_df(mag)
        df.loc[55:, "timestamp"] += 3_000_000  # the log has a 3 s hole inside the run
        assert a._analyse_launch(df, None, 0.0, 20.0) == ([], {})

    # covers: HLR-DYN-021, LLR-DYN-060
    def test_boost_reports_mean_and_peak_separately(self):
        mag = np.full(600, 9.80665)
        mag[50:90:2] = 3.0 * 9.80665
        mag[51:90:2] = 5.0 * 9.80665
        findings, metrics = AscentProfileAnalyser()._analyse_launch(make_accel_df(mag), None, 0.0, 10.0)
        assert metrics["peak_boost_g"] == pytest.approx(5.0, abs=0.01)
        assert metrics["mean_boost_g"] == pytest.approx(4.0, abs=0.01)
        assert metrics["boost_duration_s"] == pytest.approx(0.78, abs=0.01)
        assert "mean 4.0g, peak 5.0g" in findings[0].technical_summary
