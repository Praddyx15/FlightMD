"""
LogEndAnalyser: does the recording stop while the aircraft is still flying?

A log normally runs on past the landing and the disarm. One whose last
samples are armed, not landed and well above the take-off point stopped in
the air: the flight controller lost power, the logger stopped, or the file
is not whole. Which of the three it was the log cannot say, and the last
second or so before a power loss is usually not on the card at all, so the
finding states what the record shows and what to inspect, never a cause.

  vehicle_status          arming_state at the last row (2 = armed)
  vehicle_land_detected   landed (and PX4's ground_contact, maybe_landed)
  vehicle_local_position  z, down from the origin (PX4) or from home
                          (ArduPilot POS.RelHomeAlt); preferred for height
  vehicle_gps_position    alt in mm when there is no estimator height, and
                          lat/lon for ground speed

It fires only when everything agrees. Disarmed or landed at the last row,
never armed, no height data, a height under the threshold, a ground or water
vehicle, or a telemetry log (which ends when the radio link does) all give no
finding. Weight 0: the question has nothing to do with how well the aircraft
flew, so a normal ending must not lift the score. A mean cannot carry the
finding either: every other module can be clean while the flight ended in the
air. So the module declares a ceiling instead, and a report with this finding
never reads better than "Critical".
"""

import math
from typing import Optional

import numpy as np

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.helpers import confidence, when
from flightmd_core.analysers.phases import ARMED, _first
from flightmd_core.models.findings import AnalyserResult, Category, Finding, Severity

# height above the take-off point that counts as clearly in the air. A GPS
# altitude wanders by several metres over a flight, so it needs far more.
MIN_HEIGHT_M = 5.0
MIN_GPS_HEIGHT_M = 15.0
# the height has to be this fresh, and is the lowest of its last second
FRESH_S = 2.0
HEIGHT_WINDOW_S = 1.0
# climb rate and ground speed are taken over the last few seconds
RATE_WINDOW_S = 3.0
RATE_MIN_SPAN_S = 1.0
STEADY_MS = 0.2
# with no land detector, an armed aircraft also has to be travelling
MIN_SPEED_MS = 3.0
EARTH_R_M = 6371000.0

GROUND_VEHICLES = ("rover", "boat", "sub", "antennatracker")


def _final_run_start(ts: np.ndarray, on: np.ndarray) -> float:
    """Time of the first row of the run of True rows that ends the table."""
    i = len(on) - 1
    while i > 0 and on[i - 1]:
        i -= 1
    return float(ts[i])


def _armed(topics) -> tuple[Optional[bool], Optional[float]]:
    """(armed at the last row, start of that armed run), None when not recorded.

    @relation(LLR-ANL-108, scope=function)"""
    df = _first(topics, "vehicle_status", "vehicle_status_0")
    if df is None or "arming_state" not in df.columns:
        return None, None
    d = df[["timestamp", "arming_state"]].dropna().sort_values("timestamp")
    if d.empty:
        return None, None
    on = (d["arming_state"] == ARMED).to_numpy()
    if not on[-1]:
        return False, None
    return True, _final_run_start(d["timestamp"].to_numpy(float), on)


def _flying(topics) -> tuple[Optional[bool], Optional[float]]:
    """(flying at the last row, start of that run), None when not recorded.
    Ground contact or a possible landing is not flying.

    @relation(LLR-ANL-108, scope=function)"""
    df = _first(topics, "vehicle_land_detected", "vehicle_land_detected_0")
    if df is None or "landed" not in df.columns:
        return None, None
    d = df.dropna(subset=["timestamp", "landed"]).sort_values("timestamp")
    if d.empty:
        return None, None
    down = d["landed"].astype(bool).to_numpy()
    for c in ("ground_contact", "maybe_landed"):
        if c in d.columns:
            down = down | (d[c].fillna(0).to_numpy(float) > 0)
    if down[-1]:
        return False, None
    return True, _final_run_start(d["timestamp"].to_numpy(float), ~down)


