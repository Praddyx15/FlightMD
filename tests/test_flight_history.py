"""
Flight summaries: every route that lists an airframe's flights answers exactly
what it did when it opened each report, without opening one. Also the paging of
/trends, the life of a summary row, and GET /report as stored with its ETag.
"""

import json
import random
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from api import db, summaries
from api.airframe_store import MaintenanceEntry, airframe_store
from api.param_changes import param_change_store, refresh_pending, with_verification
from api.storage import JobStatus, job_store
from flightmd_core.models.findings import (
    AnalyserResult, Category, Finding, FlightMDReport, ParamRecommendation, Severity, VtolFlight, VtolMotor, VtolPhase,
    VtolTransition,
)
from flightmd_core.models.metadata import FlightMetadata

LABEL = "Quad-1"
SAMPLE = Path(__file__).resolve().parent.parent / "docs" / "schema" / "sample-report-1.8.json"
PARAMS = ["MC_ROLLRATE_P", "MC_ROLLRATE_D", "MC_PITCHRATE_P", "EKF2_GPS_CHECK"]


def make_report(report_id, rng=None, findings=(), modules=(), **kwargs):
    rng = rng or random.Random(report_id)
    return FlightMDReport(**{
        "report_id": report_id, "overall_score": rng.uniform(0, 100), "score_label": "Good", "letter_grade": "B",
        "executive_summary": "s", "metadata": FlightMetadata(duration_seconds=rng.uniform(5, 3000)),
        "findings": list(findings), "param_change_sheet": [], "analyser_results": list(modules),
        "processing_time_ms": 1, "file_name": f"{report_id} é.ulg", "file_size_bytes": 1, **kwargs,
    })


def varied_report(report_id, rng):
    modules, findings = [], []
    for category in rng.sample(list(Category), rng.randint(0, 6)):
        own = []
        for _ in range(rng.choice([0, 0, 1, 2])):
            name = rng.choice(PARAMS)
            own.append(Finding(
                category=category, severity=rng.choice(list(Severity)), title=f"{category.value} at {rng.random():.1f} Hz",
                technical_summary="", plain_english="", recommendation="", confidence=rng.random(),
                kind=rng.choice([None, f"{category.value}.a", f"{category.value}.b"]),
                params=rng.choice([[], [name], [name.lower()]]),
                param_changes=rng.choice([[], [ParamRecommendation(
                    param_name=rng.choice(PARAMS), current_value=1, suggested_value=2, change_direction="set", reason="")]]),
                chart_data={"x": [rng.random() for _ in range(20)]},
            ))
        findings += own
        modules.append(AnalyserResult(
            analyser=category.value, display_name=category.value, findings=own, health_score=rng.uniform(0, 100),
            skipped=rng.random() < 0.2, assessed=rng.random() < 0.8,
            key_metrics={f"m{i}": rng.choice([0.0, -1.5, 1e-9, rng.random()]) for i in range(rng.randint(0, 4))},
        ))
    return make_report(report_id, rng, findings, modules, letter_grade=rng.choice("ABCDF-"))


def add_flight(database, report, label=LABEL, created_at=None, sha=None, body=None):
    job_store.create(report.report_id, airframe_label=label, log_sha256=sha)
    job_store.complete(report.report_id, report)
    if created_at is not None:
        database.execute("UPDATE reports SET created_at = ? WHERE report_id = ?", (created_at, report.report_id))
    if body is not None:
        database.execute("UPDATE reports SET report_json = ? WHERE report_id = ?", (body, report.report_id))
        database.execute("DELETE FROM report_summaries WHERE report_id = ?", (report.report_id,))


def old_style(report):
    """The report as an earlier release stored it: no params, kind, assessed or confidence_level."""
    data = json.loads(report.model_dump_json())
    data["schema_version"] = "1.4"
    for f in data["findings"] + [f for ar in data["analyser_results"] for f in ar["findings"]]:
        for key in ("params", "kind", "confidence_level", "t_start_s", "t_end_s"):
            del f[key]
    for ar in data["analyser_results"]:
        del ar["assessed"]
    return json.dumps(data)


@pytest.fixture
def database(tmp_path, monkeypatch):
    d = db.Database(str(tmp_path / "data"))
    monkeypatch.setattr(db, "_db", d)
    yield d
    d.close()


