"""
Writes docs/schema/sample-report-<schema_version>.json: a real report, for
other programs to test their reader against. It is the analysis of
tests/sample_logs/sample_flawed.bin, with the chart arrays thinned out (they
are most of a report's size) and the values that change from run to run (ids,
clock) fixed, so a new file differs only where the analysis does.

    python scripts/export_sample_report.py

@relation(LLR-RPT-070, scope=file)
"""

import asyncio
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from flightmd_core.orchestrator import run_analysis  # noqa: E402

LOG = os.path.join(ROOT, "tests", "sample_logs", "sample_flawed.bin")
MAX_POINTS = 12


def thin(node):
    """Every list longer than MAX_POINTS down to it, with one stride per length,
    so series that belong together stay the same length."""
    if isinstance(node, dict):
        return {k: thin(v) for k, v in node.items()}
    if isinstance(node, list):
        step = -(-len(node) // MAX_POINTS) or 1
        return [thin(v) for v in node[::step]]
    return node


def settle(report: dict) -> dict:
    """Fixed ids and times, and thinned charts and path."""
    ids = {f["id"]: f"sample-{n}" for n, f in enumerate(report["findings"], 1)}
    for r in report["analyser_results"]:
        r["processing_ms"] = 0
    for f in [f for r in report["analyser_results"] for f in r["findings"]] + report["findings"]:
        f["id"] = ids.get(f["id"], f["id"])
        f["chart_data"] = thin(f["chart_data"])
    if report["score_hold"]:
        report["score_hold"]["finding_id"] = ids[report["score_hold"]["finding_id"]]
    meta = report["metadata"]
    for k in meta:
        if k.startswith("gps_path"):
            meta[k] = thin(meta[k])
    return {**report, "report_id": "sample", "generated_at": "2027-01-01T00:00:00+00:00", "processing_time_ms": 0}


def main():
    os.environ["FLIGHTMD_OFFLINE"] = "1"
    report = asyncio.run(run_analysis(
        ulog_path=LOG, file_name=os.path.basename(LOG), file_size=os.path.getsize(LOG)))
    out = settle(report.model_dump(mode="json"))
    path = os.path.join(ROOT, "docs", "schema", f"sample-report-{report.schema_version}.json")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
        f.write("\n")
    print(path, os.path.getsize(path), "bytes")


# the parser child imports this file again on Windows
if __name__ == "__main__":
    main()
