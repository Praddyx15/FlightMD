"""
VtolAnalyser: what a VTOL does that a copter or a plane doesn't. When it
hovered and when it flew on the wing, how each transition went, how much the
lift motors had left in hover, and what the hover current does to the pack.

Only loaded for a VTOL. Every number is given only where the log has the
data; what is missing is named in VtolFlight.not_available, never guessed.
Gains are the oscillation check's business, per phase, and the pack's own
health is the battery check's.

@relation(LLR-ANL-122, LLR-ANL-123, scope=file)
"""

import re

import numpy as np

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.battery import pack_resistance
from flightmd_core.analysers.helpers import confidence, find_col, find_runs, run_seconds, when
from flightmd_core.analysers.phases import (
    FORWARD, HOVER, TO_FORWARD, TO_HOVER, VtolPhases, flight_phases, vtol_hover_mask, vtol_phases,
)
from flightmd_core.models.findings import (
    AnalyserResult, Category, Finding, Severity, VtolFlight, VtolMotor, VtolPhase, VtolTransition,
)

# A lift motor at its limit this long has nothing left to hold attitude with.
# ArduPilot's own thrust loss check waits the same second before it calls a motor
# lost (THRUST_LOSS_CHECK_TRIGGER_SEC in ArduCopter/crash_check.cpp).
SATURATED_S = 1.0
# share of the motor's range that counts as the limit: the PWM log is in whole
# microsecnds, which alone costs 0.1%
SATURATED_AT = 0.99
# a motor below this in hover is not holding the vehicle up (a pusher, an unused output)
IDLE_OUTPUT = 0.05
MIN_FORWARD_S = 5.0    # a shorter "forward flight" before a hover is the wait for take-off
MIN_HOVER_S = 5.0      # of settled hover before motor and battery numbers mean anything

# What the autopilot itself says when it gives up on a transition:
# "Transition failed, exceeded time limit" (ArduPlane quadplane.cpp) and
# "Quadchute: transition timeout" and the like (PX4 vtol_att_control_main.cpp)
GAVE_UP = re.compile(r"transition failed|quad-?chute", re.IGNORECASE)
GAVE_UP_MARGIN_US = 2e6     # the message can trail the change of state

_CONTROL = re.compile(r"^control\[(\d+)\]$")
_NAMES = {HOVER: "hover", FORWARD: "forward", TO_FORWARD: "to_forward", TO_HOVER: "to_hover"}


