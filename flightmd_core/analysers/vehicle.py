"""
Which autopilot and what kind of vehicle a log is from, so advice names
parameters the vehicle actually uses (MC_* on a PX4 plane would retune its
VTOL hover gains, not the wing).

identify_vehicle() decides it once per log, from the strongest evidence the
log has: the firmware string, then the autopilot type a telemetry log's
HEARTBEAT carries, then the log format, and the parameter names only when
nothing else says. load_analysers() hands the answer to every check.

autopilot: "px4" | "ardupilot" | "betaflight" | "dji" | "unknown"
frame:     "multirotor" | "fixed_wing" | "vtol" | "rover" | "unknown"
vtol_kind: "standard" | "tiltrotor" | "tailsitter" | None (not a VTOL, or not said)
"""

import re
from dataclasses import dataclass, replace
from typing import Optional


@dataclass(frozen=True)
class Vehicle:
    autopilot: str
    frame: str
    vtol_kind: Optional[str] = None


# PX4 MAV_TYPE (MAVLink MAV_TYPE enum)
_PX4_MAV_TYPE = {
    1: "fixed_wing",
    2: "multirotor", 3: "multirotor", 4: "multirotor", 13: "multirotor",
    14: "multirotor", 15: "multirotor", 29: "multirotor",
    10: "rover", 11: "rover",
    19: "vtol", 20: "vtol", 21: "vtol", 22: "vtol", 23: "vtol",
}

_ARDU_MARKERS = ("ATC_", "INS_", "AHRS_", "SYSID_", "SERVO1_", "ARMING_CHECK",
                 "BATT_MONITOR", "RLL2SRV_", "Q_ENABLE", "FRAME_CLASS")
_PX4_MARKERS = ("MAV_TYPE", "SYS_AUTOSTART", "EKF2_", "MPC_", "MC_", "COM_", "NAV_DLL_")


# the start of a firmware string, "ArduCopter V4.3.5 (...)" or "PX4 v1.14.3"
_FIRMWARE = [
    ("ardupilot", re.compile(r"(Ardu(Copter|Plane|Rover|Sub|Pilot)|APM:|Blimp|AntennaTracker)")),
    ("px4", re.compile(r"PX4", re.IGNORECASE)),
    ("betaflight", re.compile(r"(Betaflight|Cleanflight|INAV|EmuFlight)", re.IGNORECASE)),
]
# formats only one autopilot writes; a .tlog can be from anything
_FORMAT = {
    "px4_ulog": "px4",
    "ardupilot_bin": "ardupilot", "ardupilot_log": "ardupilot",
    "betaflight_bbl": "betaflight",
    "dji_txt": "dji",
}
AUTOPILOT_NAMES = {"px4": "PX4", "ardupilot": "ArduPilot", "betaflight": "Betaflight", "dji": "DJI"}

# FlightMetadata.vehicle_type, which the parsers take from the firmware string,
# the HEARTBEAT or vehicle_status
_TYPE_FRAME = {
    "copter": "multirotor", "helicopter": "multirotor",
    "plane": "fixed_wing", "vtol": "vtol",
    "rover": "rover", "boat": "rover",
}


def _px4_frame(params: dict) -> str:
    """@relation(LLR-ANL-026, scope=function)"""
    mav_type = params.get("MAV_TYPE")
    if mav_type is not None and int(mav_type) in _PX4_MAV_TYPE:
        return _PX4_MAV_TYPE[int(mav_type)]

    # airframe id ranges from PX4's ROMFS init.d/airframes
    autostart = int(params.get("SYS_AUTOSTART", 0) or 0)
    if 13000 <= autostart < 14000:
        return "vtol"
    if 2000 <= autostart < 4000:
        return "fixed_wing"
    if 4000 <= autostart < 17000:
        return "multirotor"
    if 50000 <= autostart < 61000:
        return "rover"

    # every PX4 build carries both MC_* and FW_* params, so this last guess
    # only works on trimmed sets (tests, hand-made files)
    if "VT_TYPE" in params:
        return "vtol"
    if "MC_ROLLRATE_P" in params and "FW_RR_P" not in params:
        return "multirotor"
    if "FW_RR_P" in params and "MC_ROLLRATE_P" not in params:
        return "fixed_wing"
    return "unknown"


