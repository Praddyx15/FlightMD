"""
BatteryAnalyser: voltage sag (from internal resistance), C-rate, capacity
fade, temperature, and the autopilot's own low-battery warning.

Sag is not "full-pack voltage minus end-of-flight voltage": that is just the
discharge curve. In short windows (IR_WINDOW_S) where the current moves a
lot, we fit V = a + b·t − R·I; the open-circuit voltage barely changes in
that time, so R is the pack's internal resistance. Sag per cell is then
R × (peak current − resting current) / cells.

The autopilot watches the pack too, and its verdict is in the log: PX4's
battery_status.warning, the "Low battery" and "Failsafe activated" lines it
prints, and, where a log has neither, its estimate of the charge left. A
flight the autopilot called low on battery is not a clean one, whatever the
other rules make of the voltage and current (_low_battery).
"""

import re

import numpy as np
import pandas as pd

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.helpers import confidence, downsample, find_col, find_runs, run_seconds, when
from flightmd_core.analysers.phases import flight_phases
from flightmd_core.models.findings import (
    AnalyserResult, Finding, Severity, Category
)

SAG_WARNING_PER_CELL  = 0.50   # V at peak load
SAG_CRITICAL_PER_CELL = 1.00

IR_WINDOW_S = 10.0
IR_MIN_SAMPLES = 10
IR_MIN_STEP_A = 2.0            # and at least 20% of the flight's current range

TEMP_WARNING_C = 60.0          # LiPo/Li-ion upper limit; 45 fires on any hot day

CRATE_WARNING = 30.0           # sustained, against rated capacity

# A pack cannot give much more charge than it is rated for. A "rated
# capacity" the flight overdrew by more than this is not the pack's (a smart
# battery field nobody filled in, a parameter left from another pack); the
# margin is for current sensors that read a few tens of percent high.
CAPACITY_OVERDRAW_FACTOR = 1.5

CAPACITY_FADE_FACTOR = 1.15
MIN_USED_FRACTION = 0.3        # below this the estimate is mostly noise
CIRCULAR_TOLERANCE = 0.03

# PX4 battery_status.warning: 1 low, 2 critical, 3 emergency. 4 and above are
# other states (failed, unhealthy), not a charge level.
WARNING_LOW, WARNING_EMERGENCY = 1, 3
LOW_REMAINING = 0.15           # PX4's BAT_LOW_THR and BAT_CRIT_THR defaults, used
CRITICAL_REMAINING = 0.07      # when the log has no such parameter
LOW_REMAINING_MIN_S = 2.0      # an estimate has to stay low this long; a warning need not
FAILSAFE_WITHIN_S = 5.0        # a "failsafe" line this soon after the warning belongs to it

BATTERY_TOPIC = re.compile(r"^battery_status(?:_\d+)?$")
# "Low battery level", "Critical battery", "Dangerously low battery" (PX4);
# "Battery 1 is low 10.4V used 3050 mAh" (ArduPilot)
LOW_BATTERY_TEXT = re.compile(
    r"\b(low|critical|dangerous\w*|emergency)\b[^.!:]{0,20}\bbattery\b"
    r"|\bbattery\b[^.!:]{0,12}\bis\s+(low|critical)\b", re.IGNORECASE)
FAILSAFE_TEXT = re.compile(r"\bfailsafe\b", re.IGNORECASE)

LIPO_FULL_V = 4.2