class VtolAnalyser(BaseAnalyser):
    name            = "vtol"
    display_name    = "VTOL Flight Phases"
    required_topics = ["vehicle_status"]
    weight          = 0.0
    frames          = ("vtol",)

    def analyse(self, topics, params):
        """@relation(LLR-ANL-122, scope=function)"""
        vehicle = self.identity(params)
        vp = vtol_phases(topics, vehicle)
        if vp is None:
            return self._skip("The log does not say when this VTOL hovered and when it flew on the wing.")
        in_air = flight_phases(topics).in_air
        end = max(float(df["timestamp"].iloc[-1]) for df in topics.values() if "timestamp" in df.columns and len(df))

        vp = VtolPhases(_without_assist(vp.runs))
        spans = vp.within(in_air, end)
        seconds = {s: sum(b - a for state, a, b in spans if state == s) / 1e6 for s in _NAMES}
        missing: list[str] = []
        transitions = self._transitions(vp, topics, in_air, end, missing)
        motors, saturated, motor_data = self._motors(topics, params, vehicle, in_air, missing)
        current, sag = self._battery(topics, params, vehicle, in_air, missing)

        findings = [f for t in transitions if (f := _transition_finding(t))] + saturated
        metrics = {
            "hover_s": seconds[HOVER],
            "forward_s": seconds[FORWARD],
            "transitions": len(transitions),
            "failed_transitions": sum(t.outcome == "failed" for t in transitions),
        }
        if motors:
            metrics["hover_motor_peak_pct"] = max(m.output_peak_pct for m in motors)
        if current is not None:
            metrics["hover_current_a"] = current
        if sag is not None:
            metrics["hover_sag_per_cell_v"] = sag

        for f in saturated:
            f.chart_data = motor_data
        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=findings,
            health_score=max(0.0, 100.0 - sum({"critical": 30.0, "warning": 15.0}.get(f.severity.value, 0.0)
                                              for f in findings)),
            key_metrics={k: round(float(v), 4) for k, v in metrics.items()},
            vtol=VtolFlight(
                kind=vehicle.vtol_kind,
                phases=[VtolPhase(phase=_NAMES[s], t_start_s=round(a / 1e6, 3), t_end_s=round(b / 1e6, 3))
                        for s, a, b in spans if s in _NAMES],
                hover_s=round(seconds[HOVER], 1),
                forward_s=round(seconds[FORWARD], 1),
                transition_s=round(seconds[TO_FORWARD] + seconds[TO_HOVER], 1),
                transitions=transitions,
                motors=motors,
                hover_current_a=current,
                hover_sag_per_cell_v=sag,
                not_available=missing,
            ),
        )

    # transitions

    def _transitions(self, vp, topics, in_air, end, missing) -> list[VtolTransition]:
        """@relation(LLR-ANL-123, LLR-ANL-124, LLR-ANL-125, scope=function)"""
        height = _height(topics)
        airspeed = _airspeed(topics)
        gave_up = _gave_up(topics)
        runs = vp.runs
        out = []
        unmeasured = False
        for k, (state, a, b) in enumerate(runs):
            before = runs[k - 1][0] if k else None
            after = runs[k + 1][0] if k + 1 < len(runs) else None
            if state in (TO_FORWARD, TO_HOVER):
                goal = FORWARD if state == TO_FORWARD else HOVER
                t1 = min(b, end)
                # the log can open half way through one
                duration = round((t1 - a) / 1e6, 1) if before is not None and after is not None else None
                if after == goal:
                    outcome = "completed"
                elif after is None:
                    outcome = "unfinished"
                else:
                    outcome = "aborted"
            elif (before, state) in ((HOVER, FORWARD), (FORWARD, HOVER)):
                if state == HOVER and not any(x <= a - MIN_FORWARD_S * 1e6 and a <= y for x, y in in_air):
                    continue
                # the log goes straight from one to the other: when it began, and nothing more
                goal, t1, duration, outcome = state, a, None, "completed"
                unmeasured = True
            else:
                continue
            if not any(x <= a <= y for x, y in in_air):
                continue
            said = gave_up[(gave_up >= a) & (gave_up <= t1 + GAVE_UP_MARGIN_US)]
            if len(said) and goal == FORWARD and outcome != "completed":
                outcome = "failed"
            forward = goal == FORWARD
            out.append(VtolTransition(
                direction="to_forward" if forward else "to_hover",
                outcome=outcome,
                t_start_s=round(a / 1e6, 3),
                duration_s=duration,
                height_lost_m=_height_lost(height, a, t1) if duration is not None else None,
                airspeed_start_ms=_at(airspeed, a),
                airspeed_reached_ms=_peak(airspeed, a, t1) if forward and duration is not None else None,
            ))
        if unmeasured:
            missing.append("Duration and height lost of some transitions: the log only records the change itself.")
        if out and height is None:
            missing.append("Height lost in transitions: no height estimate in this log.")
        if out and airspeed is None:
            missing.append("Airspeed in transitions: no airspeed sensor data in this log.")
        return out

    # lift motors

    def _motors(self, topics, params, vehicle, in_air, missing):
        """@relation(LLR-ANL-126, scope=function)"""
        # TODO: SERVO_OUTPUT_RAW would give a .tlog these numbers too
        df = topics.get("actuator_motors")
        cols = [(int(m.group(1)), c) for c in (df.columns if df is not None else []) if (m := _CONTROL.match(c))]
        if not cols:
            missing.append("Motor outputs in hover: not available in this log.")
            return [], [], None
        df = df.sort_values("timestamp")
        ts = df["timestamp"].to_numpy(float)
        rows = vtol_hover_mask(topics, vehicle, ts) & _inside(ts, in_air)
        if not rows.any() or _seconds(ts, rows) < MIN_HOVER_S:
            missing.append(f"Motor outputs in hover: less than {MIN_HOVER_S:.0f} s of steady hover in this log.")
            return [], [], None

        motors, findings = [], []
        per_motor = []
        for i, col in sorted(cols):
            # PX4 rotor geometry: thrust along the body x axis is a pusher, whatever it does in hover
            if abs(params.get(f"CA_ROTOR{i}_AX", 0.0)) > 0.5 and vehicle.vtol_kind != "tailsitter":
                continue
            u = np.nan_to_num(df[col].to_numpy(float))      # NaN is PX4's "stopped"
            if np.median(u[rows]) < IDLE_OUTPUT:
                continue
            full = (u >= SATURATED_AT) & rows
            runs = [(run_seconds(ts, a, b), a, b) for a, b in find_runs(full)]
            longest, a, b = max(runs, default=(0.0, 0, 0))
            peak = min(100.0, float(np.percentile(u[rows], 99)) * 100)
            motors.append(VtolMotor(
                motor=i + 1,
                output_median_pct=round(float(np.median(u[rows])) * 100, 1),
                output_peak_pct=round(peak, 1),
                headroom_pct=round(100 - peak, 1),
                at_limit_s=round(sum(r[0] for r in runs), 2),
            ))
            per_motor.append({"motor": i + 1, "output_median_pct": motors[-1].output_median_pct,
                              "output_peak_pct": motors[-1].output_peak_pct})
            if longest >= SATURATED_S:
                findings.append(_saturation_finding(i + 1, longest, motors[-1], ts[a], ts[min(b, len(ts) - 1)]))
        return motors, findings, {"per_motor": per_motor}

    # battery

    def _battery(self, topics, params, vehicle, in_air, missing):
        """Median current in settled hover and the sag per cell it causes.

        @relation(LLR-ANL-127, scope=function)"""
        pack = pack_resistance(topics, params)
        if pack is None:
            missing.append("Battery sag in hover: no battery voltage and current in this log.")
            return None, None
        ts, current, r_pack, n_cells = pack
        rows = vtol_hover_mask(topics, vehicle, ts) & _inside(ts, in_air)
        if not rows.any() or _seconds(ts, rows) < MIN_HOVER_S:
            missing.append(f"Battery sag in hover: less than {MIN_HOVER_S:.0f} s of steady hover in this log.")
            return None, None
        amps = float(np.median(current[rows]))
        if not r_pack:
            missing.append("Battery sag in hover: the current never changed enough to measure the pack's resistance.")
            return round(amps, 1), None
        return round(amps, 1), round(r_pack * amps / n_cells, 3)


