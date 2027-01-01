"""
End to end on the checked-in sample logs: the real pyulog / DFReader / mavutil readers,
the real format detector and the whole pipeline. See tests/sample_logs/README.md for
what these files are (and aren't).
"""

import hashlib
import json
import os

import pytest

from flightmd_core.__main__ import main as cli_main
from flightmd_core.orchestrator import run_analysis
from flightmd_core.services.format_detector import detect_format

SAMPLE_DIR = os.path.join(os.path.dirname(__file__), "sample_logs")

FORMATS = {
    "ulg": "px4_ulog",
    "bin": "ardupilot_bin",
    "tlog": "mavlink_tlog",
}


def _sample_path(profile: str, ext: str) -> str:
    return os.path.join(SAMPLE_DIR, f"sample_{profile}.{ext}")


async def _analyse(path: str):
    return await run_analysis(ulog_path=path, file_name=os.path.basename(path), file_size=os.path.getsize(path))


# covers: HLR-INT-002, HLR-INT-012, HLR-INT-017, LLR-INT-039
@pytest.mark.parametrize("ext,expected_format", FORMATS.items())
def test_format_autodetection(ext, expected_format):
    path = _sample_path("clean", ext)
    assert os.path.exists(path), f"Sample log missing: {path} — run scripts/generate_sample_logs.py"
    assert detect_format(path) == expected_format


# covers: HLR-INT-012, HLR-INT-017, HLR-INT-019, LLR-INT-045, LLR-INT-055
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_clean_sample_has_no_findings(ext):
    report = await _analyse(_sample_path("clean", ext))
    assert report.overall_score == 100.0
    assert report.letter_grade == "A"
    assert report.findings == []


# covers: HLR-INT-019, HLR-INT-020, LLR-INT-055, LLR-INT-056
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_flawed_sample_trips_oscillation_and_gps_findings(ext):
    report = await _analyse(_sample_path("flawed", ext))
    assert report.overall_score < 100.0
    titles = " ".join(f.title for f in report.findings)
    assert "Oscillation" in titles
    assert "GPS" in titles


# covers: HLR-RPT-034, LLR-RPT-070
@pytest.mark.asyncio
async def test_published_sample_report_is_up_to_date():
    from flightmd_core.models.findings import FlightMDReport

    report = await _analyse(_sample_path("flawed", "bin"))
    version = FlightMDReport.model_fields["schema_version"].default
    path = os.path.join(os.path.dirname(__file__), "..", "docs", "schema", f"sample-report-{version}.json")
    with open(path, encoding="utf-8") as f:
        sample = json.load(f)
    hint = "run scripts/export_sample_report.py"
    assert sample["overall_score"] == pytest.approx(report.overall_score, abs=0.5), hint
    assert [f["kind"] for f in sample["findings"]] == [f.kind for f in report.findings], hint
    assert [r["analyser"] for r in sample["analyser_results"]] == [r.analyser for r in report.analyser_results], hint


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_flawed_sample_key_metrics_show_the_underlying_drift(ext):
    # key_metrics carry the raw numbers the cross-flight trends chart
    report = await _analyse(_sample_path("flawed", ext))
    oscillation = next(ar for ar in report.analyser_results if ar.analyser == "oscillation")
    assert oscillation.key_metrics["roll_peak_hz"] == pytest.approx(1.1, abs=0.3)

    gps = next(ar for ar in report.analyser_results if ar.analyser == "gps")
    assert gps.key_metrics["min_satellites"] <= 8


# covers: HLR-INT-016, LLR-INT-049, LLR-INT-051
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_gps_path_signal_quality_populated_across_formats(ext):
    report = await _analyse(_sample_path("flawed", ext))
    assert report.metadata.gps_path
    assert report.metadata.gps_path_hdop is not None
    assert len(report.metadata.gps_path_hdop) == len(report.metadata.gps_path)
    assert any(v is not None and v > 0 for v in report.metadata.gps_path_hdop)


# covers: HLR-INT-016, LLR-INT-052
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_flight_stats_populated_across_formats(ext):
    # .bin and .tlog have no vehicle_local_position; these come from the GPS track instead
    report = await _analyse(_sample_path("flawed", ext))
    md = report.metadata
    assert md.max_altitude_m is not None
    assert md.max_speed_ms is not None
    assert md.total_distance_m is not None
    assert 0 <= md.max_speed_ms < 100, "implausible speed, probably a duplicate-timestamp GPS row"
    assert md.max_altitude_m > 0
    assert md.total_distance_m > 0


# covers: HLR-INT-015, LLR-INT-047
@pytest.mark.asyncio
async def test_tlog_sample_is_armed_for_the_whole_log():
    report = await _analyse(_sample_path("clean", "tlog"))
    windows = report.metadata.armed_windows
    assert len(windows) == 1
    start, end = windows[0]
    assert start < 1.0
    assert end == pytest.approx(report.metadata.duration_seconds, abs=1.0)


