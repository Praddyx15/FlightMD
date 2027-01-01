"""
ParameterAnalyser: parameters outside their allowed or recommended range,
and dangerous combinations, for PX4 and ArduPilot. Works from the params
dict, not from topics.

Two ranges per parameter:
  firmware-allowed  min/max from the autopilot's own metadata, in
                    data/param_tables/ (scripts/gen_param_tables.py), the
                    table closest to the log's firmware version. Not
                    applied when the log's firmware is newer than every
                    table: releases widen ranges and add values (-1 for
                    "off"), and the old limits would call those wrong.
  recommended       data/param_safe_ranges.json, hand-picked and only where
                    it's tighter than the firmware's (each entry says why)

The firmware default is the suggested value when it sits inside both;
ArduPilot's metadata has no defaults, so there it's the default the log
itself records (ArduPilot 4.4 and later), else the nearest bound.

ArduPilot's ranges are advice to the ground station, not limits the firmware
holds, and many leave out values the firmware itself uses: 0 for "off" or
"not set", the stock value of a controller term nobody tunes. So on
ArduPilot a value is not held against the firmware range when it is the
default the log records, when it is a 0 the parameter's description gives a
meaning, when it is a 0 and the log has no defaults to compare with, or
when it is the calibration of a sensor that isn't fitted (_ap_not_a_fault).

There's no "deprecated parameter" check: a log carries exactly the
parameters its firmware knows, so a name in a log is never stale.

Autopilots store params as float32, so 0.05 arrives as 0.05000000074505806.
Values are rounded back to their float32 decimal form before comparing or
showing them; otherwise every gain that sits exactly on a bound reads as
"above range".

@relation(LLR-ANL-083, scope=file)
"""

import json
import math
import numbers
import os
import re
from functools import lru_cache
from typing import Optional

import numpy as np

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.vehicle import AUTOPILOT_NAMES
from flightmd_core.models.findings import (
    AnalyserResult, Finding, ParamRecommendation, Severity, Category
)

# each condition is (param, op, number or other param); "fix" is
# (param, direction) for the change sheet, suggested value = firmware default
DANGEROUS_COMBOS = [
    {
        "autopilot": "px4",
        "kind": "params.rate_p_high_d_low",
        "when": [("MC_ROLLRATE_P", ">", 0.3), ("MC_ROLLRATE_D", "<", 0.001)],
        "severity": Severity.WARNING,
        "title": "Oscillation Risk: High Rate P + Low Rate D",
        "reason": "MC_ROLLRATE_P > 0.3 with MC_ROLLRATE_D < 0.001 is likely to cause roll oscillation.",
        "fix": ("MC_ROLLRATE_D", "increase"),
    },
    {
        "autopilot": "px4",
        "kind": "params.rate_p_high_d_low",
        "when": [("MC_PITCHRATE_P", ">", 0.3), ("MC_PITCHRATE_D", "<", 0.001)],
        "severity": Severity.WARNING,
        "title": "Oscillation Risk: High Pitch P + Low Pitch D",
        "reason": "MC_PITCHRATE_P > 0.3 with MC_PITCHRATE_D < 0.001 is likely to cause pitch oscillation.",
        "fix": ("MC_PITCHRATE_D", "increase"),
    },
    {
        "autopilot": "px4",
        "kind": "params.pos_loop_risk",
        "when": [("MPC_XY_P", ">", 1.5), ("MPC_XY_VEL_P_ACC", "<", 1.5)],
        "severity": Severity.WARNING,
        "title": "Position Loop Instability Risk",
        "reason": "MPC_XY_P > 1.5 with MPC_XY_VEL_P_ACC < 1.5 may cause position loop oscillation.",
        "fix": ("MPC_XY_P", "decrease"),
    },
    {
        "autopilot": "px4",
        "kind": "params.bat_thr_inverted",
        "when": [("BAT_LOW_THR", "<", "BAT_CRIT_THR")],
        "severity": Severity.CRITICAL,
        "title": "Battery Thresholds Inverted",
        "reason": "BAT_LOW_THR must be greater than BAT_CRIT_THR (e.g. low=0.15, critical=0.07).",
        "fix": ("BAT_LOW_THR", "increase"),
    },
    {
        "autopilot": "px4",
        "kind": "params.rc_loss_short",
        "when": [("COM_RC_LOSS_T", "<", 0.5)],
        "severity": Severity.WARNING,
        "title": "Very Short RC Loss Timeout",
        "reason": "COM_RC_LOSS_T < 0.5s may trigger unintended failsafe on brief signal glitches.",
        "fix": ("COM_RC_LOSS_T", "increase"),
    },
    # 0 switches each ArduPilot battery failsafe off, so only compare set ones
    {
        "autopilot": "ardupilot",
        "kind": "params.bat_thr_inverted",
        "when": [("BATT_LOW_VOLT", ">", 0), ("BATT_CRT_VOLT", ">", 0), ("BATT_LOW_VOLT", "<=", "BATT_CRT_VOLT")],
        "severity": Severity.CRITICAL,
        "title": "Battery Voltage Failsafes Inverted",
        "reason": "BATT_LOW_VOLT must be higher than BATT_CRT_VOLT, or the critical failsafe fires first.",
        "fix": None,
    },
    {
        "autopilot": "ardupilot",
        "kind": "params.bat_thr_inverted",
        "when": [("BATT_LOW_MAH", ">", 0), ("BATT_CRT_MAH", ">", 0), ("BATT_LOW_MAH", "<=", "BATT_CRT_MAH")],
        "severity": Severity.CRITICAL,
        "title": "Battery Capacity Failsafes Inverted",
        "reason": "BATT_LOW_MAH must be higher than BATT_CRT_MAH (both are remaining capacity).",
        "fix": None,
    },
    {
        "autopilot": "ardupilot",
        "kind": "params.arming_checks_off",
        "when": [("ARMING_CHECK", "==", 0)],
        "severity": Severity.WARNING,
        "title": "Pre-Arm Checks Disabled",
        "reason": "ARMING_CHECK = 0 turns off every pre-arm safety check.",
        "fix": None,
    },
]

