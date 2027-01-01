"""
Armed and in-air windows for a log.

Built from `vehicle_status.arming_state` (2 = armed, PX4 numbering; the
parsers map ArduPilot and MAVLink onto it) and, when present,
`vehicle_land_detected.landed`. Logs with neither fall back to the whole
log, and `known` is False so analysers can say so or apply their own
cheaper guards (e.g. skipping GPS acquisition at the start).

Windows are (start_us, end_us) on the topics' log-relative clock. A window
still open at the end of the data runs to +inf, and one already open at the
first status row starts at -inf, so samples logged a few ms before the
first status message aren't dropped.

For a VTOL, vtol_phases() also splits the log into hover, forward flight and
the transitions between them. Every parser writes that into vehicle_status
the way PX4 does, so there is one place that reads it.
"""

import math
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

ARMED = 2

WHOLE_LOG = [(-math.inf, math.inf)]

# vehicle_status.vehicle_type: PX4's VEHICLE_TYPE_ROTARY_WING and _FIXED_WING
ROTARY_WING, FIXED_WING = 1, 2

# states of a VTOL, numbered like PX4's vtol_vehicle_status.vehicle_vtol_state
UNKNOWN, TO_FORWARD, TO_HOVER, HOVER, FORWARD = 0, 1, 2, 3, 4

# lift motors need a moment to spin up when a VTOL comes back to hover, and logs
# that don't flag the transition start "hover" while it is still slowing down
VTOL_HOVER_SETTLE_S = 2.0


@dataclass
class FlightPhases:
    """@relation(LLR-ANL-018, scope=class)"""
    armed: list[tuple[float, float]]
    in_air: list[tuple[float, float]]
    source: str      # "vehicle_status", "vehicle_status+land_detected" or "whole_log"

    @property
    def known(self) -> bool:
        return self.source != "whole_log"

    def mask(self, ts_us, phase: str = "in_air") -> np.ndarray:
        """@relation(LLR-ANL-019, scope=function)"""
        windows = self.in_air if phase == "in_air" else self.armed
        ts = np.asarray(ts_us, dtype=float)
        m = np.zeros(ts.shape, dtype=bool)
        for a, b in windows:
            m |= (ts >= a) & (ts <= b)
        return m

    def describe(self, phase: str = "in_air") -> str:
        if not self.known:
            return "whole log (no arming data)"
        return "in flight" if phase == "in_air" else "while armed"


def _first(topics: dict, *names):
    """@relation(LLR-ANL-020, scope=function)"""
    for n in names:
        df = topics.get(n)
        if df is not None and len(df) and "timestamp" in df.columns:
            return df
    return None


def _windows(ts: np.ndarray, on: np.ndarray) -> list[tuple[float, float]]:
    """@relation(LLR-ANL-021, scope=function)"""
    out = []
    start = None
    for i, (t, v) in enumerate(zip(ts, on)):
        if v and start is None:
            start = -math.inf if i == 0 else float(t)
        elif not v and start is not None:
            out.append((start, float(t)))
            start = None
    if start is not None:
        out.append((start, math.inf))
    return out


def _intersect(a, b):
    """@relation(LLR-ANL-022, scope=function)"""
    out = []
    for a0, a1 in a:
        for b0, b1 in b:
            lo, hi = max(a0, b0), min(a1, b1)
            if lo < hi:
                out.append((lo, hi))
    return out


def flight_phases(topics: dict[str, pd.DataFrame]) -> FlightPhases:
    """@relation(LLR-ANL-023, LLR-ANL-024, scope=function)"""
    status = _first(topics, "vehicle_status", "vehicle_status_0")
    armed = []
    if status is not None and "arming_state" in status.columns:
        st = status[["timestamp", "arming_state"]].dropna().sort_values("timestamp")
        armed = _windows(st["timestamp"].to_numpy(float), (st["arming_state"] == ARMED).to_numpy())

    # never armed (bench log, or arming info that didn't survive parsing):
    # gating on it would blank every module, so treat it as unknown
    if not armed:
        return FlightPhases(WHOLE_LOG, WHOLE_LOG, "whole_log")

    land = _first(topics, "vehicle_land_detected", "vehicle_land_detected_0")
    if land is None or "landed" not in land.columns:
        return FlightPhases(armed, armed, "vehicle_status")

    ld = land[["timestamp", "landed"]].dropna().sort_values("timestamp")
    flying = _windows(ld["timestamp"].to_numpy(float), ~ld["landed"].astype(bool).to_numpy())
    in_air = _intersect(armed, flying)
    if not in_air:
        # armed but the land detector never cleared: rovers, boats, or a
        # detector that isn't logged properly. Armed is the best we have.
        in_air = armed
    return FlightPhases(armed, in_air, "vehicle_status+land_detected")