def _without_assist(runs):
    """A QuadPlane that gets slow in forward flight is helped by its lift motors, which the
    log shows as a transition that starts and ends in forward flight. It isn't one.

    @relation(LLR-ANL-123, scope=function)"""
    out = []
    for state, a, b in runs:
        if state == TO_FORWARD and out and out[-1][0] == FORWARD:
            state = FORWARD
        if out and out[-1][0] == state:
            out[-1] = (state, out[-1][1], b)
        else:
            out.append((state, a, b))
    return out


def _inside(ts, windows):
    m = np.zeros(len(ts), dtype=bool)
    for a, b in windows:
        m |= (ts >= a) & (ts <= b)
    return m


def _seconds(ts, rows) -> float:
    return sum(run_seconds(ts, a, b) for a, b in find_runs(rows))


def _height(topics):
    """(us, m) of the position estimate; only differences matter here."""
    for topic, col, sign in (("vehicle_local_position", "z", -1.0), ("vehicle_global_position", "alt", 1.0)):
        df = topics.get(topic)
        if df is None or col not in df.columns or "timestamp" not in df.columns:
            continue
        df = df[["timestamp", col]].dropna().sort_values("timestamp")
        if len(df) > 1:
            return df["timestamp"].to_numpy(float), sign * df[col].to_numpy(float)
    return None


def _airspeed(topics):
    """(us, m/s) from a fitted sensor; an estimate from wind and groundspeed isnt a measurement."""
    df = topics.get("airspeed_validated")
    if df is None or "timestamp" not in df.columns:
        return None
    col = find_col(df, ["calibrated_airspeed_m_s", "indicated_airspeed_m_s"])
    if col is None:
        return None
    ok = np.isfinite(df[col].to_numpy(float))
    if "airspeed_sensor_measurement_valid" in df.columns:
        ok &= df["airspeed_sensor_measurement_valid"].fillna(0).astype(bool).to_numpy()
    df = df[ok].sort_values("timestamp")
    return (df["timestamp"].to_numpy(float), df[col].to_numpy(float)) if len(df) > 1 else None