def _fraction(value, default: float) -> float:
    """A threshold parameter as a fraction of full charge, or the default
    when it is missing or not strictly between 0 and 1."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if np.isfinite(v) and 0.0 < v < 1.0 else default


class BatteryAnalyser(BaseAnalyser):
    """@relation(LLR-ANL-043, scope=class)"""
    name            = "battery"
    display_name    = "Battery Analysis"
    required_topics = ["battery_status"]
    weight          = 15.0

    def analyse(self, topics, params):
        """@relation(LLR-ANL-053, LLR-ANL-054, scope=function)"""
        df, v_col, i_col = self._rows(topics["battery_status"])
        if df is None:
            return self._skip("battery_status missing voltage, current or timestamp columns.")
        if len(df) < 10:
            return self._skip("Fewer than 10 battery samples with both voltage and current.")

        ts = df["timestamp"].to_numpy(float)
        ts_s = ts / 1e6
        voltage = df[v_col].to_numpy(float)
        current = df[i_col].to_numpy(float)

        n_cells, cells_from = self._cells(df, params, voltage)
        remaining = self._remaining(df)
        consumed_mah = self._integrate(current, ts_s)
        capacity_mah = self._capacity(df, params, self._drawn(df, consumed_mah))

        findings: list[Finding] = []
        health_score = 100.0
        key_metrics: dict[str, float] = {"consumed_mah": round(consumed_mah, 1)}

        r_pack, sag = self._sag(voltage, current, ts_s, n_cells)
        if r_pack is not None:
            key_metrics["sag_per_cell_v"] = round(sag, 4)
            key_metrics["internal_resistance_mohm_per_cell"] = round(r_pack / n_cells * 1000, 2)
            f, p = self._sag_finding(sag, r_pack, n_cells, cells_from, current, ts)
            findings += f
            health_score -= p

        if capacity_mah:
            f, p, c_rate = self._c_rate(current, ts, capacity_mah)
            key_metrics["peak_c_rate"] = round(c_rate, 2)
            findings += f
            health_score -= p

        if remaining is not None and capacity_mah:
            f, p = self._capacity_fade(current, ts_s, remaining, capacity_mah)
            findings += f
            health_score -= p

        temp_col = find_col(df, ["temperature", "temperature_filtered"])
        has_temp = temp_col is not None and np.isfinite(df[temp_col].to_numpy(float)).any()
        if temp_col:
            f, p = self._temperature(df[temp_col].to_numpy(float), ts)
            findings += f
            health_score -= p

        f, p, has_warning = self._low_battery(topics, params)
        findings += f
        health_score -= p

        # flat current and no capacity, temperature or warning state: nothing was checked,
        # so no clean 100 (PR-028)
        if r_pack is None and not capacity_mah and not has_temp and not has_warning and not f:
            return self._skip("No current step, rated capacity or temperature in battery_status.")

        rem_pct = remaining * 100 if remaining is not None else np.full(len(ts), np.nan)
        ts_ms, v_ds, i_ds, r_ds = downsample(ts, voltage, current, rem_pct)
        chart_data = {
            "timestamps": ts_ms,
            "voltage": v_ds,
            "current": i_ds,
            "remaining_pct": r_ds,
            "n_cells": n_cells,
        }
        for f in findings:
            if f.chart_data is None:
                f.chart_data = chart_data

        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=findings,
            health_score=max(0.0, health_score),
            key_metrics=key_metrics,
        )

    def _rows(self, raw):
        """(rows with voltage, current and time, voltage column, current column)."""
        v_col = find_col(raw, ["voltage_v", "voltage_filtered_v", "voltage"])
        i_col = find_col(raw, ["current_a", "current_filtered_a", "current"])
        if v_col is None or i_col is None or "timestamp" not in raw.columns:
            return None, v_col, i_col
        # V, I and t must come from the same rows
        df = raw.dropna(subset=["timestamp", v_col, i_col]).sort_values("timestamp").reset_index(drop=True)
        return df[df[v_col] > 0].reset_index(drop=True), v_col, i_col

    def _cells(self, df, params, voltage) -> tuple[int, str]:
        # todo: battery_status_1 / BAT2_N_CELLS once a second pack is analysed
        """@relation(LLR-ANL-044, scope=function)"""
        if "cell_count" in df.columns:
            c = df["cell_count"].dropna()
            if len(c) and c.max() > 0:
                return int(c.max()), "log"
        for p in ("BAT1_N_CELLS", "BAT_N_CELLS"):
            if params.get(p, 0) > 0:
                return int(params[p]), p
        # guess from the fullest voltage seen; wrong for Li-ion or HV packs
        return max(1, round(float(voltage.max()) / LIPO_FULL_V)), "estimated"

    def _drawn(self, df, consumed_mah: float) -> float:
        """Most charge known to have left the pack, mAh: this log's integral
        or the autopilot's own counter, which also counts what was used
        before logging started.

        @relation(LLR-ANL-095, scope=function)"""
        drawn = consumed_mah if np.isfinite(consumed_mah) else 0.0
        col = find_col(df, ["discharged_mah", "current_consumed_mah"])
        if col is not None:
            counter = df[col].to_numpy(float)
            if np.isfinite(counter).any():
                drawn = max(drawn, float(np.nanmax(counter)))
        return drawn

    def _capacity(self, df, params, drawn_mah: float = 0.0):
        """Rated capacity in mAh, or None. PX4 -1 / 0 mean "not set". A value
        the pack was overdrawn against (CAPACITY_OVERDRAW_FACTOR) is not
        believed, and the next source is tried.

        @relation(LLR-ANL-045, scope=function)"""
        candidates = []
        if "capacity" in df.columns:
            c = df["capacity"].dropna()
            if len(c):
                candidates.append(float(c.max()))
        candidates += [float(params.get(p, 0)) for p in ("BAT1_CAPACITY", "BAT_CAPACITY", "BATT_CAPACITY")]
        for cap in candidates:
            if np.isfinite(cap) and cap > 100 and drawn_mah <= cap * CAPACITY_OVERDRAW_FACTOR:
                return cap
        return None

    def _remaining(self, df):
        """@relation(LLR-ANL-046, scope=function)"""
        col = find_col(df, ["remaining", "remaining_capacity"])
        if col is None:
            return None
        r = df[col].to_numpy(float, copy=True)
        r[r < 0] = np.nan                    # -1 = unknown on MAVLink
        if np.nanmax(r, initial=0) > 1.5:     # percent, not fraction
            r = r / 100.0
        return r if np.isfinite(r).any() else None

    def _integrate(self, current, ts_s) -> float:
        """mAh drawn, trapezoidal.

        @relation(LLR-ANL-047, scope=function)"""
        if len(current) < 2:
            return 0.0
        return float(np.sum((current[:-1] + current[1:]) / 2 * np.diff(ts_s))) / 3.6

    def _sag(self, voltage, current, ts_s, n_cells):
        """Pack internal resistance (Ω) from windowed fits, and the sag per
        cell it implies at this flight's peak load. (None, None) when no
        window had enough current change to measure it.

        @relation(LLR-ANL-048, scope=function)"""
        spread = np.percentile(current, 95) - np.percentile(current, 5)
        min_step = max(IR_MIN_STEP_A, 0.2 * spread)
        estimates = []
        for start in np.arange(ts_s[0], ts_s[-1], IR_WINDOW_S):
            m = (ts_s >= start) & (ts_s < start + IR_WINDOW_S)
            if m.sum() < IR_MIN_SAMPLES:
                continue
            i = current[m]
            if i.max() - i.min() < min_step:
                continue
            a = np.column_stack([np.ones(len(i)), ts_s[m] - start, -i])
            coef, *_ = np.linalg.lstsq(a, voltage[m], rcond=None)
            estimates.append(coef[2])
        if not estimates:
            return None, None

        r = max(0.0, float(np.median(estimates)))
        resting = pd.Series(current).rolling(IR_MIN_SAMPLES, min_periods=1).median().min()
        peak = np.percentile(current, 99)
        return r, r * max(0.0, peak - resting) / n_cells

    def _sag_finding(self, sag, r_pack, n_cells, cells_from, current, ts):
        """@relation(LLR-ANL-049, scope=function)"""
        if sag > SAG_CRITICAL_PER_CELL:
            sev, penalty, thr = Severity.CRITICAL, 30.0, SAG_CRITICAL_PER_CELL
        elif sag > SAG_WARNING_PER_CELL:
            sev, penalty, thr = Severity.WARNING, 15.0, SAG_WARNING_PER_CELL
        else:
            return [], 0.0
        cells = f"{n_cells}S" + (" (estimated from voltage)" if cells_from == "estimated" else "")
        peak_at = int(np.argmax(current))
        tech = (
            f"Internal resistance {r_pack * 1000:.0f} mΩ for the pack ({r_pack / n_cells * 1000:.1f} mΩ/cell, "
            f"{cells}), measured from voltage response to current steps. At the peak load of "
            f"{np.percentile(current, 99):.1f} A that is {sag:.2f} V/cell of sag "
            f"(threshold {thr} V/cell). Normal discharge over the flight is not counted."
        )
        rec = (
            "This pack's internal resistance is high. Cycle-test it with an IR-capable charger and "
            "retire it if the reading confirms; check connectors and wiring for a bad joint first."
            if sev == Severity.CRITICAL else
            "Measure the pack's internal resistance on a charger and compare with its earlier "
            "readings; check connectors, and consider a higher-rated pack for this load."
        )
        return [Finding(
            category=Category.BATTERY,
            severity=sev,
            kind="battery.sag",
            title=f"High Voltage Sag ({sag:.2f}V/cell)",
            technical_summary=tech,
            plain_english=tech,
            recommendation=rec,
            confidence=confidence(sag / thr - 1, quality=0.8 if cells_from == "estimated" else 1.0),
            **when(ts[peak_at]),
        )], penalty

    def _c_rate(self, current, ts, capacity_mah):
        # 1 s median so a single current spike isn't "the C-rate"
        """@relation(LLR-ANL-050, scope=function)"""
        n = max(1, int(round(1e6 / max(np.median(np.diff(ts)), 1.0))))
        sustained = pd.Series(current).rolling(n, min_periods=1).median().to_numpy()
        j = int(np.argmax(sustained))
        c_rate = float(sustained[j]) / (capacity_mah / 1000.0)
        if c_rate <= CRATE_WARNING:
            return [], 0.0, c_rate
        tech = (
            f"Sustained peak current {sustained[j]:.1f} A on a {capacity_mah:.0f} mAh pack = "
            f"{c_rate:.1f}C (threshold {CRATE_WARNING:.0f}C)."
        )
        return [Finding(
            category=Category.BATTERY,
            severity=Severity.WARNING,
            kind="battery.c_rate",
            title=f"High C-Rate Stress ({c_rate:.0f}C)",
            technical_summary=tech,
            plain_english=tech,
            recommendation="Check the pack's continuous C rating covers this load; otherwise use a higher-capacity or higher-rated pack, or reduce weight.",
            confidence=confidence(c_rate / CRATE_WARNING - 1),
            **when(ts[j]),
        )], 10.0, c_rate

    def _capacity_fade(self, current, ts_s, remaining, capacity_mah):
        """@relation(LLR-ANL-051, scope=function)"""
        ok = np.isfinite(remaining)
        if ok.sum() < 10:
            return [], 0.0
        drawn = np.concatenate(([0.0], np.cumsum((current[:-1] + current[1:]) / 2 * np.diff(ts_s)) / 3.6))

        # when "remaining" is itself 1 - drawn/capacity (PX4 with capacity
        # set, every ArduPilot log) comparing the two proves nothing
        model = 1.0 - drawn / capacity_mah
        if np.nanmax(np.abs(remaining[ok] - model[ok])) < CIRCULAR_TOLERANCE:
            return [], 0.0

        first, last = np.flatnonzero(ok)[[0, -1]]
        used = float(remaining[first] - remaining[last])
        if used < MIN_USED_FRACTION:
            return [], 0.0
        estimated = (drawn[last] - drawn[first]) / used
        if estimated * CAPACITY_FADE_FACTOR >= capacity_mah:
            return [], 0.0

        fade = (capacity_mah - estimated) / capacity_mah * 100
        tech = (
            f"{drawn[last] - drawn[first]:.0f} mAh drawn while state of charge fell by {used * 100:.0f}%, "
            f"which implies ~{estimated:.0f} mAh total against a rated {capacity_mah:.0f} mAh "
            f"({fade:.0f}% short)."
        )
        return [Finding(
            category=Category.BATTERY,
            severity=Severity.WARNING,
            kind="battery.capacity_fade",
            title=f"Battery Capacity Fade (~{fade:.0f}% below rated)",
            technical_summary=tech,
            plain_english=tech,
            recommendation="Cycle-test the battery with a cell analyser. If capacity is <80% of rated, retire the pack.",
            confidence=confidence(fade / 30.0, quality=min(1.0, used / 0.6)),
        )], 15.0

    def _low_battery(self, topics, params):
        """The autopilot's own low-battery verdict while armed, from every
        battery instance and from its text messages. Returns (findings,
        penalty, whether a warning state was there to read).

        @relation(LLR-ANL-104, LLR-ANL-105, scope=function)"""
        phases = flight_phases(topics)
        low_thr = _fraction(params.get("BAT_LOW_THR"), LOW_REMAINING)
        crit_thr = min(_fraction(params.get("BAT_CRIT_THR"), CRITICAL_REMAINING), low_thr)

        level, seconds, lowest, has_warning = 0, 0.0, np.nan, False
        onsets: list[float] = []
        ends: list[float] = []
        from_state = False
        for key in sorted(k for k in topics if BATTERY_TOPIC.match(k)):
            df = topics[key]
            if df is None or "timestamp" not in df.columns:
                continue
            df = df.dropna(subset=["timestamp"]).sort_values("timestamp")
            if df.empty:
                continue
            ts = df["timestamp"].to_numpy(float)
            armed = phases.mask(ts, "armed")
            remaining = self._remaining(df)
            warn = df["warning"].to_numpy(float) if "warning" in df.columns else np.full(len(ts), np.nan)
            if np.isfinite(warn).any():
                has_warning = True
                state = np.where(np.isfinite(warn) & (warn >= WARNING_LOW) & (warn <= WARNING_EMERGENCY), warn, 0.0)
                state = np.where(armed, state, 0.0)
                runs = find_runs(state > 0)
                if runs:
                    from_state = True
                    level = max(level, 2 if state.max() > WARNING_LOW else 1)
            elif remaining is not None:
                below = armed & (remaining < low_thr)       # NaN compares False
                runs = [r for r in find_runs(below) if run_seconds(ts, *r) >= LOW_REMAINING_MIN_S]
                if runs:
                    deep = armed & (remaining < crit_thr)
                    held = any(run_seconds(ts, *r) >= LOW_REMAINING_MIN_S for r in find_runs(deep))
                    level = max(level, 2 if held else 1)
            else:
                continue
            for a, b in runs:
                seconds += run_seconds(ts, a, b)
                onsets.append(ts[a])
                ends.append(ts[b - 1])
                if remaining is not None and np.isfinite(remaining[a:b]).any():
                    lowest = np.nanmin([lowest, np.nanmin(remaining[a:b])])

        said, failsafe = [], False
        msgs = topics.get("log_messages")
        if msgs is not None and "text" in msgs.columns and "timestamp" in msgs.columns and len(msgs):
            m_ts = msgs["timestamp"].to_numpy(float)
            m_armed = phases.mask(m_ts, "armed")
            texts = msgs["text"].astype(str).to_numpy()
            for t, text, ok in zip(m_ts, texts, m_armed):
                m = LOW_BATTERY_TEXT.search(text)
                if ok and m:
                    said.append((t, text))
                    onsets.append(t)
                    ends.append(t)
                    word = (m.group(1) or m.group(2)).lower()
                    level = max(level, 1 if word == "low" else 2)
            failsafe = any(FAILSAFE_TEXT.search(text) and any(0 <= t - o <= FAILSAFE_WITHIN_S * 1e6 for o in onsets)
                           for t, text in zip(m_ts, texts))

        if not level:
            return [], 0.0, has_warning

        sev, penalty = (Severity.CRITICAL, 30.0) if level == 2 else (Severity.WARNING, 15.0)
        first = min(onsets)
        where = phases.describe("armed")
        parts = []
        if from_state:
            parts.append(f"The autopilot held its battery warning at "
                         f"{'critical or worse' if level == 2 else 'low'} for {seconds:.1f} s {where}, "
                         f"first at {first / 1e6:.1f} s.")
        elif seconds:
            parts.append(f"The autopilot's estimate of the charge left stayed below {low_thr * 100:.0f}% "
                         f"for {seconds:.1f} s {where}, first at {first / 1e6:.1f} s.")
        if said:
            parts.append(f"It logged \"{said[0][1]}\" at {said[0][0] / 1e6:.1f} s"
                         + (f" and {len(said) - 1} more such message(s)." if len(said) > 1 else "."))
        if np.isfinite(lowest):
            parts.append(f"Its estimate of the charge left fell to {lowest * 100:.0f}%.")
        if failsafe:
            parts.append("A failsafe message followed within seconds.")
        tech = " ".join(parts)
        return [Finding(
            category=Category.BATTERY,
            severity=sev,
            kind="battery.low",
            title="Battery Critically Low" if level == 2 else "Low Battery Warning From the Autopilot",
            technical_summary=tech,
            plain_english=tech,
            recommendation=(
                "Land with more charge in hand: shorten the flight or fit a larger pack. If the pack was "
                "not really empty, check the cell count, the empty and full cell voltages and the capacity "
                "the autopilot is set up with."
            ),
            confidence=confidence(1.0 if from_state or said else 0.5, seconds if seconds else None),
            **when(first, max(ends)),
        )], penalty, has_warning

    def _temperature(self, temp, ts):
        """@relation(LLR-ANL-052, scope=function)"""
        if not np.isfinite(temp).any():
            return [], 0.0
        peak = float(np.nanmax(temp))
        if peak <= TEMP_WARNING_C:
            return [], 0.0
        hot = np.flatnonzero(temp > TEMP_WARNING_C)
        tech = (
            f"Battery temperature reached {peak:.1f}°C (threshold {TEMP_WARNING_C:.0f}°C); "
            f"mean {float(np.nanmean(temp)):.1f}°C."
        )
        return [Finding(
            category=Category.BATTERY,
            severity=Severity.WARNING,
            kind="battery.thermal",
            title=f"Battery Thermal Stress ({peak:.0f}°C)",
            technical_summary=tech,
            plain_english=tech,
            recommendation="Allow battery to cool before next flight. Check for adequate airflow around battery. Reduce aggressive manoeuvres.",
            confidence=confidence((peak - TEMP_WARNING_C) / 20.0),
            **when(ts[hot[0]], ts[hot[-1]]),
        )], 15.0


def pack_resistance(topics, params):
    """(us, A, pack resistance in ohm, cells) for the first battery, measured
    the way the sag check does; the resistance is None when the current never
    changed enough. None without 10 samples of voltage and current.

    @relation(LLR-ANL-127, scope=function)"""
    raw = topics.get("battery_status")
    if raw is None:
        return None
    b = BatteryAnalyser()
    df, v_col, i_col = b._rows(raw)
    if df is None or len(df) < 10:
        return None
    ts = df["timestamp"].to_numpy(float)
    voltage, current = df[v_col].to_numpy(float), df[i_col].to_numpy(float)
    n_cells, _ = b._cells(df, params, voltage)
    r_pack, _ = b._sag(voltage, current, ts / 1e6, n_cells)
    return ts, current, r_pack, n_cells