# multicopter-only params; meaningless on a plane or rover
_MC_PREFIXES = ("MC_", "MPC_")

# units the text reads better without
_QUIET_UNITS = {"norm", "%/100"}

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
TABLE_DIR = os.path.join(DATA_DIR, "param_tables")

# accelerometer scale factors, and the id of the sensor they belong to: 0 = not fitted
_AP_ACCEL_SCALE = re.compile(r"^(INS\d*_ACC\d*)SCAL_[XYZ]$")

# PX4 parameters the firmware writes for its own bookkeeping (marked volatile,
# category system, in its source): the two halves of the total flight time in
# us, an unsigned count kept in signed 32-bit parameters, and the number of the
# next flight. Nobody sets them, so a range says nothing about them.
PX4_FIRMWARE_COUNTERS = frozenset({"LND_FLIGHT_T_HI", "LND_FLIGHT_T_LO", "COM_FLIGHT_UUID"})

_VERSION = re.compile(r"(\d+)\.(\d+)")
_AP_VEHICLE = {"multirotor": "copter", "fixed_wing": "plane", "vtol": "plane", "rover": "rover"}


def f32(v: float) -> float:
    """The decimal the autopilot actually stores: float32, shortest repr.
    Whole numbers are left alone: INT32 params past 2^24 (coordinates, IP
    addresses) would get rounded.

    @relation(LLR-ANL-070, scope=function)"""
    if float(v).is_integer():
        return float(v)
    return float(str(np.float32(v)))


@lru_cache(maxsize=1)
def load_safe_ranges() -> dict:
    """{"px4": {name: {min, max, unit, why}}, "ardupilot": {...}}

    @relation(LLR-ANL-071, scope=function)"""
    with open(os.path.join(DATA_DIR, "param_safe_ranges.json"), encoding="utf-8") as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if not k.startswith("_")}


@lru_cache(maxsize=1)
def load_tables() -> list[dict]:
    """@relation(LLR-ANL-072, scope=function)"""
    tables = []
    for name in sorted(os.listdir(TABLE_DIR)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(TABLE_DIR, name), encoding="utf-8") as f:
            t = json.load(f)
        t["series"] = tuple(int(x) for x in t["version"].split(".")[:2])
        tables.append(t)
    return tables


def firmware_series(metadata, autopilot: str) -> Optional[tuple[int, int]]:
    """@relation(LLR-ANL-073, scope=function)"""
    if metadata is None:
        return None
    fields = ["px4_version", "firmware_version"] if autopilot == "px4" else ["firmware_version"]
    for field in fields:
        m = _VERSION.search(getattr(metadata, field, None) or "")
        if m and int(m.group(1)) > 0:
            return int(m.group(1)), int(m.group(2))
    return None


def ap_vehicle(metadata, frame: str) -> Optional[str]:
    """@relation(LLR-ANL-074, scope=function)"""
    vt = (getattr(metadata, "vehicle_type", None) or "").lower()
    if vt in ("copter", "plane", "rover"):
        return vt
    return _AP_VEHICLE.get(frame)