# covers: HLR-INT-015, LLR-INT-047, LLR-INT-048
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", ["ulg", "bin"])
async def test_no_arming_info_is_reported(ext):
    report = await _analyse(_sample_path("clean", ext))
    assert report.metadata.armed_windows is None
    assert any("arming" in w for w in report.metadata.parse_warnings)


# covers: HLR-INT-018, LLR-INT-033, LLR-INT-054
@pytest.mark.asyncio
async def test_offline_mode_skips_weather_and_geocoding():
    report = await _analyse(_sample_path("clean", "ulg"))
    assert report.metadata.location_name is None
    assert "offline" in report.metadata.weather["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, data", [
    ("garbage.tlog", bytes(range(256)) * 40),
    ("notes.tlog", "﻿just some notes\n".encode("utf-16-be") * 200),
    ("empty.ulg", b""),
])
# covers: HLR-INT-002, HLR-INT-012, HLR-INT-017, LLR-INT-039, LLR-INT-045
async def test_unanalysable_files_fail_closed(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    with pytest.raises(ValueError):
        await _analyse(str(p))


# covers: HLR-INT-007, LLR-INT-041
@pytest.mark.asyncio
async def test_size_limit(monkeypatch):
    monkeypatch.setenv("FLIGHTMD_MAX_LOG_MB", "0.001")
    with pytest.raises(ValueError, match="limit"):
        await _analyse(_sample_path("clean", "ulg"))


# covers: HLR-INT-008, LLR-INT-036, LLR-INT-037
@pytest.mark.asyncio
async def test_parse_timeout(monkeypatch):
    # starting the worker process alone takes longer than this
    monkeypatch.setenv("FLIGHTMD_PARSE_TIMEOUT_S", "0.001")
    with pytest.raises(ValueError, match="took longer"):
        await _analyse(_sample_path("clean", "bin"))


# covers: HLR-INT-021, HLR-INT-023, LLR-INT-061, LLR-INT-069
def test_cli_writes_json(tmp_path, capsys):
    out = tmp_path / "report.json"
    assert cli_main([_sample_path("flawed", "ulg"), "--json", str(out)]) == 0

    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["file_name"] == "sample_flawed.ulg"
    assert "/100" in capsys.readouterr().out


# covers: HLR-INT-021, LLR-INT-061
def test_cli_rejects_garbage(tmp_path, capsys):
    p = tmp_path / "x.tlog"
    p.write_bytes(b"\xff\xfe" + b"hello" * 100)
    assert cli_main([str(p)]) == 1
    assert "error" in capsys.readouterr().err


# covers: HLR-INT-017, LLR-INT-034
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_source_format_and_log_hash(ext):
    path = _sample_path("flawed", ext)
    report = await _analyse(path)
    with open(path, "rb") as f:
        assert report.metadata.log_sha256 == hashlib.sha256(f.read()).hexdigest()
    assert report.metadata.source_format == FORMATS[ext]


# covers: HLR-INT-016, LLR-INT-051
@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS.keys())
async def test_gps_path_times_line_up_with_the_path(ext):
    md = (await _analyse(_sample_path("flawed", ext))).metadata
    assert len(md.gps_path_t_s) == len(md.gps_path)
    assert md.gps_path_t_s == sorted(md.gps_path_t_s)
    assert 0 <= md.gps_path_t_s[0] and md.gps_path_t_s[-1] <= md.duration_seconds + 1


# covers: HLR-INT-008, HLR-INT-014, LLR-INT-036, LLR-INT-040, LLR-INT-042, LLR-INT-043
@pytest.mark.asyncio
async def test_progress_reports_eta_and_only_goes_up():
    calls = []

    async def on_progress(pct, msg, eta_s=None):
        calls.append((pct, msg, eta_s))

    path = _sample_path("clean", "bin")
    await run_analysis(ulog_path=path, file_name="x.bin", file_size=os.path.getsize(path),
                       progress_callback=on_progress)

    pcts = [c[0] for c in calls]
    assert pcts == sorted(pcts)
    assert pcts[-1] == 100
    assert calls[0][2] > 0  # size-based first guess
    assert calls[-1][2] == 0
    assert all(c[2] is None or c[2] >= 0 for c in calls)


# covers: HLR-INT-014, LLR-INT-042
@pytest.mark.asyncio
async def test_sync_progress_callback_works():
    calls = []
    path = _sample_path("clean", "ulg")
    await run_analysis(ulog_path=path, file_name="x.ulg", file_size=os.path.getsize(path),
                       progress_callback=lambda pct, msg, eta_s=None: calls.append(pct))
    assert calls[-1] == 100


# covers: HLR-INT-008, HLR-INT-014, LLR-INT-035, LLR-INT-037
@pytest.mark.asyncio
async def test_in_process_parse_reports_progress(monkeypatch):
    from flightmd_core.services import ardupilot_parser

    # no child process, and a report every few messages so the small sample says something
    monkeypatch.setenv("FLIGHTMD_PARSE_TIMEOUT_S", "0")
    monkeypatch.setattr(ardupilot_parser, "PROGRESS_EVERY", 50)
    msgs = []

    async def on_progress(pct, msg, eta_s=None):
        msgs.append(msg)

    path = _sample_path("flawed", "bin")
    await run_analysis(ulog_path=path, file_name="x.bin", file_size=os.path.getsize(path),
                       progress_callback=on_progress)
    assert any(m.startswith("Parsing flight log… ") and m.endswith("%") for m in msgs)


