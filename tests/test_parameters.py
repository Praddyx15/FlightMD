"""
Tests for ParameterAnalyser — firmware and recommended ranges, per-version
tables, dangerous combos, PX4 and ArduPilot.
"""

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers.parameters import (
    ParameterAnalyser, is_prerelease, load_tables, newer_than_tables, pick_table,
)
from flightmd_core.models.findings import Severity, Category
from flightmd_core.models.metadata import FlightMetadata


def run(params: dict, metadata=None, defaults=None):
    a = ParameterAnalyser()
    a.metadata = metadata
    topics = {}
    if defaults is not None:
        topics["parameter_defaults"] = pd.DataFrame(
            {"timestamp": 0, "name": list(defaults), "default": [float(v) for v in defaults.values()]})
    return a.safe_analyse(topics, params)


def px4(version):
    return FlightMetadata(duration_seconds=60.0, px4_version=version)


def copter(version="ArduCopter V4.7.1 (dbe79216)"):
    return FlightMetadata(duration_seconds=60.0, firmware_version=version, vehicle_type="Copter")


def table(autopilot, series, vehicle=None):
    return next(t for t in load_tables() if t["autopilot"] == autopilot
                and t["series"] == series and t["vehicle"] == vehicle)


def warn_or_worse(result):
    return [f for f in result.findings if f.severity in (Severity.CRITICAL, Severity.WARNING)]


