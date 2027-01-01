"""
Flight summaries: the part of a report that trends, maintenance hours, the
airframe record and change verification read. Most of a report is chart data,
so a year of flights can be listed without opening one.

Rows live in `report_summaries`, written with the report. They are a cache:
the report is the truth, and a row that is missing or has an older
SUMMARY_VERSION is built again from it. Who may see a flight, and whether it
still exists, is always decided on the `reports` row.
"""

import json
from dataclasses import dataclass
from functools import cached_property
from typing import Optional

from flightmd_core.models.findings import FlightMDReport

# Bump when build() changes, or when the report model starts reading old reports
# differently; every row is then rebuilt.
SUMMARY_VERSION = 2

CURRENT_SCHEMA = FlightMDReport.model_fields["schema_version"].default

COLUMNS = ("version", "body_schema", "report_schema", "file_name", "duration_s", "overall_score", "letter_grade",
           "modules_json", "findings_json")


@dataclass
class FlightSummary:
    report_id: str
    created_at: float
    report_schema: Optional[str]  # the version the report was written with, None if it doesn't say
    file_name: str
    duration_s: float
    overall_score: float
    letter_grade: str
    modules_json: str
    findings_json: str

    @cached_property
    def modules(self) -> list[dict]:
        """[{name, score, metrics, finding_ids}] in report order, score None when not assessed."""
        return json.loads(self.modules_json)

    @cached_property
    def findings(self) -> list[dict]:
        """[{id, kind, title, category, params}] in report order."""
        return json.loads(self.findings_json)


def build(body: Optional[str]) -> dict:
    """The summary columns for a stored report text. Raises ValueError if it can't be read.

    @relation(LLR-API-117, scope=function)"""
    if not body:
        raise ValueError("no report body")
    report = FlightMDReport.model_validate_json(body)
    modules = [
        {
            "name": ar.analyser,
            # a skipped or unassessed module has no score; 100 would plot as "perfect"
            "score": None if ar.skipped or not ar.assessed else ar.health_score,
            "metrics": ar.key_metrics,
            "finding_ids": [f.id for f in ar.findings],
        }
        for ar in report.analyser_results
    ]
    findings = [
        {"id": f.id, "kind": f.kind, "title": f.title, "category": f.category.value, "params": f.params}
        for f in report.findings
    ]
    # older reports get defaults filled in by the model, so their text can't go out as it is
    plain = report.schema_version == CURRENT_SCHEMA and report.model_dump_json() == body
    return {
        "version": SUMMARY_VERSION,
        "body_schema": CURRENT_SCHEMA if plain else None,
        "report_schema": report.schema_version if "schema_version" in report.model_fields_set else None,
        "file_name": report.file_name,
        "duration_s": report.metadata.duration_seconds,
        "overall_score": report.overall_score,
        "letter_grade": report.letter_grade,
        "modules_json": json.dumps(modules, separators=(",", ":")),
        "findings_json": json.dumps(findings, separators=(",", ":")),
    }


def unreadable() -> dict:
    """A row that says "looked at, can't be read", so the report isn't opened on every request.

    @relation(LLR-API-117, scope=function)"""
    return {**dict.fromkeys(COLUMNS), "version": SUMMARY_VERSION}