@pytest_asyncio.fixture
async def client(database):
    from api.main import app
    from api.security import limiter
    limiter.reset()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
def auth(database):
    return {"X-Airframe-Token": airframe_store.authorise(LABEL, None, claim=True)}


@pytest.fixture
def parsed(monkeypatch):
    """Ids of the reports opened through the model since the last clear()."""
    seen = []
    original = FlightMDReport.model_validate_json

    def counting(body, *args, **kwargs):
        report = original(body, *args, **kwargs)
        seen.append(report.report_id)
        return report

    monkeypatch.setattr(FlightMDReport, "model_validate_json", counting)
    job_store._parsed.clear()
    return seen


# What the routes answered when they read whole reports, kept here to compare with.

def flights_from_reports(database, label=LABEL):
    seen, out = set(), []
    for r in database.query("SELECT * FROM reports WHERE airframe_label = ? AND status = 'complete'"
                            " ORDER BY created_at, report_id", (label,)):
        if r["log_sha256"]:
            if r["log_sha256"] in seen:
                continue
            seen.add(r["log_sha256"])
        try:
            out.append((r["created_at"], FlightMDReport.model_validate_json(r["report_json"] or "")))
        except ValueError:
            pass
    return out


def score(ar):
    return None if ar.skipped or not ar.assessed else ar.health_score


def expected_trends(flights):
    return {"airframe_label": LABEL, "flight_count": len(flights), "flights": [
        {
            "report_id": r.report_id, "file_name": r.file_name, "created_at": created_at,
            "schema_version": r.schema_version, "overall_score": r.overall_score, "letter_grade": r.letter_grade,
            "module_scores": {ar.analyser: score(ar) for ar in r.analyser_results},
            "key_metrics": {f"{ar.analyser}.{k}": v for ar in r.analyser_results for k, v in ar.key_metrics.items()},
        } for created_at, r in flights
    ]}


def expected_hours(flights, since):
    total = sum(r.metadata.duration_seconds for _, r in flights) / 3600.0
    return total, sum(r.metadata.duration_seconds for t, r in flights if t >= since) / 3600.0


def expected_verify(flights, change):
    empty = {"status": "pending", "next_report_id": None, "findings_resolved": [], "findings_new": [], "metric_deltas": {}}
    before = {r.report_id: r for _, r in flights}.get(change["report_id"])
    if before is None:
        return empty
    after = next((r for t, r in flights if t > change["created_at"] and r.report_id != before.report_id), None)
    if after is None:
        return empty
    changed = {c["name"].upper() for c in change["changes"]}

    def relevant(r):
        return [f for f in r.findings if {n.upper() for n in f.params} & changed]

    def keys(r):
        return {f.kind or f.title for f in r.findings}

    resolved = list(dict.fromkeys(f.title for f in relevant(before) if (f.kind or f.title) not in keys(after)))
    new = list(dict.fromkeys(f.title for f in relevant(after) if (f.kind or f.title) not in keys(before)))
    touched = relevant(before) + relevant(after)
    ids, categories = {f.id for f in touched}, {f.category.value for f in touched}
    modules = {ar.analyser for r in (before, after) for ar in r.analyser_results
               if ar.analyser in categories or any(f.id in ids for f in ar.findings)}
    a = {ar.analyser: score(ar) for ar in before.analyser_results}
    b = {ar.analyser: score(ar) for ar in after.analyser_results}
    deltas = {f"module.{m}": round(b[m] - a[m], 2) for m in sorted(modules)
              if a.get(m) is not None and b.get(m) is not None}
    overall = round(after.overall_score - before.overall_score, 2)
    moves = list(deltas.values()) or [overall]
    up = bool(resolved) or any(d >= 2.0 for d in moves)
    down = bool(new) or any(d <= -2.0 for d in moves)
    return {
        "status": "mixed" if up and down else "improved" if up else "worse" if down else "unchanged",
        "next_report_id": after.report_id, "findings_resolved": resolved, "findings_new": new,
        "metric_deltas": {"overall_score": overall, **deltas},
    }