def _gave_up(topics) -> np.ndarray:
    """Times (us) the autopilot said or flagged that a transition failed.

    @relation(LLR-ANL-125, scope=function)"""
    times = []
    texts = topics.get("log_messages")
    if texts is not None and len(texts):
        hit = texts["text"].astype(str).str.contains(GAVE_UP)
        times += texts.loc[hit, "timestamp"].astype(float).tolist()
    st = topics.get("vtol_vehicle_status")
    # the flag was renamed in PX4 1.14
    col = find_col(st, ["fixed_wing_system_failure", "vtol_transition_failsafe"]) if st is not None else None
    if col is not None:
        on = st[col].fillna(0).astype(bool).to_numpy()
        times += [float(st["timestamp"].iloc[a]) for a, _ in find_runs(on) if a]
    return np.array(times, dtype=float)


def _at(series, t):
    """Value nearest to t, within a second of it."""
    if series is None:
        return None
    ts, v = series
    k = int(np.argmin(np.abs(ts - t)))
    return round(float(v[k]), 1) if abs(ts[k] - t) <= 1e6 else None


def _peak(series, a, b):
    if series is None:
        return None
    v = series[1][(series[0] >= a) & (series[0] <= b)]
    return round(float(v.max()), 1) if len(v) else None


def _height_lost(series, a, b):
    """Start less the lowest point; 0 when it never went below the start."""
    if series is None:
        return None
    v = series[1][(series[0] >= a) & (series[0] <= b)]
    return round(max(0.0, float(v[0] - v.min())), 1) if len(v) > 1 else None


def _transition_finding(t: VtolTransition):
    """@relation(LLR-ANL-125, scope=function)"""
    if t.outcome not in ("failed", "aborted"):
        return None
    way = "forward flight" if t.direction == "to_forward" else "hover"
    facts = []
    if t.duration_s is not None:
        facts.append(f"lasted {t.duration_s:.1f} s")
    if t.airspeed_reached_ms is not None:
        facts.append(f"reached {t.airspeed_reached_ms:.1f} m/s airspeed")
    if t.height_lost_m is not None:
        facts.append(f"lost {t.height_lost_m:.1f} m of height")
    failed = t.outcome == "failed"
    tech = (f"The transition to {way} at t={t.t_start_s:.1f}s "
            + ("was given up by the autopilot" if failed else "ended back where it started")
            + (f"; it {', '.join(facts)}." if facts else "."))
    start = t.t_start_s * 1e6
    return Finding(
        category=Category.SYSTEM,
        # the autopilots themselves send this at their critical level
        severity=Severity.CRITICAL if failed else Severity.INFO,
        kind="vtol.transition_failed" if failed else "vtol.transition_aborted",
        title=f"Transition to {way.title()} {'Failed' if failed else 'Aborted'}",
        technical_summary=tech,
        plain_english=tech,
        recommendation=(
            "Find out why it did not reach its transition airspeed before flying forward again: forward thrust, "
            "airspeed sensor, and the transition airspeed and time limit settings."
            if failed else
            "Nothing to do if the pilot or the mission called it off."
        ),
        confidence=1.0 if failed else 0.8,
        **when(start, start + t.duration_s * 1e6 if t.duration_s is not None else None),
    )


def _saturation_finding(motor: int, longest: float, m: VtolMotor, t0, t1) -> Finding:
    tech = (
        f"Lift motor {motor} was at its output limit for {longest:.1f} s without a break in hover "
        f"(threshold {SATURATED_S:.0f} s); its median hover output is {m.output_median_pct:.0f}% of the range."
    )
    return Finding(
        category=Category.MOTORS,
        severity=Severity.WARNING,
        kind="vtol.motor_saturation",
        title=f"Lift Motor {motor} at Its Limit in Hover",
        technical_summary=tech,
        plain_english=tech,
        recommendation=(
            f"Check motor {motor}, its prop and its ESC against the others, then the take-off weight, the centre of "
            f"gravity and, on a tiltrotor, that the motor points straight up in hover."
        ),
        confidence=confidence(longest / SATURATED_S - 1, longest),
        **when(t0, t1),
    )
