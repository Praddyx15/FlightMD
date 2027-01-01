"""
Tests for the PDF templates in flightmd_core/exporters, rendered directly
(bypassing WeasyPrint's HTML->PDF conversion, which needs system Pango/
Cairo libraries not installed in every dev environment) to verify the
template itself is valid and produces the expected content with no
leftover unescaped {{ }} / {% %} syntax.
"""

import os
import sys
from html import unescape
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.airframe_store import AirframeConfig, MaintenanceEntry
from flightmd_core.exporters import pdf
from flightmd_core.models.findings import AnalyserResult, FlightMDReport, VtolFlight, VtolMotor, VtolTransition
from flightmd_core.models.metadata import FlightMetadata


def render_airframe_record(config, flights, total_hours=10.0, hours_since=5.0, due=False):
    return pdf.render_airframe_record_html(
        airframe_label=config.airframe_label,
        flights=flights,
        config=config,
        total_flight_hours=total_hours,
        hours_since_maintenance=hours_since,
        maintenance_due=due,
    )


class TestAirframeRecordTemplate:
    # covers: HLR-RPT-019, LLR-RPT-065
    def test_renders_without_leftover_template_syntax(self):
        config = AirframeConfig(
            airframe_label="Quad-1",
            checklist_items=["Check props", "Check GPS lock"],
            maintenance_log=[MaintenanceEntry(date="2026-06-01", maintenance_type="Prop swap", notes="All 4")],
            maintenance_interval_hours=20.0,
        )
        flights = [
            {"date": "2026-07-01", "file_name": "flight1.ulg", "duration_minutes": 12.0,
             "overall_score": 92, "letter_grade": "A"},
        ]
        html = render_airframe_record(config, flights)

        assert "{{" not in html
        assert "{%" not in html
        assert "Quad-1" in html
        assert "flight1.ulg" in html
        assert "Prop swap" in html
        assert "Check props" in html

    # covers: HLR-RPT-019, LLR-RPT-065
    def test_empty_airframe_shows_placeholder_text(self):
        config = AirframeConfig(airframe_label="Empty-Drone")
        html = render_airframe_record(config, flights=[])

        assert "No flights logged" in html
        assert "No maintenance entries logged" in html

    # covers: HLR-RPT-019, LLR-RPT-065
    def test_maintenance_due_flag_reflected_in_output(self):
        config = AirframeConfig(airframe_label="Quad-1", maintenance_interval_hours=10.0)
        html = render_airframe_record(config, flights=[], hours_since=15.0, due=True)
        assert "Maintenance Due" in html

    # covers: HLR-RPT-019, LLR-RPT-065
    def test_disclaimer_present_not_a_certification(self):
        """This must never be framed as a compliance certification —
        it's the operator's own recordkeeping export."""
        config = AirframeConfig(airframe_label="Quad-1")
        html = render_airframe_record(config, flights=[])
        assert "not a regulatory certification" in html


def make_report(**kw):
    fields = dict(
        report_id="r1", overall_score=85.0, score_label="Good", letter_grade="B",
        executive_summary="Summary", metadata=FlightMetadata(duration_seconds=60.0),
        findings=[], param_change_sheet=[], analyser_results=[],
        processing_time_ms=10, file_name="f.ulg", file_size_bytes=100,
    )
    fields.update(kw)
    return FlightMDReport(**fields)