@pytest.fixture
def varied(database, auth):
    """About 60 rows of one airframe: old and broken reports, repeated logs, equal upload times."""
    rng = random.Random(7)
    start = time.time() - 60 * 86400
    for i in range(50):
        rid = f"flight-{rng.randrange(10**6):06d}-{i}"
        report = varied_report(rid, rng)
        body = old_style(report) if i % 7 == 3 else None
        # every fifth shares its upload time with the one before; some logs come twice
        add_flight(database, report, created_at=start + (i - (i % 5 == 4)) * 86400,
                   sha=rng.choice([None, "", f"{i:064d}", f"{i // 2:064d}"]), body=body)
    for i, body in enumerate(("{broken", None, "")):
        add_flight(database, make_report(f"bad-{i}"), created_at=start + (10 + i) * 86400, sha=f"{20 + i:064d}")
        database.execute("UPDATE reports SET report_json = ? WHERE report_id = ?", (body, f"bad-{i}"))
        database.execute("DELETE FROM report_summaries WHERE report_id = ?", (f"bad-{i}",))
    nan = make_report("bad-nan", modules=[
        AnalyserResult(analyser="gps", display_name="", findings=[], key_metrics={"hdop": float("nan")})])
    add_flight(database, nan, created_at=start + 15 * 86400)
    add_flight(database, varied_report("elsewhere", rng), label="Quad-2")
    add_flight(database, varied_report("untagged", rng), label=None)
    job_store.create("running", airframe_label=LABEL)
    job_store.create("failed", airframe_label=LABEL)
    job_store.fail("failed", "no")

    ids = [r["report_id"] for r in database.query(
        "SELECT report_id FROM reports WHERE airframe_label = ? ORDER BY report_id", (LABEL,))]
    for i in range(40):
        ch = param_change_store.add(LABEL, rng.choice(ids), [
            {"name": n, "from_value": 1.0, "to_value": 2.0} for n in rng.sample(PARAMS, rng.randint(1, 3))], "user")
        database.execute("UPDATE param_changes SET created_at = ? WHERE id = ?",
                         (start + rng.uniform(-1, 55) * 86400, ch["id"]))
    airframe_store.update_settings(LABEL, maintenance_interval_hours=5)
    since = datetime.fromtimestamp(start + 20 * 86400, tz=timezone.utc).date().isoformat()
    airframe_store.add_maintenance_entry(LABEL, MaintenanceEntry(date=since, maintenance_type="props"))
    return since


def as_written(database):
    pass


def as_upgraded(database):
    database.execute("DELETE FROM report_summaries")


def from_an_older_version(database):
    database.execute("UPDATE report_summaries SET version = 0, overall_score = -1, modules_json = '[]', body_schema = NULL,"
                     " report_schema = NULL")


def after_the_fill(database):
    as_upgraded(database)
    last = ""
    while last is not None:
        last = job_store.fill_summaries(last, batch=7)


class TestSameAnswers:
    # covers: HLR-API-018, HLR-API-019, HLR-API-020, HLR-API-021, LLR-API-035, LLR-API-067, LLR-API-090
    # covers: LLR-API-095, LLR-API-117, LLR-API-118, LLR-API-120
    @pytest.mark.asyncio
    @pytest.mark.parametrize("prepare", [as_written, as_upgraded, from_an_older_version, after_the_fill])
    async def test_every_list_matches_the_reports(self, client, database, auth, varied, monkeypatch, prepare):
        flights = flights_from_reports(database)
        assert 30 < len(flights) < 50
        prepare(database)

        resp = await client.get(f"/trends/{LABEL}", headers=auth)
        # as text, so that key order and 1 against 1.0 count as well
        assert json.dumps(resp.json()) == json.dumps(expected_trends(flights))

        since = datetime.fromisoformat(varied).replace(tzinfo=timezone.utc).timestamp()
        total, hours = expected_hours(flights, since)
        config = (await client.get(f"/airframe/{LABEL}/config", headers=auth)).json()
        assert config["total_flight_hours"] == round(total, 2)
        assert config["hours_since_maintenance"] == round(hours, 2)
        assert config["maintenance_due"] is (hours >= 5)
        assert config["flight_count"] == len(flights)

        drawn = {}
        monkeypatch.setattr("api.routers.export.render_airframe_record_pdf", lambda **kw: drawn.update(kw) or b"%PDF")
        assert (await client.get(f"/export/airframe/{LABEL}/pdf", headers=auth)).status_code == 200
        assert drawn["total_flight_hours"] == total
        assert drawn["hours_since_maintenance"] == hours
        assert drawn["flights"] == [
            {
                "date": datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"), "file_name": r.file_name,
                "duration_minutes": round(r.metadata.duration_seconds / 60, 1),
                "overall_score": round(r.overall_score), "letter_grade": r.letter_grade,
            } for t, r in flights
        ]

        changes = param_change_store.for_airframe(LABEL)
        expected = [{**ch, "verify": expected_verify(flights, ch)} for ch in changes]
        assert len({ch["verify"]["status"] for ch in expected}) >= 4
        assert (await client.get(f"/airframe/{LABEL}/changes", headers=auth)).json() == expected

        refresh_pending(LABEL)
        stored = {r["id"]: json.loads(r["verify_json"]) for r in database.query("SELECT * FROM param_changes")}
        assert stored == {ch["id"]: ch["verify"] for ch in expected}