def _ardupilot_frame(params: dict) -> str:
    """@relation(LLR-ANL-027, scope=function)"""
    if "ATC_STR_RAT_P" in params or "CRUISE_THROTTLE" in params:
        return "rover"
    if params.get("Q_ENABLE", 0) >= 1:
        return "vtol"
    if "FRAME_CLASS" in params or "ATC_RAT_RLL_P" in params:
        return "multirotor"
    if any(k in params for k in ("RLL_RATE_P", "RLL2SRV_P", "PTCH2SRV_P", "TECS_CLMB_MAX")):
        return "fixed_wing"
    return "unknown"


def vehicle_from_params(params: dict) -> Vehicle:
    """What the parameter names alone say. The weakest evidence there is;
    checks use the identity of identify_vehicle() instead.

    @relation(LLR-ANL-025, scope=function)"""
    keys = list(params)
    if any(k.startswith(_ARDU_MARKERS) for k in keys):
        return Vehicle("ardupilot", _ardupilot_frame(params))
    if any(k.startswith(_PX4_MARKERS) for k in keys):
        return Vehicle("px4", _px4_frame(params))
    return Vehicle("unknown", "unknown")


def _vtol_kind(autopilot: str, params: dict) -> Optional[str]:
    """@relation(LLR-ANL-117, scope=function)"""
    if autopilot == "px4":
        # VT_TYPE in vtol_att_control_params.c
        return {0: "tailsitter", 1: "tiltrotor", 2: "standard"}.get(params.get("VT_TYPE"))
    if autopilot != "ardupilot" or params.get("Q_ENABLE", 0) < 1:
        return None
    # Q_TAILSIT_ENABLE and Q_TILT_ENABLE came with 4.2; before that a tailsitter was
    # frame class 10 (or had Q_TAILSIT_MOTMX) and a tiltrotor had a Q_TILT_MASK
    if "Q_TAILSIT_ENABLE" in params:
        tailsitter = params["Q_TAILSIT_ENABLE"] > 0
    else:
        tailsitter = params.get("Q_FRAME_CLASS") == 10 or params.get("Q_TAILSIT_MOTMX", 0) > 0
    if tailsitter:
        return "tailsitter"
    if params.get("Q_TILT_ENABLE", params.get("Q_TILT_MASK", 0)) > 0:
        return "tiltrotor"
    return "standard"


def _autopilot_evidence(metadata) -> list[tuple[str, str]]:
    """(autopilot, where it says so), strongest first.

    @relation(LLR-ANL-115, scope=function)"""
    out = []
    firmware = getattr(metadata, "firmware_version", None) or ""
    for name, pattern in _FIRMWARE:
        if pattern.match(firmware):
            out.append((name, f'its firmware reports "{firmware}"'))
            break
    sent = getattr(metadata, "autopilot", None)
    if sent in AUTOPILOT_NAMES:
        out.append((sent, f"its HEARTBEAT messages say {AUTOPILOT_NAMES[sent]}"))
    fmt = _FORMAT.get(getattr(metadata, "source_format", None) or "")
    if fmt:
        out.append((fmt, f"the log format is {AUTOPILOT_NAMES[fmt]}'s"))
    return out


def identify_vehicle(metadata, params: dict) -> tuple[Vehicle, list[str]]:
    """The vehicle this log is from, and a plain warning for each source that
    disagrees with the one that decided. What no source says stays "unknown".

    @relation(LLR-ANL-115, LLR-ANL-116, scope=function)"""
    evidence = _autopilot_evidence(metadata)
    guess = vehicle_from_params(params)
    if guess.autopilot != "unknown":
        evidence.append((guess.autopilot, f"its parameters are named like {AUTOPILOT_NAMES[guess.autopilot]}'s"))
    if not evidence:
        return Vehicle("unknown", "unknown"), []

    autopilot, why = evidence[0]
    warnings = [
        f"This log is treated as {AUTOPILOT_NAMES[autopilot]} because {why}, although {other_why}. "
        f"Parameter checks and advice are for {AUTOPILOT_NAMES[autopilot]} only."
        for other, other_why in evidence[1:] if other != autopilot
    ]

    declared = _TYPE_FRAME.get((getattr(metadata, "vehicle_type", None) or "").lower(), "unknown")
    if autopilot == "px4":
        frame = _px4_frame(params) if guess.autopilot != "ardupilot" else "unknown"
        # vehicle_status.is_vtol is the firmware's own word for it
        if declared == "vtol" or frame == "unknown":
            frame = declared
    elif autopilot == "ardupilot":
        frame = _ardupilot_frame(params) if guess.autopilot != "px4" else "unknown"
        # the firmware is built per vehicle, so its name settles everything but the QuadPlane
        if declared != "unknown" and not (declared == "fixed_wing" and frame == "vtol"):
            frame = declared
    else:
        frame = declared
    vehicle = Vehicle(autopilot, frame)
    if frame == "vtol":
        vehicle = replace(vehicle, vtol_kind=_vtol_kind(autopilot, params))
    return vehicle, warnings