_PRERELEASE = re.compile(r"\d+\.\d+(?:\.\d+)?-?(?:dev|alpha|beta|rc)", re.IGNORECASE)


def is_prerelease(metadata, autopilot: str) -> bool:
    """True when the firmware version in the log is marked as a development
    build (-dev, -alpha, -beta, -rc) and not a release.

    @relation(LLR-ANL-106, scope=function)"""
    fields = ["px4_version", "firmware_version"] if autopilot == "px4" else ["firmware_version"]
    return any(_PRERELEASE.search(getattr(metadata, f, None) or "") for f in fields) if metadata is not None else False


def _merge(tables) -> dict:
    merged: dict[str, dict] = {}
    for t in sorted(tables, key=lambda t: t["series"]):
        for p, e in t["params"].items():
            m = merged.setdefault(p, {})
            m.update({k: v for k, v in e.items() if k not in ("min", "max")})
            if "min" in e:
                m["min"] = min(m.get("min", e["min"]), e["min"])
            if "max" in e:
                m["max"] = max(m.get("max", e["max"]), e["max"])
    return merged


def pick_table(autopilot: str, vehicle: Optional[str], series, prerelease: bool = False) -> tuple[dict, str]:
    """(params table, which one in words). The table nearest the firmware
    version; with no version, every table of that autopilot merged with the
    widest ranges, so a value valid in any release isn't flagged. A
    development build sits between releases and carries parameters of the
    next one, so it gets the nearest table merged with its neighbours.

    @relation(LLR-ANL-075, LLR-ANL-076, LLR-ANL-106, scope=function)"""
    # print([t["version"] for t in load_tables()])
    cands = [t for t in load_tables() if t["autopilot"] == autopilot
             and (autopilot != "ardupilot" or vehicle is None or t["vehicle"] == vehicle)]
    if not cands:
        return {}, ""
    name = "PX4" if autopilot == "px4" else f"Ardu{(vehicle or 'Pilot').capitalize()}"
    # ArduPilot without a known vehicle merges too: Copter and Plane ranges differ
    if series is not None and (autopilot == "px4" or vehicle is not None):
        best = min(cands, key=lambda t: (abs(t["series"][0] - series[0]) * 100
                                         + abs(t["series"][1] - series[1]), -t["series"][1]))
        label = ".".join(map(str, best["series"]))
        if not prerelease:
            return best["params"], f"{name} {label} metadata"
        ordered = sorted(cands, key=lambda t: t["series"])
        i = ordered.index(best)
        near = ordered[max(0, i - 1):i + 2]
        if len(near) == 1:
            return best["params"], f"{name} {label} metadata"
        first, last = (".".join(map(str, t["series"])) for t in (near[0], near[-1]))
        return _merge(near), f"{name} {first} to {last} metadata, widest range for a development build"

    return _merge(cands), f"{name} metadata, widest range across releases"


def log_defaults(topics) -> dict[str, float]:
    """Firmware defaults the log records, by parameter name ({} when it has none).

    @relation(LLR-ANL-101, scope=function)"""
    df = (topics or {}).get("parameter_defaults")
    if df is None or "name" not in df.columns or "default" not in df.columns:
        return {}
    return {str(n): f32(float(d)) for n, d in zip(df["name"], df["default"])
            if isinstance(d, numbers.Real) and math.isfinite(d)}


def _ap_not_a_fault(pname: str, pval: float, fw: dict, values: dict, defaults: dict) -> bool:
    """True when ArduPilot's own data says a value outside the documented
    range is not a setting error (see the module text).

    @relation(LLR-ANL-102, scope=function)"""
    default = defaults.get(pname)
    if default is not None and pval == default:
        return True
    if pval != 0 or not (fw.get("min") is not None and fw["min"] > 0):
        return False
    if fw.get("zero") or default is None:
        return True
    m = _AP_ACCEL_SCALE.match(pname)
    return bool(m) and values.get(m.group(1) + "_ID") == 0


def newer_than_tables(autopilot: str, vehicle: Optional[str], series) -> bool:
    """True when the log's firmware series is later than every shipped table
    of that autopilot (and vehicle, for ArduPilot): the nearest table then
    describes an older release.

    @relation(LLR-ANL-098, scope=function)"""
    if series is None:
        return False
    known = [t["series"] for t in load_tables() if t["autopilot"] == autopilot
             and (autopilot != "ardupilot" or vehicle is None or t["vehicle"] == vehicle)]
    return bool(known) and tuple(series) > max(known)