class CountingDatabase(db.Database):
    """Notes every statement that reads reports.report_json, and counts SQLite's own steps."""

    def __init__(self, path):
        self.body_statements = []
        self.steps = 0
        super().__init__(path)

    def conn(self):
        is_new = getattr(self._local, "conn", None) is None
        c = super().conn()
        if is_new:
            c.set_authorizer(self._authorise)
            c.set_progress_handler(self._step, 10)
        return c

    def _authorise(self, action, table, column, *_):
        if action == sqlite3.SQLITE_READ and (table, column) == ("reports", "report_json"):
            self.body_statements.append(1)
        return sqlite3.SQLITE_OK

    def _step(self):
        self.steps += 1
        return 0

    def steps_of(self, fn, *args):
        self.steps = 0
        fn(*args)
        return self.steps


@pytest.fixture
def counted(tmp_path, monkeypatch):
    d = CountingDatabase(str(tmp_path / "data"))
    monkeypatch.setattr(db, "_db", d)
    yield d
    d.close()


def fly(database, n, first=0, label=LABEL, prefix="f"):
    start = time.time() - 365 * 86400
    for i in range(first, first + n):
        rng = random.Random(i)
        add_flight(database, varied_report(f"{prefix}{i:05d}", rng), label=label, created_at=start + i * 30000,
                   sha=f"{i:064d}")