def _heights(topics) -> list[tuple[str, float, np.ndarray, np.ndarray]]:
    """(source, threshold in m, time in us, height in m), best source first.

    @relation(LLR-ANL-109, scope=function)"""
    out = []
    lp = _first(topics, "vehicle_local_position", "vehicle_local_position_0")
    if lp is not None and "z" in lp.columns:
        d = lp.dropna(subset=["timestamp", "z"]).sort_values("timestamp")
        if "z_valid" in d.columns:
            d = d[d["z_valid"].fillna(0).to_numpy(float) > 0]
        if len(d) >= 2:
            out.append(("estimator", MIN_HEIGHT_M, d["timestamp"].to_numpy(float), -d["z"].to_numpy(float)))
    gps = _first(topics, "vehicle_gps_position", "vehicle_gps_position_0")
    if gps is not None and "alt" in gps.columns:
        d = gps.dropna(subset=["timestamp", "alt"]).sort_values("timestamp")
        if "fix_type" in d.columns:
            d = d[d["fix_type"].fillna(0).to_numpy(float) >= 3]
        if len(d) >= 2:
            out.append(("GPS", MIN_GPS_HEIGHT_M, d["timestamp"].to_numpy(float), d["alt"].to_numpy(float) / 1000.0))
    return out


def _ground_speed(topics, end_us: float) -> Optional[float]:
    """Ground speed in m/s over the last RATE_WINDOW_S of GPS positions.

    @relation(LLR-ANL-110, scope=function)"""
    gps = _first(topics, "vehicle_gps_position", "vehicle_gps_position_0")
    if gps is None or "lat" not in gps.columns or "lon" not in gps.columns:
        return None
    d = gps.dropna(subset=["timestamp", "lat", "lon"]).sort_values("timestamp")
    if "fix_type" in d.columns:
        d = d[d["fix_type"].fillna(0).to_numpy(float) >= 3]
    d = d[(d["lat"] != 0) | (d["lon"] != 0)]
    if d.empty:
        return None
    ts = d["timestamp"].to_numpy(float)
    if end_us - ts[-1] > FRESH_S * 1e6:
        return None
    i = int(np.searchsorted(ts, ts[-1] - RATE_WINDOW_S * 1e6))
    span_s = (ts[-1] - ts[i]) / 1e6
    if span_s < RATE_MIN_SPAN_S:
        return None
    lat = np.radians(d["lat"].to_numpy(float)[[i, -1]] / 1e7)
    lon = np.radians(d["lon"].to_numpy(float)[[i, -1]] / 1e7)
    north = (lat[1] - lat[0]) * EARTH_R_M
    east = (lon[1] - lon[0]) * EARTH_R_M * math.cos(lat[0])
    return math.hypot(north, east) / span_s


def _last_reading(topics, names, col, end_us: float) -> Optional[float]:
    df = _first(topics, *names)
    if df is None or col not in df.columns:
        return None
    d = df.dropna(subset=["timestamp", col]).sort_values("timestamp")
    if d.empty or end_us - float(d["timestamp"].iloc[-1]) > FRESH_S * 1e6:
        return None
    v = float(d[col].iloc[-1])
    return v if math.isfinite(v) else None


def _last_readings(topics, end_us: float) -> str:
    """@relation(LLR-ANL-112, scope=function)"""
    parts = []
    volt = _last_reading(topics, ("battery_status", "battery_status_0"), "voltage_v", end_us)
    amps = _last_reading(topics, ("battery_status", "battery_status_0"), "current_a", end_us)
    if volt is not None and volt > 0:
        parts.append(f"battery {volt:.2f} V" + (f" at {amps:.1f} A" if amps is not None and amps >= 0 else ""))
    vcc = _last_reading(topics, ("system_power", "system_power_0"), "voltage5v_v", end_us)
    if vcc is not None and vcc > 0:
        parts.append(f"board supply {vcc:.2f} V")
    return f" Last readings: {', '.join(parts)}." if parts else ""


