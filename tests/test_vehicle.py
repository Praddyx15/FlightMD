"""
Which autopilot and vehicle a log is from: the sources in order, what happens when they
disagree, and that every check goes by the one answer.
"""

import numpy as np
import pandas as pd
import pytest

from flightmd_core.analysers.parameters import ParameterAnalyser
from flightmd_core.analysers.registry import load_analysers
from flightmd_core.analysers.vehicle import Vehicle, identify_vehicle
from flightmd_core.models.metadata import FlightMetadata
from flightmd_core.orchestrator import run_analysis

PX4_PARAMS = {"MC_ROLLRATE_P": 0.15, "MC_ROLLRATE_D": 0.003, "EKF2_MAG_TYPE": 0.0}
ARDU_PARAMS = {"ATC_RAT_RLL_P": 0.135, "FRAME_CLASS": 1.0}


def meta(**kw) -> FlightMetadata:
    return FlightMetadata(duration_seconds=60.0, **kw)


# covers: HLR-ANL-008, LLR-ANL-115
@pytest.mark.parametrize("metadata, params, autopilot", [
    (meta(firmware_version="ArduCopter V4.3.5 (abc)", source_format="ardupilot_bin"), ARDU_PARAMS, "ardupilot"),
    (meta(firmware_version="APM:Copter V3.4.6"), {}, "ardupilot"),
    (meta(firmware_version="PX4 1.14.3", autopilot="px4", source_format="mavlink_tlog"), PX4_PARAMS, "px4"),
    # a ULog carries the git hash as its version, so the format is the first thing that says
    (meta(firmware_version="1dacb4cd", source_format="px4_ulog"), {}, "px4"),
    (meta(source_format="ardupilot_log"), {}, "ardupilot"),
    (meta(source_format="mavlink_tlog", autopilot="ardupilot"), {}, "ardupilot"),
    (meta(source_format="mavlink_tlog"), PX4_PARAMS, "px4"),
    (meta(source_format="betaflight_bbl", firmware_version="Betaflight / STM32F7X2 4.4.2"), {}, "betaflight"),
    (meta(source_format="dji_txt", vehicle_type="Copter"), {}, "dji"),
    (meta(source_format="mavlink_tlog"), {"SOME_PARAM": 1.0}, "unknown"),
    (None, ARDU_PARAMS, "ardupilot"),
])
def test_the_strongest_source_decides(metadata, params, autopilot):
    vehicle, warnings = identify_vehicle(metadata, params)
    assert vehicle.autopilot == autopilot
    assert warnings == []


# covers: HLR-ANL-008, LLR-ANL-115, LLR-ANL-116
def test_firmware_beats_the_parameter_names_and_the_report_says_so():
    """The old sample logs: an ArduCopter banner over PX4 parameters, judged as PX4."""
    vehicle, warnings = identify_vehicle(
        meta(firmware_version="ArduCopter V4.3.5 (sample)", source_format="ardupilot_bin", vehicle_type="Copter"),
        PX4_PARAMS)
    assert vehicle == Vehicle("ardupilot", "multirotor")
    assert warnings == [
        'This log is treated as ArduPilot because its firmware reports "ArduCopter V4.3.5 (sample)", although '
        "its parameters are named like PX4's. Parameter checks and advice are for ArduPilot only."
    ]


# covers: LLR-ANL-116
def test_every_source_that_disagrees_gets_a_warning():
    _, warnings = identify_vehicle(
        meta(firmware_version="PX4 1.14.0", autopilot="ardupilot", source_format="mavlink_tlog"), ARDU_PARAMS)
    assert len(warnings) == 2
    assert "HEARTBEAT" in warnings[0] and "parameters" in warnings[1]


# covers: HLR-ANL-008, LLR-ANL-115
@pytest.mark.parametrize("metadata, params, frame", [
    (meta(firmware_version="ArduPlane V4.6.2", vehicle_type="Plane"), {"Q_ENABLE": 1.0}, "vtol"),
    (meta(firmware_version="ArduPlane V4.6.2", vehicle_type="Plane"), {"Q_ENABLE": 0.0}, "fixed_wing"),
    # a download that lost its parameters still has the firmware's name
    (meta(firmware_version="ArduCopter V4.5.7", vehicle_type="Copter"), {}, "multirotor"),
    (meta(source_format="px4_ulog", vehicle_type="VTOL"), {"MC_ROLLRATE_P": 0.1}, "vtol"),
    (meta(source_format="px4_ulog", vehicle_type="PX4"), {}, "unknown"),
    (meta(source_format="dji_txt", vehicle_type="Copter"), {}, "multirotor"),
])
def test_frame(metadata, params, frame):
    assert identify_vehicle(metadata, params)[0].frame == frame