class TestBudget:
    # covers: HLR-API-033, LLR-API-118
    @pytest.mark.asyncio
    async def test_a_year_of_flights_opens_no_report(self, counted, parsed, monkeypatch):
        from api.main import app
        from api.security import limiter
        limiter.reset()
        auth = {"X-Airframe-Token": airframe_store.authorise(LABEL, None, claim=True)}
        fly(counted, 1000)
        for rid in ("f00100", "f00500", "f00999"):
            ch = param_change_store.add(LABEL, rid, [{"name": "MC_ROLLRATE_P", "to_value": 1.0}], "user")
            counted.execute("UPDATE param_changes SET created_at = (SELECT created_at + 1 FROM reports WHERE report_id = ?)"
                            " WHERE id = ?", (rid, ch["id"]))
        monkeypatch.setattr("api.routers.export.render_airframe_record_pdf", lambda **kw: b"%PDF")

        opened = {}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for path in (f"/trends/{LABEL}", f"/trends/{LABEL}?limit=100", f"/airframe/{LABEL}/config",
                         f"/export/airframe/{LABEL}/pdf", f"/airframe/{LABEL}/changes",
                         f"/airframe/{LABEL}/changes?limit=20"):
                parsed.clear()
                counted.body_statements.clear()
                resp = await client.get(path, headers=auth)
                assert resp.status_code == 200
                opened[path] = (len(counted.body_statements), len(parsed))
            counted.body_statements.clear()
            parsed.clear()
            refresh_pending(LABEL)
            opened["refresh_pending"] = (len(counted.body_statements), len(parsed))
        assert opened == dict.fromkeys(opened, (0, 0))

    # covers: HLR-API-033, LLR-API-067, LLR-API-095, LLR-API-119
    def test_database_work_follows_the_answer_not_the_history(self, counted):
        def verify_one():
            ch = param_change_store.add(LABEL, "f00010", [{"name": "MC_ROLLRATE_P", "to_value": 1.0}], "user")
            counted.execute("UPDATE param_changes SET created_at = (SELECT created_at + 1 FROM reports"
                            " WHERE report_id = 'f00010') WHERE id = ?", (ch["id"],))
            assert refresh_pending(LABEL) == 1

        def measure():
            return {"verify": counted.steps_of(verify_one),
                    "page": counted.steps_of(job_store.recent_flights, LABEL, 20),
                    "all": counted.steps_of(job_store.flights, LABEL)}

        fly(counted, 100)
        small = measure()
        fly(counted, 500, label="Quad-2", prefix="other")
        with_others = measure()
        assert all(with_others[k] < small[k] * 1.5 for k in small)
        fly(counted, 900, first=100)
        large = measure()
        assert large["verify"] < small["verify"] * 2
        assert large["page"] < small["page"] * 2
        # the whole history is ten times the flights: ten times the work, not a hundred
        assert large["all"] < small["all"] * 15

    # covers: HLR-API-033, LLR-API-123
    def test_a_page_of_changes_costs_the_page(self, counted):
        def record(n, label=LABEL):
            for _ in range(n):
                param_change_store.add(label, "f00001", [{"name": "MC_ROLLRATE_P", "to_value": 1.0}], "user")

        def verified():
            with_verification(LABEL, param_change_store.for_airframe(LABEL, 20))

        def measure():
            old = param_change_store.for_airframe(LABEL)[-50]
            return {"newest": counted.steps_of(param_change_store.for_airframe, LABEL, 20),
                    "old": counted.steps_of(param_change_store.for_airframe, LABEL, 20, old),
                    "verified": counted.steps_of(verified)}

        fly(counted, 20)
        record(100)
        small = measure()
        record(2000)
        record(500, label="Quad-2")
        large = measure()
        assert all(large[k] < small[k] * 1.5 for k in small), (small, large)

    # covers: LLR-API-118
    def test_outdated_summaries_are_built_once(self, database, parsed):
        fly(database, 12)
        database.execute("DELETE FROM report_summaries WHERE report_id < 'f00005'")
        database.execute("UPDATE report_summaries SET version = 0 WHERE report_id = 'f00007'")
        add_flight(database, make_report("bad"), body="{broken")
        parsed.clear()
        assert len(job_store.flights(LABEL)) == 12
        assert parsed == [f"f{i:05d}" for i in (0, 1, 2, 3, 4, 7)]
        parsed.clear()
        assert len(job_store.flights(LABEL)) == 12
        assert parsed == []
        # the one that can't be read isn't tried again either
        assert database.query_one("SELECT version, modules_json FROM report_summaries WHERE report_id = 'bad'")[:] == (
            summaries.SUMMARY_VERSION, None)


class TestPaging:
    async def pages(self, client, auth, limit):
        out, before = [], None
        while True:
            params = {"limit": limit, **({"before": before} if before else {})}
            data = (await client.get(f"/trends/{LABEL}", params=params, headers=auth)).json()
            out.append(data)
            if not data["has_more"]:
                return out
            before = data["flights"][0]["report_id"]

    # covers: HLR-API-019, LLR-API-119
    @pytest.mark.asyncio
    @pytest.mark.parametrize("prepare", [as_written, as_upgraded])
    async def test_pages_add_up_to_the_whole_history(self, client, database, auth, varied, prepare):
        prepare(database)
        pages = await self.pages(client, auth, 8)
        whole = (await client.get(f"/trends/{LABEL}", headers=auth)).json()
        assert [f for p in reversed(pages) for f in p["flights"]] == whole["flights"]
        assert all(len(p["flights"]) == 8 for p in pages[:-1])
        assert pages[-1]["flight_count"] == whole["flight_count"]

    # covers: HLR-API-019, LLR-API-035
    @pytest.mark.asyncio
    async def test_without_a_limit_the_answer_has_its_old_shape(self, client, database, auth):
        fly(database, 3)
        data = (await client.get(f"/trends/{LABEL}", headers=auth)).json()
        assert list(data) == ["airframe_label", "flight_count", "flights"]
        assert len(data["flights"]) == 3

    # covers: HLR-API-019, LLR-API-119
    @pytest.mark.asyncio
    async def test_exactly_one_page_has_no_more(self, client, database, auth):
        fly(database, 4)
        data = (await client.get(f"/trends/{LABEL}?limit=4", headers=auth)).json()
        assert (len(data["flights"]), data["flight_count"], data["has_more"]) == (4, 4, False)

    # covers: LLR-API-119
    @pytest.mark.asyncio
    async def test_bad_cursors_and_limits(self, client, database, auth):
        fly(database, 2)
        add_flight(database, make_report("elsewhere"), label="Quad-2")
        for query, status in (("limit=0", 422), ("limit=501", 422), ("before=f00001", 400),
                              ("limit=5&before=elsewhere", 400), ("limit=5&before=nope", 400)):
            resp = await client.get(f"/trends/{LABEL}?{query}", headers=auth)
            assert resp.status_code == status, query
        assert (await client.get(f"/trends/{LABEL}?limit=5")).status_code == 401