@dataclass
class VtolPhases:
    """Stretches of one state, in order and without gaps: (state, start_us,
    end_us), the last one open to +inf.

    @relation(LLR-ANL-119, scope=class)"""
    runs: list[tuple[int, float, float]]

    def mask(self, ts_us, *states) -> np.ndarray:
        ts = np.asarray(ts_us, dtype=float)
        m = np.zeros(ts.shape, dtype=bool)
        for state, a, b in self.runs:
            if state in states:
                m |= (ts >= a) & (ts < b)
        return m

    def settled_hover(self, ts_us) -> np.ndarray:
        """Hover that has held for VTOL_HOVER_SETTLE_S. A log that opens in
        hover has nothing to settle from.

        @relation(LLR-ANL-096, scope=function)"""
        ts = np.asarray(ts_us, dtype=float)
        m = np.zeros(ts.shape, dtype=bool)
        for k, (state, a, b) in enumerate(self.runs):
            if state == HOVER:
                start = a + VTOL_HOVER_SETTLE_S * 1e6 if k else a
                m |= (ts >= start) & (ts < b)
        return m

    def within(self, windows, end_us: float) -> list[tuple[int, float, float]]:
        """The runs cut down to some windows (the flight) and the end of the log."""
        out = []
        for state, a, b in self.runs:
            out += [(state, lo, hi) for lo, hi in _intersect([(a, min(b, end_us))], windows)]
        return sorted(out, key=lambda r: r[1])


def _is_vtol(topics, vehicle) -> bool:
    if vehicle.frame == "vtol":
        return True
    status = topics.get("vehicle_status")
    return (status is not None and "is_vtol" in status.columns
            and bool(status["is_vtol"].fillna(0).astype(bool).any()))


def vtol_phases(topics, vehicle) -> Optional[VtolPhases]:
    """Hover, forward flight and transitions of a VTOL from vehicle_status.
    None when the vehicle isn't a VTOL or the log never says.

    @relation(LLR-ANL-119, scope=function)"""
    status = topics.get("vehicle_status")
    if not _is_vtol(topics, vehicle) or status is None or "timestamp" not in status.columns or not len(status):
        return None
    status = status.sort_values("timestamp")
    state = np.full(len(status), UNKNOWN)
    if "vehicle_type" in status.columns and status["vehicle_type"].notna().any():
        kind = status["vehicle_type"].to_numpy(float)
        state[kind == ROTARY_WING] = HOVER
        state[kind == FIXED_WING] = FORWARD
    elif "is_rotary_wing" in status.columns:
        # before vehicle_type (PX4 1.9 and older)
        rotary = status["is_rotary_wing"].fillna(0).astype(bool).to_numpy()
        state = np.where(rotary, HOVER, FORWARD)
    else:
        return None

    def flag(col):
        if col not in status.columns:
            return np.zeros(len(status), dtype=bool)
        return status[col].fillna(0).astype(bool).to_numpy()

    to_fw = flag("in_transition_to_fw")
    state[flag("in_transition_mode")] = TO_HOVER
    state[to_fw] = TO_FORWARD
    if not (state != UNKNOWN).any():
        return None

    ts = status["timestamp"].to_numpy(float)
    starts = np.flatnonzero(np.concatenate(([True], state[1:] != state[:-1])))
    ends = [*ts[starts[1:]], math.inf]
    return VtolPhases([(int(state[i]), float(ts[i]), float(e)) for i, e in zip(starts, ends)])


def vtol_hover_mask(topics, vehicle, ts) -> Optional[np.ndarray]:
    """For a VTOL, which of the times ts (us) are settled hover on the lift
    motors; all False when its log doesn't say. None when it's not a VTOL.

    @relation(LLR-ANL-096, scope=function)"""
    if not _is_vtol(topics, vehicle):
        return None
    vp = vtol_phases(topics, vehicle)
    return np.zeros(len(ts), dtype=bool) if vp is None else vp.settled_hover(ts)