# Every (P, D) name the roll/pitch/yaw rate loops have had, newest firmware first.
# No entry = no such gain or no safe single-parameter advice. Checked in the sources:
# PX4 has FW_*_D since 1.14 (fw_rate_control_params.c), ArduPlane RLL_RATE_* since 4.1
# and RLL2SRV_* until 4.0 (AP_RollController.cpp), ArduCopter ATC_RAT_* since 3.4
# and RATE_* until 3.3.
RATE_GAINS = {
    ("px4", "multirotor"): {
        "roll":  [("MC_ROLLRATE_P", "MC_ROLLRATE_D")],
        "pitch": [("MC_PITCHRATE_P", "MC_PITCHRATE_D")],
        "yaw":   [("MC_YAWRATE_P", "MC_YAWRATE_D")],
    },
    ("px4", "fixed_wing"): {
        "roll":  [("FW_RR_P", "FW_RR_D")],
        "pitch": [("FW_PR_P", "FW_PR_D")],
        "yaw":   [("FW_YR_P", "FW_YR_D")],
    },
    ("ardupilot", "multirotor"): {
        "roll":  [("ATC_RAT_RLL_P", "ATC_RAT_RLL_D"), ("RATE_RLL_P", "RATE_RLL_D")],
        "pitch": [("ATC_RAT_PIT_P", "ATC_RAT_PIT_D"), ("RATE_PIT_P", "RATE_PIT_D")],
        "yaw":   [("ATC_RAT_YAW_P", "ATC_RAT_YAW_D"), ("RATE_YAW_P", "RATE_YAW_D")],
    },
    ("ardupilot", "fixed_wing"): {
        "roll":  [("RLL_RATE_P", "RLL_RATE_D"), ("RLL2SRV_P", "RLL2SRV_D")],
        "pitch": [("PTCH_RATE_P", "PTCH_RATE_D"), ("PTCH2SRV_P", "PTCH2SRV_D")],
    },
}

# The two loops of a VTOL. In forward flight they are the plane's; in hover ArduPlane's
# are Q_A_RAT_* (quadplane.cpp) and PX4's the multirotor ones.
VTOL_RATE_GAINS = {
    ("px4", "hover"): RATE_GAINS["px4", "multirotor"],
    ("px4", "forward"): RATE_GAINS["px4", "fixed_wing"],
    ("ardupilot", "hover"): {
        "roll":  [("Q_A_RAT_RLL_P", "Q_A_RAT_RLL_D")],
        "pitch": [("Q_A_RAT_PIT_P", "Q_A_RAT_PIT_D")],
        "yaw":   [("Q_A_RAT_YAW_P", "Q_A_RAT_YAW_D")],
    },
    ("ardupilot", "forward"): RATE_GAINS["ardupilot", "fixed_wing"],
}


def names_in_log(options: list[tuple], params: dict) -> tuple:
    """Which of `options` (the names one thing has had, newest first) this log's firmware
    uses: the first whose first name is in `params`. A log without any parameters can't
    tell, so it gets a name only when there has never been another; () = none.

    @relation(LLR-ANL-128, scope=function)"""
    for names in options:
        if names[0] in params:
            return names
    return options[0] if not params and len(options) == 1 else ()


def _gains(options: list[tuple], params: dict) -> tuple:
    """@relation(LLR-ANL-028, LLR-ANL-120, scope=function)"""
    p, d = names_in_log(options, params) or (None, None)
    return p, d if d in params or not params else None


def vtol_rate_gain_names(vehicle: Vehicle, axis: str, phase: str, params: dict) -> tuple:
    """(P gain, D gain) of the loop that flies a VTOL in that phase ("hover" or
    "forward"), as this log's firmware names them; None for one the log doesn't have.

    @relation(LLR-ANL-120, scope=function)"""
    return _gains(VTOL_RATE_GAINS.get((vehicle.autopilot, phase), {}).get(axis, []), params)


def rate_gain_names(vehicle: Vehicle, axis: str, params: dict) -> tuple:
    """(P name, D name) for this vehicle and axis, as this log's firmware names them;
    None for one the log doesn't have or we'd not recommend touching (VTOL, rover, unknown).

    @relation(LLR-ANL-028, scope=function)"""
    return _gains(RATE_GAINS.get((vehicle.autopilot, vehicle.frame), {}).get(axis, []), params)