class TestSummaryLife:
    def rows(self, database):
        return [r[0] for r in database.query("SELECT report_id FROM report_summaries ORDER BY report_id")]

    # covers: HLR-API-008, LLR-API-062, LLR-API-118
    def test_written_with_the_report_or_not_at_all(self, database, monkeypatch):
        job_store.create("r1", airframe_label=LABEL)

        def boom(*args):
            raise sqlite3.OperationalError("disk full")
        with monkeypatch.context() as m:
            m.setattr(job_store, "_save_summary", boom)
            with pytest.raises(sqlite3.OperationalError):
                job_store.complete("r1", make_report("r1"))
        assert job_store.get("r1").status == JobStatus.PROCESSING
        job_store.complete("r1", make_report("r1"))
        assert self.rows(database) == ["r1"]

    # covers: LLR-API-062, LLR-API-118
    def test_completing_again_replaces_it(self, database):
        job_store.create("r1", airframe_label=LABEL)
        job_store.complete("r1", make_report("r1", overall_score=10))
        job_store.complete("r1", make_report("r1", overall_score=90))
        assert [f.overall_score for f in job_store.flights(LABEL)] == [90]

    # covers: HLR-API-010, LLR-API-021, LLR-API-068
    def test_goes_with_its_report(self, database):
        for rid, label in (("keep", LABEL), ("expired", None), ("discarded", LABEL), ("by-hand", LABEL)):
            add_flight(database, make_report(rid), label=label)
        job_store.discard("discarded")
        assert self.rows(database) == ["by-hand", "expired", "keep"]

        shell = sqlite3.connect(database.path)
        shell.execute("DELETE FROM reports WHERE report_id = 'by-hand'")
        shell.commit()
        shell.close()
        assert [f.report_id for f in job_store.flights(LABEL)] == ["keep"]

        database.execute("UPDATE reports SET created_at = created_at - 7200 WHERE report_id = 'expired'")
        job_store.cleanup_expired()
        assert self.rows(database) == ["keep"]

    # covers: HLR-API-017, LLR-API-067
    def test_shown_only_while_the_report_is_a_finished_flight_of_the_airframe(self, database):
        add_flight(database, make_report("r1"))
        database.execute("UPDATE reports SET airframe_label = 'Quad-2'")
        assert job_store.flights(LABEL) == []
        assert job_store.flight(LABEL, "r1") is None
        assert job_store.flight_count(LABEL) == 0
        assert len(job_store.flights("Quad-2")) == 1
        job_store.fail("r1", "no")
        assert job_store.flights("Quad-2") == []

    # covers: LLR-API-118
    def test_nothing_is_kept_for_a_report_deleted_while_it_was_read(self, database, monkeypatch):
        add_flight(database, make_report("r1"))
        database.execute("DELETE FROM report_summaries")
        build = summaries.build

        def build_then_delete(body):
            database.execute("DELETE FROM reports WHERE report_id = 'r1'")
            return build(body)
        monkeypatch.setattr(summaries, "build", build_then_delete)
        job_store.fill_summaries()
        assert self.rows(database) == []

    # covers: LLR-API-118
    def test_a_read_only_database_still_answers(self, database, monkeypatch):
        fly(database, 3)
        database.execute("DELETE FROM report_summaries")

        def locked(*args):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(job_store, "_save_summary", locked)
        assert len(job_store.flights(LABEL)) == 3