# covers: LLR-ANL-117
@pytest.mark.parametrize("params, kind", [
    ({"MAV_TYPE": 22.0, "VT_TYPE": 0.0}, "tailsitter"),
    ({"MAV_TYPE": 22.0, "VT_TYPE": 1.0}, "tiltrotor"),
    ({"MAV_TYPE": 22.0, "VT_TYPE": 2.0}, "standard"),
    ({"MAV_TYPE": 22.0}, None),
    ({"Q_ENABLE": 1.0, "Q_TILT_ENABLE": 1.0, "Q_TAILSIT_ENABLE": 0.0}, "tiltrotor"),
    ({"Q_ENABLE": 1.0, "Q_TILT_ENABLE": 0.0, "Q_TAILSIT_ENABLE": 1.0}, "tailsitter"),
    ({"Q_ENABLE": 1.0, "Q_TILT_ENABLE": 0.0, "Q_TAILSIT_ENABLE": 0.0}, "standard"),
    # before 4.2: no enable parameters
    ({"Q_ENABLE": 1.0, "Q_TILT_MASK": 3.0, "Q_FRAME_CLASS": 1.0}, "tiltrotor"),
    ({"Q_ENABLE": 1.0, "Q_TILT_MASK": 0.0, "Q_FRAME_CLASS": 10.0}, "tailsitter"),
])
def test_vtol_kind(params, kind):
    vehicle, _ = identify_vehicle(None, params)
    assert (vehicle.frame, vehicle.vtol_kind) == ("vtol", kind)


# covers: LLR-ANL-118
def test_every_check_gets_the_same_vehicle():
    vehicle = Vehicle("ardupilot", "vtol", "tiltrotor")
    analysers = load_analysers(metadata=meta(), vehicle=vehicle)
    assert all(a.identity(PX4_PARAMS) is vehicle for a in analysers)
    # run on its own, a check works it out from what it has
    assert ParameterAnalyser().identity(PX4_PARAMS).autopilot == "px4"


# covers: LLR-ANL-077
def test_parameters_of_an_unknown_autopilot_are_not_judged_as_px4():
    result = ParameterAnalyser().analyse({}, {"SOME_PARAM": 1.0, "BAT_LOW_THR": 0.01})
    assert result.skipped and result.findings == []
    assert "does not say which autopilot" in result.skip_reason


async def _report(monkeypatch, tmp_path, metadata, params):
    t = np.arange(0, 60_000_000, 10_000)
    rates = pd.DataFrame({"timestamp": t, "rollspeed": 0.5 * np.sin(2 * np.pi * 5 * t / 1e6),
                          "pitchspeed": 0.0, "yawspeed": 0.0})
    monkeypatch.setattr("flightmd_core.orchestrator.detect_format", lambda p: metadata.source_format)
    monkeypatch.setattr("flightmd_core.orchestrator._parse_with_limit",
                        lambda *a: ({"vehicle_angular_velocity": rates}, params, metadata))
    log = tmp_path / "x.bin"
    log.write_bytes(b"x")
    return await run_analysis(str(log), "x.bin", 1)


# covers: HLR-ANL-008, LLR-ANL-116, LLR-ANL-118
@pytest.mark.asyncio
async def test_no_px4_name_reaches_the_report_of_an_ardupilot_log(monkeypatch, tmp_path):
    metadata = meta(firmware_version="ArduCopter V4.3.5", source_format="ardupilot_bin", vehicle_type="Copter")
    report = await _report(monkeypatch, tmp_path, metadata, dict(PX4_PARAMS))
    assert (report.metadata.autopilot, report.metadata.vehicle_frame) == ("ardupilot", "multirotor")
    assert any("treated as ArduPilot" in w for w in report.metadata.parse_warnings)
    advice = [p for f in report.findings for p in f.params]
    assert any(f.kind.startswith("oscillation") for f in report.findings)
    assert not any(p.startswith(("MC_", "EKF2_", "IMU_")) for p in advice)
