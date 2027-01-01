"""
FlightMD report models: the data contract.

The web app and UAOP (as a package import) both consume these. Don't rename
fields; add new ones as optional, and bump schema_version when you do.
The published JSON Schema is docs/schema/flightmd-report-<version>.json
(scripts/export_schema.py), with the history in docs/schema/CHANGELOG.md.

@relation(LLR-RPT-001, LLR-RPT-002, LLR-RPT-003, LLR-RPT-004, LLR-RPT-005, scope=file)
@relation(LLR-RPT-006, LLR-RPT-007, LLR-RPT-008, LLR-RPT-009, LLR-RPT-010, scope=file)
"""

import math
import uuid
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class Severity(str, Enum):
    CRITICAL = "critical"
    WARNING  = "warning"
    INFO     = "info"
    GOOD     = "good"


class Category(str, Enum):
    OSCILLATION     = "oscillation"
    VIBRATION       = "vibration"
    EKF             = "ekf"
    BATTERY         = "battery"
    GPS             = "gps"
    PARAMETERS      = "parameters"
    MOTORS          = "motors"
    ASCENT_PROFILE  = "ascent_profile"
    SYSTEM          = "system"


class ParamRecommendation(BaseModel):
    param_name: str
    current_value: float
    suggested_value: float
    unit: Optional[str] = None
    change_direction: str        # "increase" | "decrease" | "set"
    reason: str                  # one line


class Finding(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    category: Category
    severity: Severity
    title: str
    technical_summary: str       # raw numbers, timestamps, axis labels
    plain_english: str           # 2-4 sentences, from the explanation templates
    recommendation: str          # 1-2 sentences, specific action
    confidence: float            # 0.0-1.0
    # Log-relative time of the problem. The ms pair is the original field,
    # the seconds pair (added in 1.6) is the same window as floats.
    timestamp_start_ms: Optional[int] = None
    timestamp_end_ms: Optional[int] = None
    t_start_s: Optional[float] = None
    t_end_s: Optional[float] = None
    chart_data: Optional[dict] = None    # serialisable data for frontend charts
    param_changes: list[ParamRecommendation] = []
    # 1.6: stable id of the check that fired (e.g. "gps.fix_lost"); the
    # explanation templates key on it, never on the title.
    kind: Optional[str] = None
    confidence_level: Optional[str] = None   # "high" | "medium" | "low"
    # 1.7: every parameter the recommendation touches, including the ones in
    # param_changes; tune-fly-verify matches applied changes on these
    params: list[str] = []

    @model_validator(mode="after")
    def _fill_derived(self):
        c = self.confidence
        self.confidence = min(1.0, max(0.0, c)) if math.isfinite(c) else 0.0
        if self.confidence_level is None:
            if self.confidence >= 0.75:
                self.confidence_level = "high"
            elif self.confidence >= 0.4:
                self.confidence_level = "medium"
            else:
                self.confidence_level = "low"
        if self.t_start_s is None and self.timestamp_start_ms is not None:
            self.t_start_s = self.timestamp_start_ms / 1000.0
        if self.t_end_s is None and self.timestamp_end_ms is not None:
            self.t_end_s = self.timestamp_end_ms / 1000.0
        names = list(self.params) + [p.param_name for p in self.param_changes]
        self.params = list(dict.fromkeys(n for n in names if n))
        return self


class VtolPhase(BaseModel):
    """One stretch of flight, seconds from the start of the log."""
    phase: str                           # "hover" | "to_forward" | "forward" | "to_hover"
    t_start_s: float
    t_end_s: float


class VtolTransition(BaseModel):
    """None = not available in this log."""
    direction: str                       # "to_forward" | "to_hover"
    outcome: str                         # "completed" | "aborted" | "failed" | "unfinished" (the log ends first)
    t_start_s: float
    duration_s: Optional[float] = None
    height_lost_m: Optional[float] = None        # start less the lowest point
    airspeed_start_ms: Optional[float] = None
    airspeed_reached_ms: Optional[float] = None  # highest, to_forward only


class VtolMotor(BaseModel):
    """A lift motor in steady hover, in percent of its output range."""
    motor: int                           # the autopilot's number, from 1
    output_median_pct: float
    output_peak_pct: float               # 99th percentile
    headroom_pct: float                  # 100 less the peak
    at_limit_s: float


class VtolFlight(BaseModel):
    """What the `vtol` analyser worked out, on VTOL logs only."""
    kind: Optional[str] = None           # "standard" | "tiltrotor" | "tailsitter"
    phases: list[VtolPhase] = []
    hover_s: float = 0.0
    forward_s: float = 0.0
    transition_s: float = 0.0
    transitions: list[VtolTransition] = []
    motors: list[VtolMotor] = []
    hover_current_a: Optional[float] = None
    hover_sag_per_cell_v: Optional[float] = None
    not_available: list[str] = []        # what this log can't tell, in plain words


class AnalyserResult(BaseModel):
    analyser: str
    display_name: str
    findings: list[Finding]
    health_score: float = 100.0  # 0–100, only meaningful when assessed
    skipped: bool = False
    skip_reason: Optional[str] = None
    processing_ms: int = 0
    # Headline numbers computed whether or not a Finding fired (oscillation
    # peak Hz, sag per cell, max HDOP...), so trends can show a metric
    # creeping up long before it crosses a threshold.
    key_metrics: dict[str, float] = {}
    # False = this module could not check anything, which is not the same
    # as a clean 100. A skipped module is never assessed.
    assessed: bool = True
    # 1.8: only on the `vtol` analyser's result
    vtol: Optional[VtolFlight] = None

    @model_validator(mode="after")
    def _skipped_is_unassessed(self):
        if self.skipped:
            self.assessed = False
        return self


class ScoreHold(BaseModel):
    """Why the overall score is lower than the average of the checks."""
    ceiling: float                       # the score can't be above this with that finding
    score_before: float                  # the average of the checks
    finding_id: str                      # the finding that holds it, in `findings`
    finding_kind: Optional[str] = None
    severity: Severity
    reason: str                          # the same in plain words


class FlightMDReport(BaseModel):
    report_id: str
    schema_version: str = "1.8"          # UAOP and AirBrief check this
    overall_score: float                 # 0 when nothing could be assessed
    score_label: str                     # Excellent/Good/Caution/Warning/Critical, or "Not assessed"
    letter_grade: str                    # A-F, "-" when not assessed
    executive_summary: str
    metadata: "FlightMetadata"           # forward ref resolved at bottom
    findings: list[Finding]              # all findings, most severe first
    param_change_sheet: list[ParamRecommendation]  # deduplicated across analysers
    analyser_results: list[AnalyserResult]
    processing_time_ms: int
    file_name: str
    file_size_bytes: int
    # share of the scoring weight that was actually assessed, 0.0-1.0
    assessed_fraction: Optional[float] = None
    # ISO-8601 UTC of when the report was built, e.g. "2026-10-27T09:12:33Z"
    generated_at: Optional[str] = None
    # 1.8: set when a warning or critical finding holds the score down
    score_hold: Optional[ScoreHold] = None


from flightmd_core.models.metadata import FlightMetadata  # noqa: E402
FlightMDReport.model_rebuild()
