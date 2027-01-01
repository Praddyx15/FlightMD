"""
The published JSON Schema (docs/schema/) must match the report model, and
every schema version must be in the changelog.
"""

import json
from pathlib import Path

from flightmd_core.models.findings import FlightMDReport, VtolFlight

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "docs" / "schema"
VERSION = FlightMDReport.model_fields["schema_version"].default


def normalise(node):
    # pydantic >= 2.11 writes additionalProperties: true for a bare dict,
    # 2.10 leaves it out; both mean "any keys"
    if isinstance(node, dict):
        return {k: normalise(v) for k, v in node.items()
                if not (k == "additionalProperties" and v is True)}
    if isinstance(node, list):
        return [normalise(v) for v in node]
    return node


# covers: HLR-RPT-001, HLR-RPT-002, HLR-RPT-003, HLR-RPT-012, HLR-RPT-031, LLR-RPT-001, LLR-RPT-002, LLR-RPT-003, LLR-RPT-008, LLR-RPT-011, HLR-RPT-014
def test_published_schema_matches_the_model():
    path = SCHEMA_DIR / f"flightmd-report-{VERSION}.json"
    assert path.exists(), f"run scripts/export_schema.py to publish schema {VERSION}"
    published = json.loads(path.read_text(encoding="utf-8"))
    assert normalise(published) == normalise(FlightMDReport.model_json_schema())


def test_changelog_lists_the_current_version():
    assert f"## {VERSION}" in (SCHEMA_DIR / "CHANGELOG.md").read_text(encoding="utf-8")


# covers: HLR-RPT-002, HLR-RPT-031, LLR-RPT-003
def test_finding_params_is_in_the_schema():
    finding = json.loads((SCHEMA_DIR / f"flightmd-report-{VERSION}.json").read_text(encoding="utf-8"))
    props = finding["$defs"]["Finding"]["properties"]
    assert props["params"] == {"default": [], "items": {"type": "string"}, "title": "Params", "type": "array"}


# covers: HLR-RPT-001, LLR-RPT-011, HLR-RPT-015
def test_a_1_6_report_still_loads():
    old = {
        "report_id": "r1", "schema_version": "1.6", "overall_score": 80.0, "score_label": "Good",
        "letter_grade": "B", "executive_summary": "s", "metadata": {"duration_seconds": 60.0},
        "findings": [{
            "category": "oscillation", "severity": "warning", "title": "t",
            "technical_summary": "x", "plain_english": "x", "recommendation": "x", "confidence": 0.8,
            "param_changes": [{"param_name": "MC_ROLLRATE_P", "current_value": 0.2,
                               "suggested_value": 0.17, "change_direction": "decrease", "reason": "r"}],
        }],
        "param_change_sheet": [], "analyser_results": [], "processing_time_ms": 1,
        "file_name": "f.ulg", "file_size_bytes": 1,
    }
    report = FlightMDReport.model_validate(old)
    assert report.schema_version == "1.6"
    assert report.generated_at is None
    assert report.findings[0].params == ["MC_ROLLRATE_P"]


# covers: HLR-RPT-001, HLR-RPT-015
def test_a_1_7_report_still_loads_without_the_new_fields():
    """Same report, less everything 1.8 added."""
    old = json.loads((SCHEMA_DIR / "sample-report-1.8.json").read_text(encoding="utf-8"))
    old["schema_version"] = "1.7"
    del old["score_hold"]
    for field in ("autopilot", "vehicle_frame", "vtol_kind"):
        del old["metadata"][field]
    for result in old["analyser_results"]:
        del result["vtol"]
    report = FlightMDReport.model_validate(old)
    assert report.schema_version == "1.7"
    assert report.score_hold is None and report.metadata.vehicle_frame is None
    assert all(r.vtol is None for r in report.analyser_results)


# covers: HLR-RPT-034, LLR-RPT-070
def test_sample_report_has_exactly_the_fields_of_the_schema():
    path = SCHEMA_DIR / f"sample-report-{VERSION}.json"
    assert path.exists(), f"run scripts/export_sample_report.py to publish a sample of {VERSION}"
    sample = json.loads(path.read_text(encoding="utf-8"))
    report = FlightMDReport.model_validate(sample)
    assert report.schema_version == VERSION
    assert report.model_dump(mode="json") == sample
    assert report.findings and report.score_hold and report.param_change_sheet
    assert path.stat().st_size < 50_000


# covers: HLR-ANL-029, LLR-ANL-122
def test_vtol_numbers_may_be_missing_in_the_schema():
    defs = json.loads((SCHEMA_DIR / f"flightmd-report-{VERSION}.json").read_text(encoding="utf-8"))["$defs"]
    assert set(defs["VtolFlight"]["properties"]) == set(VtolFlight.model_fields)
    for field in ("duration_s", "height_lost_m", "airspeed_reached_ms"):
        assert {"type": "null"} in defs["VtolTransition"]["properties"][field]["anyOf"]
