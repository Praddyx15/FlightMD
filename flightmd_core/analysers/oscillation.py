"""
OscillationAnalyser: sustained roll/pitch/yaw rate oscillations.

Each in-flight stretch of angular-rate data is resampled onto a uniform grid
(gaps over GAP_FACTOR x the normal interval split it) and cut into ~4 s
Hann windows with 50% overlap (a spectrogram). Per window we take the
biggest narrow peak in the band and estimate its amplitude in deg/s from
the power around the peak. Fixed-length windows make the numbers independent
of log length, and looking per window means a 20 s burst in a 20 min flight
still shows up. Windows are 4 s so a 1 Hz attitude-loop wobble still gets
four cycles per window.

Severity comes from the oscillation amplitude (deg/s), gated on the peak
standing well clear of the noise floor (prominence). What to change depends
on where the peak sits:
  < MID_BAND_HZ        rate P too high      -> reduce P
  MID..HIGH_BAND_HZ    D term / D filtering -> reduce D, lower D cutoff
  > HIGH_BAND_HZ       mechanical / noise   -> no gain change, check frame

A VTOL flies on two sets of gains, so its hover, its forward flight and its
transitions are looked at one by one. Hover and forward flight get advice for
the gains that were flying it; in a transition both loops share the aircraft
and no gain can be blamed, so that one is only reported.

@relation(LLR-DYN-001, LLR-DYN-019, scope=file)
"""

import numpy as np
import pandas as pd
from scipy import signal

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.helpers import confidence, find_col, sample_rate_hz, to_list, when
from flightmd_core.analysers.phases import FORWARD, HOVER, TO_FORWARD, TO_HOVER, flight_phases, vtol_phases
from flightmd_core.analysers.vehicle import RATE_GAINS, names_in_log, rate_gain_names, vtol_rate_gain_names
from flightmd_core.models.findings import (
    AnalyserResult, Finding, Severity, Category, ParamRecommendation
)

PENALTIES = {"SEVERE": 30, "MODERATE": 15, "MILD": 5}

# oscillation amplitude, deg/s
AMP_SEVERE   = 40.0
AMP_MODERATE = 15.0
AMP_MILD     = 5.0

# peak power / median band power in one window; white noise alone stays
# under ~20, and a peak also has to hold for three windows in a row
MIN_PROMINENCE = 25.0

FREQ_LOW = 1.0          # Hz; slower than this is piloting, not a control loop
FREQ_HIGH_CAP = 100.0
MID_BAND_HZ = 12.0
HIGH_BAND_HZ = 35.0

SEGMENT_S = 4.0
OVERLAP = 0.5
# a transition takes 5-10 s, two windows at half overlap with the end of it unseen
TRANSITION_OVERLAP = 0.875
GAP_FACTOR = 5.0
MIN_RATE_HZ = 10.0      # tlog ATTITUDE at 2-4 Hz can't see a control-loop oscillation
CHART_FREQ_MIN = 0.5
CHART_MAX_BINS = 512

# what the D-band and mechanical advice point at, for Finding.params: every name it has
# had, newest firmware first
D_FILTER = {
    "px4": [("IMU_DGYRO_CUTOFF",), ("MC_DTERM_CUTOFF",)],                   # until 1.9
    "ardupilot": [("ATC_RAT_{ax}_FLTD",), ("ATC_RAT_{ax}_FILT",),           # until 3.6
                  ("RATE_{ax}_FILT_HZ",)],                                  # until 3.3
}
NOTCH = {
    "px4": [("IMU_GYRO_NF0_FRQ", "IMU_GYRO_NF0_BW"),
            ("IMU_GYRO_NF_FREQ", "IMU_GYRO_NF_BW")],                        # 1.11 and 1.12
    "ardupilot": [("INS_HNTCH_ENABLE", "INS_HNTCH_FREQ"),
                  ("INS_NOTCH_ENABLE", "INS_NOTCH_FREQ")],                  # before 4.0
}
PHASE_WORDS = {"hover": "in hover", "forward": "in forward flight", "transition": "in transition",
               "other": "outside the known flight phases"}
_AP_AXIS = {"roll": "RLL", "pitch": "PIT", "yaw": "YAW"}