class LogEndAnalyser(BaseAnalyser):
    """@relation(LLR-ANL-107, LLR-ANL-113, scope=class)"""
    name         = "log_end"
    display_name = "End of the Log"
    weight       = 0.0
    critical_ceiling = 49.0
    # a telemetry or app log ends when the link does, which says nothing
    formats      = ["px4_ulog", "ardupilot_bin", "ardupilot_log"]

    def analyse(self, topics, params):
        """@relation(LLR-ANL-107, LLR-ANL-109, LLR-ANL-110, LLR-ANL-111, scope=function)"""
        kind = (getattr(self.metadata, "vehicle_type", None) or "").lower()
        if kind in GROUND_VEHICLES:
            return self._skip("A ground or water vehicle has no flight for the log to stop in.")

        armed, armed_from = _armed(topics)
        flying, flying_from = _flying(topics)
        if armed is None and flying is None:
            return self._skip("No arming or landing record, so the end of the log cannot be judged.")

        ends = [float(df["timestamp"].max()) for df in topics.values()
                if "timestamp" in df.columns and len(df) and df["timestamp"].notna().any()]
        end_us = max(ends)
        if armed is False or flying is False:
            return self._result(0.0)

        sources = _heights(topics)
        if not sources:
            return self._skip("No height data, so the end of the log cannot be judged.")
        fresh = [s for s in sources if end_us - s[2][-1] <= FRESH_S * 1e6]
        if not fresh:
            return self._skip("The height record stops before the log does, so its end cannot be judged.")
        source, threshold, ts, h = fresh[0]

        # the ground is where this flight began: the take-off when the land
        # detector saw it, else the arming
        began = flying_from if flying_from is not None else armed_from
        ground = h[min(int(np.searchsorted(ts, began)), len(h) - 1)]
        last = h[ts >= ts[-1] - HEIGHT_WINDOW_S * 1e6]
        height = float(last[-1] - ground)
        if float(last.min() - ground) < threshold:
            return self._result(0.0, height)

        speed = _ground_speed(topics, end_us)
        if flying is None and (speed is None or speed < MIN_SPEED_MS):
            return self._skip(
                "Armed and above the take-off point at the end of the log, with no landing record and no "
                "clear movement, so it cannot be told from a landing on higher ground."
            )

        i = int(np.searchsorted(ts, ts[-1] - RATE_WINDOW_S * 1e6))
        span_s = (ts[-1] - ts[i]) / 1e6
        rate = float(h[-1] - h[i]) / span_s if span_s >= RATE_MIN_SPAN_S else None
        if rate is None:
            moving = ""
        elif abs(rate) < STEADY_MS:
            moving = " and holding its height"
        else:
            moving = f" and {'climbing' if rate > 0 else 'descending'} at {abs(rate):.1f} m/s"

        if armed and flying:
            state = "it was armed and the land detector's last state is flying"
        elif flying:
            state = "the land detector's last state is flying (this log has no arming record)"
        else:
            state = f"it was armed and moving at {speed:.1f} m/s over the ground (this log has no landing record)"
        tech = (
            f"The log stops at {end_us / 1e6:.1f} s with the aircraft still in the air: {state}, and the "
            f"{source} height was {height:.1f} m above the take-off point{moving}. "
            f"No landing or disarm is recorded before the end.{_last_readings(topics, end_us)}"
        )
        finding = Finding(
            category=Category.SYSTEM,
            severity=Severity.CRITICAL,
            kind="log_end.in_flight",
            title=f"Log Stops in Flight ({height:.1f} m Above Take-off)",
            technical_summary=tech,
            plain_english=tech,
            recommendation=(
                "Inspect the power path to the flight controller: battery connector, power module and its "
                "cable, BEC, and any plug or solder joint that can open under vibration. If the aircraft "
                "landed normally, the file is not whole: check the SD card and copy the log again."
            ),
            confidence=confidence((height - threshold) / threshold, quality=1.0 if armed and flying else 0.8),
            **when(ts[i], end_us),
        )
        return self._result(1.0, height, [finding])

    def _result(self, in_flight: float, height: Optional[float] = None, findings=()) -> AnalyserResult:
        """@relation(LLR-ANL-112, scope=function)"""
        metrics = {"ended_in_flight": in_flight}
        if height is not None:
            metrics["end_height_m"] = round(height, 1)
        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=list(findings),
            health_score=0.0 if findings else 100.0,
            key_metrics=metrics,
        )