class TestReportTemplate:
    # covers: HLR-RPT-018, HLR-RPT-020, LLR-RPT-061, LLR-RPT-063
    def test_report_html_renders_from_the_package(self):
        report = FlightMDReport(
            report_id="r1", overall_score=85.0, score_label="Good", letter_grade="B",
            executive_summary="Summary <b>escaped</b>", metadata=FlightMetadata(duration_seconds=60.0),
            findings=[], param_change_sheet=[], analyser_results=[],
            processing_time_ms=10, file_name="f.ulg", file_size_bytes=100,
        )
        html = pdf.render_report_html(report)
        assert "{{" not in html
        assert "<b>escaped</b>" not in html

    # covers: HLR-RPT-018, HLR-RPT-033, LLR-RPT-064
    def test_held_score_is_explained_once(self):
        sample = Path(__file__).parent.parent / "docs" / "schema" / "sample-report-1.8.json"
        report = FlightMDReport.model_validate_json(sample.read_text(encoding="utf-8"))
        html = unescape(pdf.render_report_html(report))
        assert html.count(report.score_hold.reason) == 1
        assert html.count("score is held") == 1
        # a report from before 1.8 has nothing to say here
        assert "score is held" not in pdf.render_report_html(make_report())

    # covers: HLR-RPT-018, LLR-RPT-064
    def test_nothing_assessed_is_not_printed_as_clean(self):
        """PR-004: a log no module could assess printed the green all-clear line and 100/100."""
        report = make_report(
            overall_score=0.0, score_label="Not assessed", letter_grade="-", assessed_fraction=0.0,
            analyser_results=[AnalyserResult(analyser="gps", display_name="GPS", findings=[], assessed=False)],
        )
        html = pdf.render_report_html(report)
        assert "No significant issues" not in html
        assert "not a clean result" in html
        assert "100/100" not in html
        assert "Not assessed" in html
        assert "✓ Ran" not in html

    # covers: HLR-RPT-018, LLR-RPT-069
    def test_vtol_section(self):
        vtol = VtolFlight(
            kind="tiltrotor", hover_s=68.0, forward_s=800.0, transition_s=9.0, hover_current_a=21.8,
            transitions=[VtolTransition(direction="to_forward", outcome="completed", t_start_s=20.0, duration_s=8.8)],
            motors=[VtolMotor(motor=1, output_median_pct=52.0, output_peak_pct=69.0, headroom_pct=31.0, at_limit_s=0.0)],
            not_available=["Airspeed in transitions: no airspeed sensor data in this log."])
        html = pdf.render_report_html(make_report(analyser_results=[
            AnalyserResult(analyser="vtol", display_name="VTOL Flight Phases", findings=[], vtol=vtol)]))
        assert "To forward flight" in html and "8.8 s" in html and "31.0%" in html
        assert "None" not in html
        assert "no airspeed sensor data" in html
        assert "VTOL Flight Phases</h2>" not in pdf.render_report_html(make_report())

    # covers: HLR-RPT-018, LLR-RPT-064
    def test_partly_assessed_report_says_how_much_was_checked(self):
        report = make_report(
            assessed_fraction=0.35, metadata=FlightMetadata(duration_seconds=60.0, parse_warnings=["no GPS topic"]),
            analyser_results=[
                AnalyserResult(analyser="ekf", display_name="EKF", findings=[], health_score=90.0),
                AnalyserResult(analyser="gps", display_name="GPS", findings=[], assessed=False),
            ],
        )
        html = pdf.render_report_html(report)
        assert "modules that could assess this log (35% of the scoring weight)" in html
        assert "Grade B" in html
        assert "no GPS topic" in html
        assert html.count("/100") == 1   # the one assessed module

    # covers: LLR-RPT-062
    def test_page_furniture_names_no_person_and_no_marking(self):
        """PR-018: the repository is public; the PDF said CONFIDENTIAL and carried a personal name."""
        assert "CONFIDENTIAL" not in pdf.BASE_CSS
        assert 'content: "FlightMD · Page " counter(page)' in pdf.BASE_CSS

    # covers: HLR-RPT-018, HLR-RPT-020, LLR-RPT-061
    def test_templates_ship_inside_the_package(self):
        for name in ("report.html", "airframe_record.html"):
            assert os.path.isfile(os.path.join(pdf.TEMPLATE_DIR, name))


class TestMissingWeasyPrint:
    def test_render_says_what_to_install(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "weasyprint", None)
        with pytest.raises(RuntimeError, match=r"flightmd-core\[pdf\]"):
            pdf._write_pdf("<p>x</p>")