class OscillationAnalyser(BaseAnalyser):
    name          = "oscillation"
    display_name  = "Oscillation Analysis"
    required_topics = ["vehicle_angular_velocity"]
    weight        = 20.0

    def analyse(self, topics, params):
        """@relation(LLR-DYN-002, LLR-DYN-003, LLR-DYN-010, LLR-DYN-011, scope=function)"""
        df = topics["vehicle_angular_velocity"]
        if "timestamp" not in df.columns:
            return self._skip("Angular velocity topic has no timestamps.")

        axes = {
            "roll":  find_col(df, ["rollspeed", "xyz[0]", "x"]),
            "pitch": find_col(df, ["pitchspeed", "xyz[1]", "y"]),
            "yaw":   find_col(df, ["yawspeed", "xyz[2]", "z"]),
        }
        phases = flight_phases(topics)
        vehicle = self.identity(params)
        parts = _vtol_parts(topics, vehicle)

        findings: list[Finding] = []
        key_metrics: dict[str, float] = {}
        assessed_any = False
        slow_rate = None

        levels: dict[str, str] = {}
        for axis, col, part, keep in (
                (axis, _axis_column(axes, axis, vehicle, part), part, keep)
                for part, keep in parts for axis in axes):
            if col is None:
                continue
            d = df[["timestamp", col]].dropna().sort_values("timestamp")
            t = d["timestamp"].to_numpy(float)
            d = d[phases.mask(t, "in_air") & (keep(t) if keep else True)]
            ts = d["timestamp"].to_numpy(float)
            x = d[col].to_numpy(float)
            fs = sample_rate_hz(ts, 0.0)
            if fs < MIN_RATE_HZ:
                slow_rate = fs
                continue

            spec = self._spectrogram(ts, x, fs, TRANSITION_OVERLAP if part == "transition" else OVERLAP)
            if spec is None:
                continue
            assessed_any = True
            res = self._worst(spec)
            if part is not None:
                _keep_to_stretch(ts, res)
            # print(axis, res["peak_hz"], res["amp_dps"], res["prominence"])

            numbers = {
                f"{axis}_peak_hz": round(res["peak_hz"], 3),
                f"{axis}_norm_amp": round(res["prominence"], 3),
                f"{axis}_osc_amp_dps": round(res["amp_dps"], 2),
            }
            if part is not None:
                key_metrics.update({f"{part}_{k}": v for k, v in numbers.items()})
            # the plain names carry the worst part, which is all there is but on a VTOL
            if part is None or numbers[f"{axis}_osc_amp_dps"] >= key_metrics.get(f"{axis}_osc_amp_dps", 0.0):
                key_metrics.update(numbers)

            chart = {"axis": axis, **({"phase": part} if part else {}), **self._chart(spec), "peak_hz": res["peak_hz"],
                     "norm_amp": res["prominence"], "amp_dps": res["amp_dps"]}

            level = self._level(res)
            if part == "transition":
                # the attitude loops are chasing a moving target here, so a brief mild one is
                # normal, and there is nothing to change: one step milder than in steady flight
                level = {"SEVERE": "MODERATE", "MODERATE": "MILD"}.get(level, "NONE")
            if level == "NONE":
                continue
            # one axis costs its worst part once, not once per part
            if PENALTIES[level] > PENALTIES.get(levels.get(axis), 0):
                levels[axis] = level
            findings.append(self._finding(axis, level, res, fs, chart, params, vehicle, phases, part))

        health_score = max(0.0, 100.0 - sum(PENALTIES[lv] for lv in levels.values()))
        if not assessed_any:
            if slow_rate is not None:
                return self._skip(
                    f"Angular rate is logged at {slow_rate:.1f} Hz; oscillation analysis needs "
                    f"at least {MIN_RATE_HZ:.0f} Hz."
                )
            return self._skip(
                f"Not enough angular-rate data ({phases.describe()}) for a {SEGMENT_S:.0f} s analysis window."
            )

        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=findings,
            health_score=health_score,
            key_metrics=key_metrics,
        )

    def _spectrogram(self, ts, x, fs, overlap=OVERLAP):
        """Per-window PSDs over every gap-free stretch. Returns the band
        frequencies, PSD columns, window centre times (µs) and the full
        frequency axis + mean PSD for the chart; None if no stretch is long
        enough for one window.

        @relation(LLR-DYN-004, LLR-DYN-005, scope=function)"""
        nper = int(2 ** round(np.log2(SEGMENT_S * fs)))
        dt_us = 1e6 / fs
        breaks = np.flatnonzero(np.diff(ts) > GAP_FACTOR * dt_us) + 1
        cols, times = [], []
        freqs = None
        for seg in np.split(np.arange(len(ts)), breaks):
            if len(seg) < nper:
                continue
            t_seg = ts[seg]
            grid = np.arange(t_seg[0], t_seg[-1], dt_us)
            if len(grid) < nper:
                continue
            y = np.interp(grid, t_seg, x[seg])
            f, tt, S = signal.spectrogram(
                y, fs=fs, window="hann", nperseg=nper, noverlap=int(nper * overlap),
                detrend="constant", scaling="density", mode="psd",
            )
            freqs = f
            cols.append(S)
            times.append(grid[0] + tt * 1e6)
        if not cols:
            return None

        S = np.concatenate(cols, axis=1)
        hi = min(FREQ_HIGH_CAP, 0.8 * fs / 2)
        band = (freqs >= FREQ_LOW) & (freqs <= hi)
        return {
            "freqs": freqs, "band": band, "S": S,
            "times": np.concatenate(times), "df": float(freqs[1] - freqs[0]),
            "fs": fs, "seg_us": nper * dt_us, "hop_s": nper * (1 - overlap) * dt_us / 1e6,
        }

    def _worst(self, spec):
        """@relation(LLR-DYN-006, LLR-DYN-007, LLR-DYN-008, scope=function)"""
        fb = spec["freqs"][spec["band"]]
        Sb = spec["S"][spec["band"]]
        cols = np.arange(Sb.shape[1])
        pk = Sb.argmax(axis=0)
        floor = np.median(Sb, axis=0)
        prom = Sb[pk, cols] / np.maximum(floor, 1e-30)

        # sinusoid power = PSD above the floor over the Hann main lobe
        amp = np.empty(len(cols))
        for j, k in enumerate(pk):
            lo, hi = max(0, k - 2), min(len(fb), k + 3)
            p = np.clip(Sb[lo:hi, j] - floor[j], 0, None).sum() * spec["df"]
            amp[j] = np.degrees(np.sqrt(2 * p))
        amp[prom < MIN_PROMINENCE] = 0.0

        # sustained = median of three neighbouring windows (~8 s), so one
        # window with a bump doesn't count
        amp_s = pd.Series(amp).rolling(3, min_periods=1, center=True).median().to_numpy()
        prom_s = pd.Series(prom).rolling(3, min_periods=1, center=True).median().to_numpy()
        j = int(np.argmax(amp_s))
        if amp_s[j] > 0:
            peak_hz = float(fb[pk[j]])
        else:
            # nothing stands out; report where the average spectrum peaks so
            # the trend metric still means something
            peak_hz = float(fb[np.argmax(Sb.mean(axis=1))])

        # windows that carry the same oscillation, for the time span
        same = (amp >= AMP_MILD) & (np.abs(fb[pk] - peak_hz) <= 2.0)
        half = spec["seg_us"] / 2
        t0 = float(spec["times"][same].min() - half) if same.any() else None
        t1 = float(spec["times"][same].max() + half) if same.any() else None
        return {
            "peak_hz": peak_hz,
            "amp_dps": float(amp_s[j]),
            "prominence": float(prom_s[j]),
            "t0": t0, "t1": t1,
            "at": float(spec["times"][j]),
            "duration_s": float(same.sum() * spec["hop_s"]),
            "fs": spec["fs"],
        }

    def _level(self, res) -> str:
        """@relation(LLR-DYN-009, scope=function)"""
        if res["prominence"] < MIN_PROMINENCE:
            return "NONE"
        a = res["amp_dps"]
        if a >= AMP_SEVERE:
            return "SEVERE"
        if a >= AMP_MODERATE:
            return "MODERATE"
        if a >= AMP_MILD:
            return "MILD"
        return "NONE"

    def _chart(self, spec) -> dict:
        """@relation(LLR-DYN-012, scope=function)"""
        f = spec["freqs"]
        psd = spec["S"].mean(axis=1)
        keep = f >= CHART_FREQ_MIN
        f, psd = f[keep], psd[keep]
        step = max(1, int(np.ceil(len(f) / CHART_MAX_BINS)))
        return {
            # 17 digits per bin would double the size of the chart
            "frequencies": to_list(np.round(f[::step], 3)),
            "amplitudes": [v if v is None else float(f"{v:.5g}") for v in to_list(np.sqrt(psd[::step]))],   # rad/s/√Hz
        }

    def _finding(self, axis, level, res, fs, chart, params, vehicle, phases, part=None) -> Finding:
        """@relation(LLR-DYN-013, LLR-DYN-014, LLR-DYN-015, LLR-DYN-016, LLR-DYN-017, LLR-DYN-018, scope=function)"""
        hz = res["peak_hz"]
        amp = res["amp_dps"]
        severity = {"SEVERE": Severity.CRITICAL, "MODERATE": Severity.WARNING, "MILD": Severity.INFO}[level]
        threshold = {"SEVERE": AMP_SEVERE, "MODERATE": AMP_MODERATE, "MILD": AMP_MILD}[level]
        if part == "transition":
            return self._transition_finding(axis, severity, res, fs, chart)
        if part in ("hover", "forward"):
            p_name, d_name = vtol_rate_gain_names(vehicle, axis, part, params)
        else:
            p_name, d_name = rate_gain_names(vehicle, axis, params)
        on_lift_motors = vehicle.frame == "multirotor" or part == "hover"

        changes: list[ParamRecommendation] = []
        touched: list[str] = []
        if hz < MID_BAND_HZ:
            kind = "oscillation.rate_p"
            touched = [p_name] if p_name else []
            rec = f"Lower the {axis} rate P gain by about 13%."
            cur = params.get(p_name) if p_name else None
            if cur is not None and cur > 0:
                new = round(cur * 0.87, 4)
                changes.append(ParamRecommendation(
                    param_name=p_name, current_value=round(cur, 6), suggested_value=new,
                    change_direction="decrease",
                    reason=f"Reduce {axis}-rate P by ~13% to damp the {hz:.1f} Hz oscillation",
                ))
                rec = f"Reduce {p_name} from {cur:g} to {new:g} (about 13%), then re-test."
        elif hz < HIGH_BAND_HZ:
            kind = "oscillation.rate_d"
            rec = f"Lower the {axis} rate D gain by about 15%, or lower the D-term filter cutoff."
            if d_name:
                touched = [d_name]
                if on_lift_motors:
                    prefix = "Q_A_" if part == "hover" else "ATC_"
                    touched += names_in_log(
                        [(name.format(ax=_AP_AXIS[axis]).replace("ATC_", prefix),)
                         for name, in D_FILTER.get(vehicle.autopilot, [])], params)
            cur = params.get(d_name) if d_name else None
            if cur is not None and cur > 0:
                new = round(cur * 0.85, 5)
                changes.append(ParamRecommendation(
                    param_name=d_name, current_value=round(cur, 6), suggested_value=new,
                    change_direction="decrease",
                    reason=f"{hz:.0f} Hz is D-term territory; reduce {axis}-rate D by ~15%",
                ))
                rec = (f"Reduce {d_name} from {cur:g} to {new:g} (about 15%), or lower the "
                       f"D-term filter cutoff. Don't raise D for this one.")
        else:
            kind = "oscillation.mechanical"
            rec = ("Check props, motor mounts and flight-controller mounting before touching gains; "
                   "if it persists, set up a notch filter at this frequency.")
            touched = list(names_in_log(NOTCH.get(vehicle.autopilot, []), params))

        where = PHASE_WORDS[part] if part else phases.describe()
        if vehicle.frame == "vtol" and kind != "oscillation.mechanical":
            if changes:
                rec += f" This gain flies the aircraft {where} only."
            elif part in ("hover", "forward"):
                rec = (f"No gain value is suggested: this log has no {axis} {kind[-1].upper()} gain for the "
                       f"controller that flies the aircraft {where}.")
            else:
                rec = ("No gain is suggested: the log does not say whether the hover or the forward flight "
                       "controller was flying the aircraft here.")
        elif not changes and kind != "oscillation.mechanical":
            if axis not in RATE_GAINS.get((vehicle.autopilot, vehicle.frame), {}):
                rec += f" (No {axis} gain is suggested for this vehicle type: {vehicle.frame}, {vehicle.autopilot}.)"
            elif params and not touched:
                rec += f" (This log has no {axis} rate {kind[-1].upper()} gain, so no value is suggested.)"

        tech = (
            f"{axis.capitalize()} rate oscillation at {hz:.1f} Hz, amplitude {amp:.1f} deg/s "
            f"({level.lower()}, threshold {threshold:.0f} deg/s), peak {res['prominence']:.0f}x "
            f"the noise floor, present for ~{res['duration_s']:.0f} s {where}. "
            f"Rate data at {fs:.0f} Hz."
        )
        quality = min(1.0, (fs / 2) / (2 * hz)) if hz > 0 else 1.0
        return Finding(
            category=Category.OSCILLATION,
            severity=severity,
            kind=kind,
            title=f"{axis.capitalize()}-Axis Oscillation at {hz:.1f} Hz" + _title_end(part),
            technical_summary=tech,
            plain_english=tech,
            recommendation=rec,
            confidence=confidence(amp / threshold - 1, res["duration_s"], quality),
            chart_data=chart,
            param_changes=changes,
            params=touched,
            **when(res["t0"], res["t1"]),
        )

    def _transition_finding(self, axis, severity, res, fs, chart) -> Finding:
        """@relation(LLR-DYN-070, scope=function)"""
        hz, amp = res["peak_hz"], res["amp_dps"]
        tech = (
            f"{axis.capitalize()} rate oscillation at {hz:.1f} Hz, amplitude {amp:.1f} deg/s, for "
            f"~{res['duration_s']:.0f} s while the aircraft was in transition between hover and forward flight. "
            f"Rate data at {fs:.0f} Hz."
        )
        return Finding(
            category=Category.OSCILLATION,
            severity=severity,
            kind="oscillation.transition",
            title=f"{axis.capitalize()}-Axis Oscillation at {hz:.1f} Hz" + _title_end("transition"),
            technical_summary=tech,
            plain_english=tech,
            recommendation=(
                "No gain change is suggested: the hover and the forward flight controllers share the aircraft in a "
                "transition. Settle hover and forward flight first, then look at the transition again."
            ),
            confidence=confidence(amp / AMP_MODERATE - 1, res["duration_s"]),
            chart_data=chart,
            **when(res["t0"], res["t1"]),
        )


