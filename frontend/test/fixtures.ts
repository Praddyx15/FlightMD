import type { AnalyserResult, Finding, FlightMDReport, ParamRecommendation, VtolFlight } from "@/lib/types";

export function finding(over: Partial<Finding> = {}): Finding {
  return {
    id: "f1",
    category: "battery",
    severity: "warning",
    title: "Battery sag",
    technical_summary: "",
    plain_english: "",
    recommendation: "",
    confidence: 0.9,
    timestamp_start_ms: null,
    timestamp_end_ms: null,
    chart_data: null,
    param_changes: [],
    ...over,
  };
}

export function param(over: Partial<ParamRecommendation> = {}): ParamRecommendation {
  return {
    param_name: "MC_ROLLRATE_P",
    current_value: 0.15000000596046448,
    suggested_value: 0.12,
    unit: null,
    change_direction: "decrease",
    reason: "roll oscillation",
    ...over,
  };
}

export function vtolResult(over: Partial<VtolFlight> = {}): AnalyserResult {
  return {
    analyser: "vtol",
    display_name: "VTOL Flight Phases",
    findings: [],
    health_score: 70,
    skipped: false,
    skip_reason: null,
    assessed: true,
    processing_ms: 3,
    key_metrics: { hover_s: 92.4, forward_s: 311, transitions: 3, failed_transitions: 1 },
    vtol: {
      kind: "standard",
      phases: [{ phase: "hover", t_start_s: 10, t_end_s: 60 }, { phase: "to_forward", t_start_s: 60, t_end_s: 68.4 }],
      hover_s: 92.4,
      forward_s: 311,
      transition_s: 24.6,
      transitions: [
        {
          direction: "to_forward", outcome: "completed", t_start_s: 65, duration_s: 8.4, height_lost_m: 3.2,
          airspeed_start_ms: 1.5, airspeed_reached_ms: 17.9,
        },
        {
          direction: "to_hover", outcome: "completed", t_start_s: 250, duration_s: 6.2, height_lost_m: null,
          airspeed_start_ms: 18, airspeed_reached_ms: null,
        },
        {
          direction: "to_forward", outcome: "failed", t_start_s: 300, duration_s: 10, height_lost_m: 12,
          airspeed_start_ms: 1, airspeed_reached_ms: 9,
        },
      ],
      motors: [
        { motor: 5, output_median_pct: 54, output_peak_pct: 71, headroom_pct: 29, at_limit_s: 0 },
        { motor: 6, output_median_pct: 62, output_peak_pct: 100, headroom_pct: 0, at_limit_s: 2.5 },
      ],
      hover_current_a: 41.27,
      hover_sag_per_cell_v: 0.118,
      not_available: ["Height lost in transitions: no height estimate in this log."],
      ...over,
    },
  };
}

export function report(over: Partial<FlightMDReport> = {}, meta: Partial<FlightMDReport["metadata"]> = {}): FlightMDReport {
  return {
    report_id: "r1",
    schema_version: "1.7",
    overall_score: 72,
    score_label: "Caution",
    letter_grade: "C",
    executive_summary: "",
    findings: [],
    param_change_sheet: [],
    analyser_results: [],
    processing_time_ms: 1000,
    file_name: "flight.tlog",
    file_size_bytes: 1000,
    ...over,
    metadata: {
      duration_seconds: 300,
      firmware_version: null,
      hardware_id: null,
      airframe_id: null,
      airframe_name: null,
      vehicle_type: null,
      log_start_utc: null,
      arm_count: 1,
      flight_modes_used: [],
      max_altitude_m: null,
      max_speed_ms: null,
      total_distance_m: null,
      px4_version: null,
      available_topics: [],
      ...meta,
    },
  };
}