class TestParameterAnalyser:

    # covers: HLR-ANL-011, HLR-ANL-012, HLR-ANL-021, LLR-ANL-078
    def test_default_params_no_findings(self):
        params = {
            "MC_ROLLRATE_P":   0.15,
            "MC_PITCHRATE_P":  0.15,
            "MC_YAWRATE_P":    0.20,
            "MC_ROLLRATE_D":   0.003,
            "MC_PITCHRATE_D":  0.003,
            "MPC_XY_P":        0.95,
            "MPC_XY_VEL_P_ACC": 1.8,
            "BAT_LOW_THR":     0.15,
            "BAT_CRIT_THR":    0.07,
            "COM_RC_LOSS_T":   0.5,
        }
        result = run(params)
        assert not result.skipped
        assert warn_or_worse(result) == []

    # covers: HLR-ANL-011, HLR-ANL-012, HLR-ANL-021, LLR-ANL-078
    @pytest.mark.parametrize("series", [(1, 13), (1, 14), (1, 15), (1, 16)])
    def test_stock_defaults_produce_no_findings(self, series):
        """Every stock PX4 log used to get 7 'deprecated' INFO findings."""
        params = {k: float(e["default"]) for k, e in table("px4", series)["params"].items() if "default" in e}
        params.update({"SYS_AUTOSTART": 4001.0, "LND_FLIGHT_T_LO": 12345.0})
        assert run(params, px4("v%d.%d.0" % series)).findings == []
        assert run(params).findings == []

    # covers: HLR-ANL-020, HLR-ANL-025, LLR-ANL-072, LLR-ANL-073, LLR-ANL-075
    def test_firmware_version_picks_the_table(self):
        """EKF2_DECL_TYPE's default 7 in 1.14 is above 1.15's maximum of 3."""
        assert run({"EKF2_DECL_TYPE": 7.0, "MAV_TYPE": 2}, px4("v1.14.3")).findings == []
        [f] = run({"EKF2_DECL_TYPE": 7.0, "MAV_TYPE": 2}, px4("v1.15.0")).findings
        assert f.kind == "params.above_range"
        assert "firmware's allowed maximum" in f.technical_summary
        assert "PX4 1.15" in f.technical_summary

    # covers: HLR-ANL-020, LLR-ANL-076
    def test_unknown_version_uses_the_widest_range(self):
        assert run({"EKF2_DECL_TYPE": 7.0, "MAV_TYPE": 2}).findings == []

    @pytest.mark.parametrize("autopilot, vehicle, series, expected", [
        ("px4", None, (1, 14), "1.14"),
        ("px4", None, (1, 16), "1.16"),
        ("px4", None, (1, 18), "1.16"),
        ("px4", None, (1, 12), "1.13"),
        ("ardupilot", "copter", (4, 6), "4.6"),
        ("ardupilot", "plane", (4, 8), "4.7"),
    ])
    # covers: HLR-ANL-020, LLR-ANL-073, LLR-ANL-075
    def test_closest_table(self, autopilot, vehicle, series, expected):
        _, source = pick_table(autopilot, vehicle, series)
        assert source.endswith(f"{expected} metadata")

    # covers: HLR-ANL-020, HLR-ANL-025, LLR-ANL-072, LLR-ANL-075
    def test_px4_1_16_values_are_judged_against_1_16(self):
        """1.16 made -1 the default of COM_ARM_BAT_MIN and 1023 that of
        EKF2_GPS_CHECK; against the 1.15 table both were critical."""
        params = {"COM_ARM_BAT_MIN": -1.0, "EKF2_GPS_CHECK": 1023.0, "MAV_TYPE": 2}
        result = run(params, px4("v1.16.2"))
        assert not result.skipped and result.findings == []
        assert result.key_metrics["firmware_limits_checked"] == 1.0
        assert len(run(params, px4("v1.15.0")).findings) == 2

    # covers: HLR-ANL-020, LLR-ANL-098, LLR-ANL-099
    def test_firmware_newer_than_every_table_gets_no_firmware_limit_findings(self):
        newest = max(t["series"] for t in load_tables() if t["autopilot"] == "px4")
        later = px4("v%d.%d.0" % (newest[0], newest[1] + 1))
        result = run({"EKF2_GPS_CHECK": 4095.0, "COM_ARM_BAT_MIN": -2.0, "MAV_TYPE": 2}, later)
        assert not result.skipped and result.findings == []
        assert result.key_metrics["firmware_limits_checked"] == 0.0
        # the hand-kept ranges and the combinations do not depend on the release
        result = run({"MC_YAWRATE_P": 0.01, "BAT_LOW_THR": 0.05, "BAT_CRIT_THR": 0.07, "MAV_TYPE": 2}, later)
        assert sorted(f.kind for f in result.findings) == ["params.bat_thr_inverted", "params.below_range"]
        assert "recommended minimum" in result.findings[0].technical_summary

    # covers: HLR-ANL-020, LLR-ANL-106
    def test_development_build_gets_the_ranges_of_the_releases_around_it(self):
        """A public log reports v1.15.0-dev and carries the 1.16 defaults
        COM_ARM_BAT_MIN = -1 and EKF2_GPS_CHECK = 1023."""
        params = {"COM_ARM_BAT_MIN": -1.0, "EKF2_GPS_CHECK": 1023.0, "MAV_TYPE": 2}
        assert run(params, px4("v1.15.0-dev")).findings == []
        assert len(run(params, px4("v1.15.0")).findings) == 2
        # still a limit: outside every release around it
        [f] = run({"EKF2_GPS_CHECK": 4095.0, "MAV_TYPE": 2}, px4("v1.15.0-dev")).findings
        assert "PX4 1.14 to 1.16 metadata, widest range for a development build" in f.technical_summary

    # covers: LLR-ANL-106
    def test_development_build_table(self):
        merged, source = pick_table("px4", None, (1, 15), prerelease=True)
        assert source == "PX4 1.14 to 1.16 metadata, widest range for a development build"
        assert merged["EKF2_GPS_CHECK"]["max"] == 1023 and merged["COM_ARM_BAT_MIN"]["min"] == -1
        _, source = pick_table("px4", None, (1, 16), prerelease=True)
        assert source.startswith("PX4 1.15 to 1.16 metadata")
        _, source = pick_table("px4", None, (1, 13), prerelease=True)
        assert source.startswith("PX4 1.13 to 1.14 metadata")
        _, source = pick_table("ardupilot", "copter", (4, 7), prerelease=True)
        assert source.startswith("ArduCopter 4.6 to 4.7 metadata")

    # covers: LLR-ANL-106
    @pytest.mark.parametrize("version, expected", [
        ("v1.15.0-dev", True), ("v1.16.0-alpha", True), ("v1.14.0-beta", True), ("v1.15.0-rc", True),
        ("v1.15.4", False), (None, False),
    ])
    def test_is_prerelease(self, version, expected):
        assert is_prerelease(px4(version), "px4") is expected

    # covers: LLR-ANL-106
    def test_is_prerelease_ardupilot(self):
        assert is_prerelease(copter("ArduCopter V4.7.0-dev (1234abcd)"), "ardupilot")
        assert is_prerelease(copter("ArduCopter V4.6.0-beta3 (1234abcd)"), "ardupilot")
        assert not is_prerelease(copter("ArduCopter V4.6.3 (3fc7011a)"), "ardupilot")
        assert not is_prerelease(None, "px4")

    # covers: LLR-ANL-098
    def test_newer_than_tables(self):
        assert newer_than_tables("px4", None, (1, 17))
        assert newer_than_tables("px4", None, (2, 0))
        assert not newer_than_tables("px4", None, (1, 16))
        assert not newer_than_tables("px4", None, (1, 10))
        assert not newer_than_tables("px4", None, None)
        assert newer_than_tables("ardupilot", "plane", (4, 8))
        assert not newer_than_tables("ardupilot", "copter", (4, 3))
        assert not newer_than_tables("betaflight", None, (4, 5))

    # covers: HLR-ANL-021, HLR-ANL-025, LLR-ANL-071, LLR-ANL-079
    def test_recommended_range_says_why(self):
        [f] = run({"MC_YAWRATE_P": 0.01, "MAV_TYPE": 2}, px4("v1.14.0")).findings
        assert "recommended minimum" in f.technical_summary
        assert "no feedback" in f.technical_summary
        assert f.param_changes[0].suggested_value == 0.2

    # covers: HLR-ANL-021, HLR-ANL-023, LLR-ANL-082
    def test_reboot_required_is_mentioned(self):
        [f] = run({"IMU_DGYRO_CUTOFF": 2000.0, "MAV_TYPE": 2}, px4("v1.14.0")).findings
        assert "reboot" in f.recommendation.lower()
        assert f.param_changes[0].suggested_value == 30.0

    # covers: HLR-ANL-021, HLR-ANL-023, LLR-ANL-082
    def test_range_finding_lists_its_param(self):
        [f] = run({"MC_ROLLRATE_P": 0.7}).findings
        assert f.params == ["MC_ROLLRATE_P"]

    @pytest.mark.parametrize("name", [
        "MC_ACRO_EXPO", "MC_ACRO_EXPO_Y", "MC_ACRO_SUPEXPO", "MC_ACRO_SUPEXPOY",
        "EKF2_MAG_DECL", "LND_FLIGHT_T_LO", "LND_FLIGHT_T_HI",
    ])
    def test_live_params_are_not_deprecated(self, name):
        assert run({name: 0.5, "SYS_AUTOSTART": 4001}).findings == []

    def test_live_param_is_not_called_deprecated(self):
        """MPC_VELD_LP is in PX4 1.13-1.15's metadata; it used to be flagged."""
        assert run({"MPC_VELD_LP": 5.0}).findings == []

    # covers: HLR-ANL-023, LLR-ANL-070
    def test_float32_values_on_the_bound_are_in_range(self):
        """Autopilots store float32, so 0.05 arrives as 0.05000000074505806.
        On the bound is in range."""
        params = {name: float(np.float32(v)) for name, v in {
            "MC_ROLLRATE_P": 0.01, "MPC_THR_MIN": 0.4, "BAT_CRIT_THR": 0.25, "MC_ROLLRATE_D": 0.01,
        }.items()}
        assert run(params).findings == []

    # covers: HLR-ANL-023, LLR-ANL-070
    def test_reported_values_are_not_float_noise(self):
        result = run({"MC_ROLLRATE_P": float(np.float32(0.7))})
        f = result.findings[0]
        assert "0.7" in f.technical_summary
        assert "0.699999" not in f.technical_summary
        assert f.param_changes[0].current_value == 0.7

    # covers: HLR-ANL-021, HLR-ANL-025, LLR-ANL-071, LLR-ANL-080
    def test_param_above_safe_range_warning(self):
        result = run({"MC_ROLLRATE_P": 0.7})
        assert any(f.severity in (Severity.WARNING, Severity.CRITICAL) for f in result.findings)

    def test_param_below_safe_range_warning(self):
        result = run({"MC_ROLLRATE_P": 0.001})
        assert any("below" in f.title.lower() for f in result.findings)

    # covers: HLR-ANL-021, LLR-ANL-080
    def test_negative_gain_with_zero_minimum_is_critical(self):
        """min == 0 used to make the severity maths negative, so a negative D
        gain never reached CRITICAL."""
        result = run({"MC_ROLLRATE_D": -0.002})
        assert [f.severity for f in result.findings] == [Severity.CRITICAL]

    # covers: HLR-ANL-021, LLR-ANL-080
    def test_far_above_range_is_critical(self):
        result = run({"MC_ROLLRATE_D": 0.05})   # 5x the PX4 maximum
        assert [f.severity for f in result.findings] == [Severity.CRITICAL]

    def test_disarm_land_disabled_is_allowed(self):
        """COM_DISARM_LAND = -1 disables auto-disarm; PX4 allows it."""
        assert run({"COM_DISARM_LAND": -1.0}).findings == []

    def test_thr_min_zero_is_flagged(self):
        """MPC_THR_MIN = 0 lets the motors stop in flight."""
        result = run({"MPC_THR_MIN": 0.0})
        assert any("below" in f.title.lower() for f in result.findings)

    # covers: HLR-ANL-023, LLR-ANL-081
    def test_suggested_value_is_firmware_default_not_range_edge(self):
        result = run({"MC_ROLLRATE_P": 0.001})
        rec = result.findings[0].param_changes[0]
        assert rec.suggested_value == 0.15

    # covers: HLR-ANL-001, HLR-ANL-020, LLR-ANL-077
    def test_multicopter_ranges_skipped_on_fixed_wing(self):
        params = {"MAV_TYPE": 1, "MC_ROLLRATE_P": 0.9, "MPC_XY_P": 1.8, "MPC_XY_VEL_P_ACC": 1.2}
        assert run(params).findings == []

    def test_ardupilot_params_are_assessed(self):
        result = run({"ATC_RAT_RLL_P": 0.135, "FRAME_CLASS": 1}, copter())
        assert not result.skipped
        assert result.findings == []

    # covers: HLR-ANL-020, HLR-ANL-021, LLR-ANL-074, LLR-ANL-079
    def test_ardupilot_out_of_firmware_range(self):
        [f] = run({"ATC_RAT_RLL_P": 0.9, "FRAME_CLASS": 1}, copter()).findings
        assert f.kind == "params.above_range"
        assert "ArduCopter 4.7" in f.technical_summary
        rec = f.param_changes[0]
        # no defaults in ArduPilot's metadata, so the bound is suggested
        assert rec.suggested_value == 0.5
        assert rec.change_direction == "decrease"

    # covers: HLR-ANL-020, LLR-ANL-076
    def test_ardupilot_without_version_still_checks(self):
        [f] = run({"ATC_RAT_RLL_P": 0.9, "FRAME_CLASS": 1}).findings
        assert f.kind == "params.above_range"

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_ardupilot_battery_failsafes_inverted(self):
        result = run({"BATT_LOW_VOLT": 10.5, "BATT_CRT_VOLT": 10.8, "FRAME_CLASS": 1}, copter())
        [f] = [f for f in result.findings if f.kind == "params.bat_thr_inverted"]
        assert f.severity == Severity.CRITICAL
        assert f.params == ["BATT_LOW_VOLT", "BATT_CRT_VOLT"]
        assert f.param_changes == []

    # covers: HLR-ANL-022, LLR-ANL-084
    def test_ardupilot_disabled_failsafe_is_not_inverted(self):
        result = run({"BATT_LOW_VOLT": 0.0, "BATT_CRT_VOLT": 10.8, "FRAME_CLASS": 1}, copter())
        assert not any(f.kind == "params.bat_thr_inverted" for f in result.findings)

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_ardupilot_arming_checks_off(self):
        result = run({"ARMING_CHECK": 0.0, "FRAME_CLASS": 1}, copter("ArduCopter V4.6.3"))
        assert [f.kind for f in result.findings] == ["params.arming_checks_off"]

    # covers: HLR-ANL-022, LLR-ANL-084
    def test_px4_combos_dont_run_on_ardupilot(self):
        result = run({"COM_RC_LOSS_T": 0.1, "FRAME_CLASS": 1, "ATC_RAT_RLL_P": 0.1}, copter())
        assert not any(f.kind == "params.rc_loss_short" for f in result.findings)

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_inverted_battery_thresholds_critical(self):
        result = run({"MAV_TYPE": 2, "BAT_LOW_THR": 0.05, "BAT_CRIT_THR": 0.10})
        critical = [f for f in result.findings if f.severity == Severity.CRITICAL]
        assert any("battery" in f.title.lower() for f in critical)

    # covers: HLR-ANL-022, HLR-ANL-023, LLR-ANL-085, LLR-ANL-086
    def test_combo_findings_carry_a_param_change(self):
        """Copy-All used to miss every dangerous-combination fix."""
        result = run({"MAV_TYPE": 2, "BAT_LOW_THR": 0.05, "BAT_CRIT_THR": 0.10})
        combo = next(f for f in result.findings if f.kind == "params.bat_thr_inverted")
        assert len(combo.param_changes) == 1
        rec = combo.param_changes[0]
        assert rec.param_name == "BAT_LOW_THR"
        assert rec.suggested_value > 0.10
        assert "BAT_CRIT_THR=0.1" in combo.technical_summary
        assert combo.params == ["BAT_LOW_THR", "BAT_CRIT_THR"]

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_oscillation_risk_combo_warning(self):
        result = run({"MC_ROLLRATE_P": 0.35, "MC_ROLLRATE_D": 0.0005})
        combo = [f for f in result.findings if f.kind == "params.rate_p_high_d_low"]
        assert len(combo) == 1
        assert combo[0].severity == Severity.WARNING
        assert combo[0].param_changes[0].param_name == "MC_ROLLRATE_D"

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_short_rc_loss_timeout_warning(self):
        result = run({"COM_RC_LOSS_T": 0.1})
        assert any(f.kind == "params.rc_loss_short" for f in result.findings)

    # covers: HLR-ANL-001, HLR-ANL-020, LLR-ANL-077
    def test_always_applicable(self):
        analyser = ParameterAnalyser()
        assert analyser.is_applicable(set())
        assert analyser.is_applicable({"some_random_topic"})

    # covers: HLR-ANL-001, HLR-ANL-020, LLR-ANL-077
    def test_empty_params_skipped(self):
        assert run({}).skipped

    def test_category_is_parameters(self):
        for f in run({"MC_ROLLRATE_P": 0.8}).findings:
            assert f.category == Category.PARAMETERS

    # covers: HLR-ANL-022, LLR-ANL-083
    def test_position_loop_instability_combo(self):
        result = run({"MPC_XY_P": 1.8, "MPC_XY_VEL_P_ACC": 1.2})
        assert any(f.kind == "params.pos_loop_risk" for f in result.findings)

    # covers: HLR-ANL-011, HLR-ANL-012, HLR-ANL-021, LLR-ANL-078
    def test_health_score_penalised(self):
        assert run({"MAV_TYPE": 2, "BAT_LOW_THR": 0.05, "BAT_CRIT_THR": 0.10}).health_score < 100.0

    # covers: HLR-ANL-021, HLR-ANL-023, LLR-ANL-082
    def test_below_safe_range_emits_structured_param_change(self):
        result = run({"MC_ROLLRATE_P": 0.001})
        below = [f for f in result.findings if "below" in f.title.lower()]
        rec = below[0].param_changes
        assert len(rec) == 1
        assert rec[0].param_name == "MC_ROLLRATE_P"
        assert rec[0].current_value == 0.001
        assert rec[0].change_direction == "increase"
        assert rec[0].suggested_value > rec[0].current_value

    # covers: HLR-ANL-021, HLR-ANL-023, LLR-ANL-082
    def test_above_safe_range_emits_structured_param_change(self):
        result = run({"MC_ROLLRATE_P": 0.7})
        above = [f for f in result.findings if "above" in f.title.lower()]
        rec = above[0].param_changes
        assert len(rec) == 1
        assert rec[0].param_name == "MC_ROLLRATE_P"
        assert rec[0].current_value == 0.7
        assert rec[0].change_direction == "decrease"
        assert rec[0].suggested_value < rec[0].current_value