def _title_end(part) -> str:
    if part in (None, "other"):
        return ""
    return " in " + PHASE_WORDS[part][len("in "):].title()


def _keep_to_stretch(ts, res) -> None:
    """A part of a VTOL flight comes in several stretches, with other flying in between.
    Point the finding at the one with the worst of it."""
    if res["t0"] is None:
        return
    breaks = np.flatnonzero(np.diff(ts) > 1e6)
    k = int(np.searchsorted(ts[breaks], res["at"]))
    first = ts[breaks[k - 1] + 1] if k else ts[0]
    last = ts[breaks[k]] if k < len(breaks) else ts[-1]
    res["t0"], res["t1"] = max(res["t0"], float(first)), min(res["t1"], float(last))


def _vtol_parts(topics, vehicle):
    """[(part, us -> mask)] of flight to look at on its own. (None, None) is the whole
    flight: for anything but a VTOL, and for a VTOL whose log doesn't say when it hovers.

    @relation(LLR-DYN-069, scope=function)"""
    vp = vtol_phases(topics, vehicle)
    if vp is None:
        return [(None, None)]

    def hover(t):
        return vp.settled_hover(t)

    def forward(t):
        return vp.mask(t, FORWARD)

    def transition(t):
        # with the first moments of hover, when it is still slowing down
        return vp.mask(t, TO_FORWARD, TO_HOVER, HOVER) & ~hover(t)

    def other(t):
        return ~(hover(t) | forward(t) | transition(t))

    return [("hover", hover), ("forward", forward), ("transition", transition), ("other", other)]


def _axis_column(axes, axis, vehicle, part):
    """The rate column of an axis. A tailsitter pitches through 90 degrees between its two
    ways of flying, so its roll in one is its yaw in the other. PX4 logs rates in the hover
    frame and ArduPilot in the plane's.

    @relation(LLR-DYN-071, scope=function)"""
    turned = {"px4": "forward", "ardupilot": "hover"}.get(vehicle.autopilot)
    if vehicle.vtol_kind == "tailsitter" and part == turned:
        axis = {"roll": "yaw", "yaw": "roll"}.get(axis, axis)
    return axes[axis]