class ParameterAnalyser(BaseAnalyser):
    """@relation(LLR-ANL-077, scope=class)"""
    name            = "parameters"
    display_name    = "Parameter Analysis"
    required_topics = []
    weight          = 5.0

    def is_applicable(self, available_topics: set[str]) -> bool:
        return True     # works off params, which every format has

    def analyse(self, topics, params):
        """@relation(LLR-ANL-078, LLR-ANL-085, LLR-ANL-087, LLR-ANL-099, LLR-ANL-103, LLR-ANL-114, scope=function)"""
        if not params:
            return self._skip("No parameters found in log.")

        vehicle = self.identity(params)
        autopilot = vehicle.autopilot
        if autopilot not in ("px4", "ardupilot"):
            # a wrong guess here would name the other autopilot's parameters
            return self._skip(
                f"The log does not say which autopilot its {len(params)} parameters belong to, so there is "
                f"nothing to check them against." if autopilot == "unknown" else
                f"There are no parameter tables for {AUTOPILOT_NAMES[autopilot]}."
            )

        values = {k: f32(float(v)) for k, v in params.items()
                  if isinstance(v, numbers.Real) and math.isfinite(v)}
        skip_mc = autopilot == "px4" and vehicle.frame in ("fixed_wing", "rover")
        series = firmware_series(self.metadata, autopilot)
        ap_kind = ap_vehicle(self.metadata, vehicle.frame)
        table, source = pick_table(autopilot, ap_kind, series, is_prerelease(self.metadata, autopilot))
        # limits of an older release say nothing certain about a newer one
        firmware_limits = not newer_than_tables(autopilot, ap_kind, series)
        safe = load_safe_ranges().get(autopilot, {})
        defaults = log_defaults(topics) if autopilot == "ardupilot" else {}

        # an unrecognised set checked against tables it shares no name with is not a clean 100 (PR-030)
        combo_names = {p for c in DANGEROUS_COMBOS if c["autopilot"] == autopilot for p, _, _ in c["when"]}
        if not any(p in table or p in safe or p in combo_names for p in values):
            return self._skip(f"None of the {len(values)} parameters is in the "
                              f"{AUTOPILOT_NAMES[autopilot]} tables.")

        findings: list[Finding] = []
        health_score = 100.0

        for pname, pval in values.items():
            if skip_mc and pname.startswith(_MC_PREFIXES):
                continue
            fw = table.get(pname, {})
            if fw.get("read_only") or (autopilot == "px4" and pname in PX4_FIRMWARE_COUNTERS):
                continue
            if autopilot == "ardupilot":
                if "default" not in fw and pname in defaults:
                    fw = {**fw, "default": defaults[pname]}
                if _ap_not_a_fault(pname, pval, fw, values, defaults):
                    fw = {k: v for k, v in fw.items() if k not in ("min", "max")}
            if not firmware_limits:
                fw = {k: v for k, v in fw.items() if k not in ("min", "max")}
            f = self._range_check(pname, pval, fw, safe.get(pname, {}), source)
            if f is not None:
                health_score -= 30.0 if f.severity == Severity.CRITICAL else 15.0
                findings.append(f)

        for combo in DANGEROUS_COMBOS:
            if combo["autopilot"] != autopilot:
                continue
            if skip_mc and any(p.startswith(_MC_PREFIXES) for p, _, _ in combo["when"]):
                continue
            if not self._check_combo(combo["when"], values):
                continue
            health_score -= 30.0 if combo["severity"] == Severity.CRITICAL else 15.0
            involved = []
            for p, _, rhs in combo["when"]:
                involved.append(p)
                if isinstance(rhs, str):
                    involved.append(rhs)
            involved = list(dict.fromkeys(involved))
            tech = combo["reason"] + " " + " ".join(f"{p}={values[p]:g}" for p in involved)
            findings.append(Finding(
                category=Category.PARAMETERS,
                severity=combo["severity"],
                kind=combo["kind"],
                title=combo["title"],
                technical_summary=tech,
                plain_english=tech,
                recommendation=combo["reason"],
                confidence=0.95,
                params=involved,
                param_changes=self._combo_fix(combo, values, table),
            ))

        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=findings,
            health_score=max(0.0, health_score),
            key_metrics={
                "param_count": float(len(params)),
                "anomaly_count": float(len(findings)),
                "firmware_limits_checked": 1.0 if firmware_limits else 0.0,
            },
        )

    def _range_check(self, pname, pval, fw, rec, source):
        """@relation(LLR-ANL-079, LLR-ANL-080, LLR-ANL-081, LLR-ANL-082, scope=function)"""
        fw_min, fw_max = fw.get("min"), fw.get("max")
        rec_min, rec_max = rec.get("min"), rec.get("max")
        unit = fw.get("unit") or rec.get("unit")

        # the firmware's limit is the harder fact, so it's reported first
        if fw_min is not None and pval < fw_min:
            bound, word, kind = fw_min, "below", "firmware"
        elif fw_max is not None and pval > fw_max:
            bound, word, kind = fw_max, "above", "firmware"
        elif rec_min is not None and pval < rec_min:
            bound, word, kind = rec_min, "below", "recommended"
        elif rec_max is not None and pval > rec_max:
            bound, word, kind = rec_max, "above", "recommended"
        else:
            return None

        lo = max((b for b in (fw_min, rec_min) if b is not None), default=None)
        hi = min((b for b in (fw_max, rec_max) if b is not None), default=None)
        u = f" {unit}" if unit and unit not in _QUIET_UNITS else ""

        # how far outside, relative to the width of the usable range
        if lo is not None and hi is not None and hi > lo:
            scale = hi - lo
        else:
            scale = max(abs(bound), 1.0)
        far = abs(pval - bound) / scale > 0.5
        negative_gain = pval < 0 <= (lo if lo is not None else 0)
        sev = Severity.CRITICAL if far or negative_gain else Severity.WARNING

        # firmware default if it's inside the usable range, else the nearest edge
        suggested = fw.get("default")
        if suggested is None or (lo is not None and suggested < lo) or (hi is not None and suggested > hi):
            suggested = lo if word == "below" else hi
        suggested = f32(suggested)

        limit = "minimum" if word == "below" else "maximum"
        what = f"the firmware's allowed {limit}" if kind == "firmware" else f"the recommended {limit}"
        span = f"{lo:g} to {hi:g}{u}" if lo is not None and hi is not None else f"{limit} {bound:g}{u}"
        tech = f"{pname} = {pval:g} is {word} {what} of {bound:g}{u}"
        if source and kind == "firmware":
            tech += f" ({source})"
        tech += "."
        if kind == "recommended" and rec.get("why"):
            tech += f" {rec['why']}"
        reboot = " Takes effect after a reboot." if fw.get("reboot_required") else ""
        return Finding(
            category=Category.PARAMETERS,
            severity=sev,
            kind="params.below_range" if word == "below" else "params.above_range",
            title=f"Parameter {word.capitalize()} Safe Range: {pname}",
            technical_summary=tech,
            plain_english=tech,
            recommendation=f"Set {pname} to {suggested:g}{u} (usable range {span}).{reboot}",
            confidence=0.9 if kind == "firmware" else 0.8,
            param_changes=[ParamRecommendation(
                param_name=pname,
                current_value=pval,
                suggested_value=suggested,
                unit=unit,
                change_direction="increase" if word == "below" else "decrease",
                reason=f"{pname} is {word} {what} of {bound:g}{u}.",
            )],
        )

    def _combo_fix(self, combo, values, table) -> list[ParamRecommendation]:
        """@relation(LLR-ANL-086, scope=function)"""
        if not combo["fix"]:
            return []
        pname, direction = combo["fix"]
        cur = values.get(pname)
        target = table.get(pname, {}).get("default")
        if cur is None or target is None:
            return []
        if pname == "BAT_LOW_THR":
            target = max(target, values.get("BAT_CRIT_THR", 0) + 0.05)
        target = f32(target)
        if (direction == "increase" and target <= cur) or (direction == "decrease" and target >= cur):
            return []
        return [ParamRecommendation(
            param_name=pname,
            current_value=cur,
            suggested_value=target,
            change_direction=direction,
            reason=combo["title"],
        )]

    def _check_combo(self, conditions, params: dict[str, float]) -> bool:
        """Each condition is (param, op, number) or (param, op, other_param).

        @relation(LLR-ANL-084, scope=function)"""
        for pname, op, rhs in conditions:
            lhs = params.get(pname)
            if lhs is None:
                return False
            if isinstance(rhs, str):
                if rhs not in params:
                    return False
                rhs = params[rhs]
            ok = {
                ">": lhs > rhs, "<": lhs < rhs, ">=": lhs >= rhs,
                "<=": lhs <= rhs, "==": lhs == rhs,
            }[op]
            if not ok:
                return False
        return True