class TestUpgrade:
    # covers: HLR-API-028, HLR-API-033, LLR-API-074, LLR-API-120
    def test_opening_an_old_database_opens_no_report(self, tmp_path, monkeypatch, parsed):
        with monkeypatch.context() as m:
            m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:1])
            old = db.Database(str(tmp_path))
        for i in range(120):
            old.execute(
                "INSERT INTO reports (report_id, status, airframe_label, created_at, updated_at, report_json)"
                " VALUES (?, 'complete', ?, ?, ?, ?)", (f"r{i:03d}", LABEL, i, i, make_report(f"r{i:03d}").model_dump_json()))
        old.close()
        parsed.clear()

        d = CountingDatabase(str(tmp_path))
        monkeypatch.setattr(db, "_db", d)
        assert (d.body_statements, parsed) == ([], [])

        batches, last = [], job_store.fill_summaries()
        while last is not None:
            batches.append(last)
            last = job_store.fill_summaries(last)
        assert batches == ["r049", "r099", "r119"]
        assert sorted(parsed) == [f"r{i:03d}" for i in range(120)]
        # a second start has nothing to do
        parsed.clear()
        assert job_store.fill_summaries() is None
        assert parsed == []
        d.close()

    # covers: LLR-API-120
    @pytest.mark.asyncio
    async def test_the_api_fills_them_after_it_has_started(self, database, parsed):
        from api.main import _fill_summaries
        fly(database, 60)
        database.execute("DELETE FROM report_summaries")
        await _fill_summaries()
        assert database.query_one("SELECT COUNT(*) FROM report_summaries")[0] == 60


def as_1_7(text):
    """A 1.8 report as 1.7 would have stored it: no new fields, and the score not held."""
    data = json.loads(text)
    data["schema_version"] = "1.7"
    data["overall_score"] = data.pop("score_hold")["score_before"]
    for key in ("autopilot", "vehicle_frame", "vtol_kind"):
        del data["metadata"][key]
    for ar in data["analyser_results"]:
        del ar["vtol"]
    return json.dumps(data, separators=(",", ":"))


class TestOldAndNewScores:
    """One airframe with reports from before and after findings could hold the score."""

    @pytest.fixture
    def both(self, database):
        new = FlightMDReport.model_validate_json(SAMPLE.read_text(encoding="utf-8"))
        add_flight(database, new.model_copy(update={"report_id": "old"}), created_at=1_000.0, sha="0" * 64,
                   body=as_1_7(new.model_dump_json()).replace(new.report_id, "old"))
        add_flight(database, new.model_copy(update={"report_id": "new"}), created_at=2_000.0, sha="1" * 64)
        return new

    # covers: HLR-API-019, LLR-API-035, LLR-API-117
    @pytest.mark.asyncio
    async def test_each_flight_says_which_schema_it_was_scored_under(self, client, database, auth, both):
        for path in (f"/trends/{LABEL}", f"/trends/{LABEL}?limit=10"):
            flights = (await client.get(path, headers=auth)).json()["flights"]
            assert [(f["schema_version"], f["overall_score"]) for f in flights] == [
                ("1.7", both.score_hold.score_before), ("1.8", both.overall_score)]

    # covers: HLR-API-007, LLR-API-117, LLR-API-121
    @pytest.mark.asyncio
    async def test_only_the_new_one_goes_out_as_stored(self, client, database, both, parsed):
        job_store.fill_summaries()
        assert job_store.report_text("old") is None
        assert json.loads(job_store.report_text("new"))["score_hold"]["ceiling"] == both.score_hold.ceiling
        old = await client.get("/report/old")
        assert old.headers["x-flightmd-schema-version"] == "1.7"
        assert old.json()["overall_score"] == both.score_hold.score_before
        assert old.json()["score_hold"] is None

    # covers: LLR-API-117
    def test_a_report_without_a_version_does_not_get_the_current_one(self, database):
        body = json.loads(make_report("r1").model_dump_json())
        del body["schema_version"]
        assert summaries.build(json.dumps(body))["report_schema"] is None

    # covers: HLR-API-007, LLR-API-121
    def test_a_vtol_report_goes_out_as_stored(self, database):
        flight = VtolFlight(
            kind="standard", phases=[VtolPhase(phase="hover", t_start_s=0.1, t_end_s=1 / 3)], hover_s=7.2,
            transitions=[VtolTransition(direction="to_forward", outcome="failed", t_start_s=3, duration_s=1e-7)],
            motors=[VtolMotor(motor=1, output_median_pct=55, output_peak_pct=99.9, headroom_pct=0.1, at_limit_s=0)],
            not_available=["Height lost: no height é"])
        report = make_report("r1", modules=[
            AnalyserResult(analyser="vtol", display_name="VTOL", findings=[], vtol=flight, key_metrics={"hover_s": 7.2})])
        add_flight(database, report)
        assert job_store.report_text("r1") == report.model_dump_json()