# covers: HLR-INT-009, HLR-INT-011, HLR-INT-017, LLR-INT-044
@pytest.mark.asyncio
async def test_second_run_uses_the_topic_cache(tmp_path, monkeypatch):
    from flightmd_core import orchestrator

    monkeypatch.setenv("FLIGHTMD_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FLIGHTMD_CACHE", "1")
    path = _sample_path("flawed", "tlog")
    first = await _analyse(path)
    assert list((tmp_path / "cache").iterdir())

    def no_parse(*a, **k):
        raise AssertionError("parsed again")
    monkeypatch.setattr(orchestrator, "_parse_with_limit", no_parse)
    second = await _analyse(path)

    assert second.overall_score == first.overall_score
    assert [f.title for f in second.findings] == [f.title for f in first.findings]
    assert second.metadata.source_format == "mavlink_tlog"
    # the cached copy is the parse only, so nothing gets added twice
    assert second.metadata.parse_warnings == first.metadata.parse_warnings


# covers: HLR-INT-021, HLR-RPT-033, LLR-INT-059, LLR-INT-063, LLR-INT-064
def test_cli_analyse_writes_every_export(tmp_path, capsys):
    out = {ext: tmp_path / f"r.{ext}" for ext in ("json", "gpx", "kml")}
    rc = cli_main(["analyse", _sample_path("flawed", "bin"), "--json", str(out["json"]),
                   "--gpx", str(out["gpx"]), "--kml", str(out["kml"]), "--offline"])
    assert rc == 0
    assert json.loads(out["json"].read_text(encoding="utf-8"))["metadata"]["source_format"] == "ardupilot_bin"
    assert b"<trkpt" in out["gpx"].read_bytes()
    assert b"<LineString>" in out["kml"].read_bytes()
    assert not list(tmp_path.glob("*.part"))
    # the console says why the score is held, the summary in the report doesn't
    report = json.loads(out["json"].read_text(encoding="utf-8"))
    printed = capsys.readouterr().out
    assert printed.count(report["score_hold"]["reason"]) == 1
    assert "held" not in report["executive_summary"]
    assert f"[WARNING] {report['findings'][0]['title']}" in printed


# covers: HLR-INT-021, LLR-INT-063
def test_cli_pdf_without_weasyprint(tmp_path, monkeypatch, capsys):
    from flightmd_core.exporters import pdf

    def missing(report):
        raise RuntimeError(pdf.INSTALL_HINT)
    monkeypatch.setattr(pdf, "render_report_pdf", missing)

    out = tmp_path / "r.json"
    rc = cli_main(["analyse", _sample_path("clean", "ulg"), "--json", str(out), "--pdf", str(tmp_path / "r.pdf")])
    assert rc == 3
    assert out.exists()
    assert not (tmp_path / "r.pdf").exists()
    assert "pip install" in capsys.readouterr().err


# covers: HLR-INT-021, HLR-INT-023, LLR-INT-065, LLR-INT-066, LLR-INT-068, LLR-INT-069
def test_cli_compare(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    assert cli_main(["analyse", _sample_path("flawed", "ulg"), "--json", str(a)]) == 0
    assert cli_main(["analyse", _sample_path("clean", "ulg"), "--json", str(b)]) == 0
    capsys.readouterr()

    assert cli_main(["compare", str(a), str(b)]) == 0
    out = capsys.readouterr().out
    assert "score" in out
    assert "resolved:" in out
    assert "note:" not in out


# covers: HLR-INT-023, LLR-INT-073
@pytest.mark.parametrize("before, after, noted", [
    ("1.7", "1.8", True), ("1.8", "1.7", True), (None, "1.8", True), ("1.7", "1.10", True),
    ("1.8", "1.10", False), ("1.6", "1.7", False), (None, "1.7", False),
])
def test_cli_compare_across_the_new_scoring(tmp_path, capsys, before, after, noted):
    paths = []
    for name, version in (("a", before), ("b", after)):
        report = {"file_name": f"{name}.ulg", "overall_score": 91.0, "schema_version": version}
        if version is None:
            del report["schema_version"]   # from before reports had one
        paths.append(tmp_path / f"{name}.json")
        paths[-1].write_text(json.dumps(report), encoding="utf-8")
    assert cli_main(["compare", *map(str, paths)]) == 0
    assert capsys.readouterr().out.count("findings could hold the overall score down") == noted


# covers: HLR-INT-023, LLR-INT-068
def test_cli_compare_unreadable_file(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cli_main(["compare", str(bad), str(bad)]) == 2
    assert "can't read" in capsys.readouterr().err