# covers: HLR-ANL-021, LLR-ANL-114
@pytest.mark.parametrize("name, value", [
    ("LND_FLIGHT_T_LO", -1300640000.0),   # low half of an unsigned 64-bit count, read as signed
    ("LND_FLIGHT_T_HI", -3.0),
    ("COM_FLIGHT_UUID", -7.0),
])
def test_px4_counters_the_firmware_writes_are_not_range_checked(name, value):
    """PR-060: LND_FLIGHT_T_LO = -1.3e9 was a critical finding with a change sheet entry."""
    assert params_tables_min(name) == 0
    result = run({"MC_ROLLRATE_P": 0.15, name: value})
    assert not result.skipped
    assert result.findings == []
    assert result.health_score == 100.0


# covers: HLR-ANL-021, LLR-ANL-114
def test_a_px4_setting_below_its_minimum_is_still_flagged():
    # settings with a counter-like name
    for name in ("COM_POWER_COUNT", "COM_FLT_TIME_MAX"):
        [f] = run({"MC_ROLLRATE_P": 0.15, name: -5.0}).findings
        assert f.kind == "params.below_range"
        assert name in f.title


def params_tables_min(name):
    """The minimum the newest PX4 table gives a parameter."""
    px4 = [t for t in load_tables() if t["autopilot"] == "px4"]
    return max(px4, key=lambda t: t["series"])["params"][name]["min"]