class TestReportAsStored:
    # covers: HLR-API-007, LLR-API-028, LLR-API-121
    @pytest.mark.asyncio
    async def test_sent_as_stored_without_opening_it(self, client, database, parsed):
        report = varied_report("r1", random.Random(3))
        add_flight(database, report)
        parsed.clear()
        resp = await client.get("/report/r1")
        assert resp.content == report.model_dump_json().encode()
        assert resp.headers["content-type"] == "application/json"
        assert resp.headers["x-flightmd-schema-version"] == report.schema_version
        assert resp.headers["cache-control"] == "private, no-cache"
        assert parsed == []

    # covers: HLR-API-007, LLR-API-121
    @pytest.mark.asyncio
    async def test_an_older_report_still_gets_the_fields_the_model_fills_in(self, client, database):
        report = next(r for r in (varied_report("r1", random.Random(i)) for i in range(50))
                      if any(f.param_changes for f in r.findings))
        body = old_style(report)
        add_flight(database, report, body=body)
        for _ in range(2):
            resp = await client.get("/report/r1")
            assert resp.text == FlightMDReport.model_validate_json(body).model_dump_json()
            assert resp.headers["x-flightmd-schema-version"] == "1.4"
            assert any(f["params"] for f in resp.json()["findings"])
            job_store.fill_summaries()

    # covers: HLR-API-007, LLR-API-026, LLR-API-121
    @pytest.mark.asyncio
    async def test_unreadable_report_is_still_a_404(self, client, database):
        nan = make_report("r1", modules=[
            AnalyserResult(analyser="gps", display_name="", findings=[], key_metrics={"hdop": float("nan")})])
        add_flight(database, nan)
        assert (await client.get("/report/r1")).status_code == 404

    # covers: HLR-API-007, LLR-API-122
    @pytest.mark.asyncio
    async def test_unchanged_report_is_a_304(self, client, counted, parsed):
        add_flight(counted, make_report("r1"))
        tag = (await client.get("/report/r1")).headers["etag"]
        parsed.clear()
        counted.body_statements.clear()
        for value in (tag, f"W/{tag}", f'"other", {tag}'):
            resp = await client.get("/report/r1", headers={"If-None-Match": value})
            assert (resp.status_code, resp.content) == (304, b"")
            assert resp.headers["etag"] == tag
            assert resp.headers["cache-control"] == "private, no-cache"
        assert (counted.body_statements, parsed) == ([], [])
        assert (await client.get("/report/r1", headers={"If-None-Match": '"other"'})).status_code == 200

    # covers: HLR-API-007, LLR-API-122
    @pytest.mark.asyncio
    async def test_the_tag_stops_working_when_the_report_changes_or_goes(self, client, database, monkeypatch):
        add_flight(database, make_report("r1"))
        old = {"If-None-Match": (await client.get("/report/r1")).headers["etag"]}
        job_store.complete("r1", make_report("r1", overall_score=1))
        assert (await client.get("/report/r1", headers=old)).json()["overall_score"] == 1

        now = {"If-None-Match": (await client.get("/report/r1")).headers["etag"]}
        monkeypatch.setattr("api.routers.report.CURRENT_SCHEMA", "9.9")
        assert (await client.get("/report/r1", headers=now)).status_code == 200
        monkeypatch.undo()
        monkeypatch.setattr(db, "_db", database)
        job_store.discard("r1")
        assert (await client.get("/report/r1", headers=now)).status_code == 404

    # covers: HLR-API-007, LLR-API-026
    @pytest.mark.asyncio
    async def test_unfinished_reports_carry_no_tag(self, client, database):
        job_store.create("busy")
        resp = await client.get("/report/busy")
        assert resp.status_code == 202
        assert "etag" not in resp.headers
