# Report schema changelog

`FlightMDReport.schema_version`. Every change so far is additive: a reader
written for an older version can read a newer report by ignoring fields it
doesn't know. The JSON Schema for each published version is
`flightmd-report-<version>.json` next to this file (1.7 is the first one
published; earlier versions are only described here).

To change the schema: edit `flightmd_core/models/`, bump `schema_version`,
run `python scripts/export_schema.py`, add a section here, then run
`python scripts/export_sample_report.py`. `tests/test_schema.py` fails until
the published files match the model.

`sample-report-<version>.json` is a whole report of that version to test a
reader against: the analysis of `tests/sample_logs/sample_flawed.bin` with the
chart arrays thinned to 12 points. 1.8 is the first one. The log is from a
copter, so `vtol` is null in it.

## 1.8

- `FlightMDReport.score_hold`: set when a finding holds `overall_score` below
  the weighted average of the checks. `ceiling` (89 for a warning, 59 for a
  critical finding, 49 when the log stops in flight; the lowest wins),
  `score_before` (the average), `severity`, `finding_id` and `finding_kind` of
  the finding behind it, and `reason` in plain words. Null when nothing held
  the score, and in older reports. `score_label` and `letter_grade` are for the
  held score, so a report with a warning is never "Excellent". The same log can
  score lower than it did under 1.7. `executive_summary` does not explain the
  held score, so a reader that shows the summary should show `reason` with it.
- `FlightMetadata.autopilot` ("px4", "ardupilot", "betaflight", "dji",
  "unknown"), `vehicle_frame` ("multirotor", "fixed_wing", "vtol", "rover",
  "unknown") and `vtol_kind` ("standard", "tiltrotor", "tailsitter" or null):
  the one vehicle identity every check went by. `vehicle_type` is unchanged.
- New analyser `vtol` (weight 0), only in the report of a VTOL, and
  `AnalyserResult.vtol` on its result: `phases` (hover, to_forward, forward,
  to_hover), `transitions` with outcome, duration, height lost and airspeed,
  `motors` with output and headroom in hover, `hover_current_a`,
  `hover_sag_per_cell_v`, and `not_available`, which says what the log can't
  tell. Null on every other module.
- On a VTOL the oscillation findings are per flight phase (the title ends in "in
  Hover", "in Forward Flight" or "in Transition"), and its key metrics come with
  `hover_`, `forward_`, `transition_` or `other_` in front next to the plain names.
- The spectrum in the oscillation `chart_data` is rounded (frequencies to 0.001
  Hz, amplitudes to 5 significant digits), which halves its size. On a VTOL it says
  which `phase` it is from ("hover", "forward", "transition", "other").
- `Finding.params` and the advice name a gain or filter as the log's own firmware
  does (`RLL2SRV_P` before ArduPlane 4.1, `RLL_RATE_P` after). A gain the log
  doesn't have is not named any more.
- New `Finding.kind` values: `oscillation.transition`,
  `vtol.transition_failed`, `vtol.transition_aborted`, `vtol.motor_saturation`.

## 1.7

- `Finding.params: list[str]`: every parameter the finding's recommendation
  touches, including the ones in `param_changes`. Used to match a finding to
  parameter changes applied afterwards (tune, fly, verify). Reports older than
  1.7 get it filled from `param_changes` when loaded.
- `FlightMDReport.generated_at`: ISO-8601 UTC time the report was built.
- `FlightMetadata.log_sha256`, `source_format`, `planning_brief_sha256`,
  `gps_path_t_s` (per-point log-relative seconds, same length as `gps_path`).
- `airframe_name` is now filled for PX4 (SYS_AUTOSTART) and ArduPilot
  (FRAME_CLASS / FRAME_TYPE).
- New `Finding.kind` values: `vibration.imu_errors`, `ekf.innovation_ratio_high`,
  `ekf.filter_fault`, `ekf.sensor_timeout`, `params.arming_checks_off`,
  `power.vcc_out_of_range`, `power.overcurrent`. New analyser `power`
  (weight 0). `params.deprecated` is no longer produced.
- Vibration `chart_data` from the autopilot's own metric carries `vibe`,
  `warn`, `crit` (and `metric` for PX4) instead of raw `x/y/z`.

## 1.6

- `AnalyserResult.assessed` (false = the module couldn't check anything; not
  the same as a clean 100).
- `FlightMDReport.assessed_fraction`: share of the score weight assessed.
- `Finding.t_start_s` / `t_end_s` (seconds; the ms pair is kept),
  `Finding.kind`, `Finding.confidence_level`.
- `FlightMetadata.armed_windows`, `parse_warnings`.
- `overall_score` is 0 with `score_label` "Not assessed" and `letter_grade`
  "-" when nothing could be assessed.

## 1.5

- `FlightMetadata.location_name` (reverse-geocoded place name).

## 1.4

- `Category.ASCENT_PROFILE` and the `ascent_profile` analyser (unweighted).
- `FlightMetadata.gps_path_wind_speed_ms` and `gps_path_hdop` (landed just
  before this bump, under 1.3).

## 1.3

- `AnalyserResult.key_metrics: dict[str, float]`, headline numbers whether or
  not a finding fired.

## 1.2

- `FlightMDReport.letter_grade`.
- `FlightMetadata.weather`, `gps_path`.
- Removed `claude_model_findings` / `claude_model_summary`: findings and
  summary are rule-based now. (1.1 was never released.)

## 1.0

- First release.