# covers: HLR-ANL-020, LLR-ANL-087
def test_unrecognised_parameter_set_is_not_a_clean_100():
    """PR-030: a set no table knows was checked against PX4, matched nothing and scored 100."""
    px4 = FlightMetadata(duration_seconds=60.0, source_format="px4_ulog")
    result = run({"FOO_GAIN": 1.5, "BAR_RATE": 400.0, "BAZ_MODE": 2.0}, metadata=px4)
    assert result.skipped and not result.assessed
    assert "None of the 3 parameters" in result.skip_reason


class TestArduPilotValuesThatAreNotFaults:
    """ArduPilot's documented ranges leave out values the firmware itself
    uses. Two public logs got 24 and 37 range findings, nearly all for a 0
    that means "off" or for a stock value, with a change sheet to "fix" them."""

    COPTER = {"FRAME_CLASS": 1.0, "ATC_RAT_RLL_P": 0.135}

    def kinds(self, params, defaults=None, version="ArduCopter V4.6.3 (3fc7011a)"):
        result = run({**self.COPTER, **params}, copter(version), defaults)
        assert not result.skipped
        return [(f.kind, f.params) for f in result.findings]

    # covers: HLR-ANL-021, LLR-ANL-101, LLR-ANL-102, LLR-ANL-103
    def test_value_at_the_default_the_log_records_is_not_flagged(self):
        stock = {"PSC_VELZ_IMAX": 1000.0, "PSC_VELZ_I": 0.0, "ATC_RAT_RLL_NTF": 0.0, "FENCE_TOTAL": 0.0,
                 "PSC_ACCZ_FLTT": 0.0}
        assert self.kinds(stock, defaults=stock) == []
        # 1000 against a documented 1 to 8 is a finding when it is not the firmware's own value
        assert self.kinds({"PSC_VELZ_IMAX": 1000.0}, defaults={"PSC_VELZ_IMAX": 4.0}) == [
            ("params.above_range", ["PSC_VELZ_IMAX"])]
        assert self.kinds({"PSC_VELZ_IMAX": 1000.0}) == [("params.above_range", ["PSC_VELZ_IMAX"])]

    # covers: HLR-ANL-021, LLR-ANL-102
    def test_accel_scale_of_an_imu_that_is_not_fitted(self):
        absent = {"INS4_ACCSCAL_X": 0.0, "INS4_ACCSCAL_Y": 0.0, "INS4_ACCSCAL_Z": 0.0, "INS4_ACC_ID": 0.0,
                  "INS_ACC3SCAL_X": 0.0, "INS_ACC3_ID": 0.0}
        defaults = {"INS4_ACCSCAL_X": 1.0, "INS4_ACCSCAL_Y": 1.0, "INS4_ACCSCAL_Z": 1.0, "INS4_ACC_ID": 0.0,
                    "INS_ACC3SCAL_X": 1.0, "INS_ACC3_ID": 0.0}
        assert self.kinds(absent, defaults=defaults) == []
        # the same zero on an IMU that is there is an accelerometer that was never calibrated
        fitted = {**absent, "INS4_ACC_ID": 3867682.0}
        assert self.kinds(fitted, defaults=defaults) == [
            ("params.below_range", ["INS4_ACCSCAL_X"]), ("params.below_range", ["INS4_ACCSCAL_Y"]),
            ("params.below_range", ["INS4_ACCSCAL_Z"])]

    # covers: HLR-ANL-021, HLR-ANL-025, LLR-ANL-100, LLR-ANL-102
    def test_zero_the_metadata_gives_a_meaning(self):
        """BRD_VSERVO_MIN: "0 to disable the check". MOT_BAT_VOLT_MAX: "0 = Disabled"."""
        params = {"BRD_VSERVO_MIN": 0.0, "MOT_BAT_VOLT_MAX": 0.0}
        assert table("ardupilot", (4, 6), "copter")["params"]["BRD_VSERVO_MIN"]["zero"] is True
        assert self.kinds(params, defaults={"BRD_VSERVO_MIN": 4.5, "MOT_BAT_VOLT_MAX": 16.8}) == []
        # a non-zero value below the range is still a finding
        assert self.kinds({"BRD_VSERVO_MIN": 1.0}, defaults={"BRD_VSERVO_MIN": 0.0}) == [
            ("params.below_range", ["BRD_VSERVO_MIN"])]

    # covers: HLR-ANL-021, LLR-ANL-102
    def test_zero_with_no_defaults_in_the_log_is_not_flagged(self):
        """Logs before ArduPilot 4.4, and telemetry logs, record no defaults."""
        assert self.kinds({"ATC_RAT_RLL_NTF": 0.0, "PSC_VELZ_I": 0.0, "FENCE_TOTAL": 0.0, "INS_HNTCH_FREQ": 0.0}) == []

    # covers: HLR-ANL-021, HLR-ANL-023, LLR-ANL-102, LLR-ANL-103
    def test_zero_that_is_neither_default_nor_documented_is_flagged(self):
        result = run({**self.COPTER, "INS_HNTCH_FREQ": 0.0, "VISO_POS_M_NSE": 0.01}, copter("ArduCopter V4.6.3"),
                     {"INS_HNTCH_FREQ": 80.0, "VISO_POS_M_NSE": 0.2})
        by_param = {f.params[0]: f for f in result.findings}
        assert sorted(by_param) == ["INS_HNTCH_FREQ", "VISO_POS_M_NSE"]
        # the default the log records is the suggestion, not the edge of the range
        assert by_param["INS_HNTCH_FREQ"].param_changes[0].suggested_value == 80.0
        assert by_param["VISO_POS_M_NSE"].param_changes[0].suggested_value == 0.2

    # covers: LLR-ANL-101
    def test_log_defaults(self):
        from flightmd_core.analysers.parameters import log_defaults
        assert log_defaults({}) == {}
        assert log_defaults({"parameter_defaults": pd.DataFrame({"timestamp": [0]})}) == {}
        df = pd.DataFrame({"timestamp": [0, 0, 0], "name": ["A", "B", "C"], "default": [0.135, float("nan"), 3.0]})
        assert log_defaults({"parameter_defaults": df}) == {"A": 0.135, "C": 3.0}


# covers: LLR-ANL-100
@pytest.mark.parametrize("doc, codes, expected", [
    ("Minimum voltage on the servo rail to allow the aircraft to arm. 0 to disable the check.", [], True),
    ("Recommend 4.2 * cell count, 0 = Disabled", [], True),
    ("If 0, uses Q_PILOT_SPD_UP value.", [], True),
    ("If set to 0 there is no limit on takeoff time.", [], True),
    ("When this is zero the Q_TILT_RATE_UP value is used.", [], True),
    ("Roll Target notch filter index", ["0", "1"], True),
    ("Roll Target notch filter index", [], False),
    ("Set to a postive value > 1.0 to enable.", [], False),
    ("Do not set to 0 or the vehicle will not fly.", [], False),
    ("This should never be set to zero.", [], False),
])
def test_zero_documented(doc, codes, expected):
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "gen_param_tables.py")
    spec = importlib.util.spec_from_file_location("gen_param_tables", path)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert gen.zero_documented(doc, codes) is expected
