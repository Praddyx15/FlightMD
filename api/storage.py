"""
Job store: job state and finished reports, one row each in the `reports` table,
and the flight history of an airframe, read from `report_summaries`.

Untagged reports expire after an hour (cleanup_expired runs from the app
lifespan). Reports tagged with an airframe label are kept for that airframe's
trend history; that's the opt-in. Job state lives in the database too, so
/status still answers after a restart: anything that was mid-analysis then
comes back as failed ("interrupted").
"""

import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from api import db, summaries
from api.summaries import CURRENT_SCHEMA, SUMMARY_VERSION, FlightSummary
from flightmd_core.models.findings import FlightMDReport

logger = logging.getLogger(__name__)

REPORT_TTL_SECONDS = 3600

INTERRUPTED = "interrupted: the server restarted during the analysis, please upload the log again"


class JobStatus(str, Enum):
    PROCESSING = "processing"
    COMPLETE   = "complete"
    FAILED     = "failed"


class StoreFull(Exception):
    pass


@dataclass
class Job:
    report_id: str
    status: JobStatus = JobStatus.PROCESSING
    progress: int = 0
    message: str = ""
    report: Optional[FlightMDReport] = None
    error: Optional[str] = None
    airframe_label: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    eta_at: Optional[float] = None
    log_sha256: Optional[str] = None


MAX_AIRFRAME_LABEL_LEN = 40

# "/" can't be routed in /airframe/{label}/..., control chars just cause grief
_BAD_LABEL_CHARS = re.compile(r"[/\\\x00-\x1f\x7f]")

# report ids are uuid4 strings; anything else is never looked up
REPORT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")

# Finished flights of one airframe w/ their summaries. The same log uploaded twice
# counts once (the first upload), so trend points and maintenance hours aren't doubled.
_FLIGHTS = (
    " FROM reports r LEFT JOIN report_summaries s ON s.report_id = r.report_id"
    " WHERE r.airframe_label = ? AND r.status = 'complete'"
    " AND NOT EXISTS (SELECT 1 FROM reports d WHERE d.airframe_label = r.airframe_label"
    " AND d.log_sha256 = r.log_sha256 AND d.log_sha256 <> '' AND d.status = 'complete'"
    " AND (d.created_at, d.report_id) < (r.created_at, r.report_id))"
)
_SELECT_FLIGHTS = (
    "SELECT r.report_id, r.created_at, r.updated_at, s.version, s.report_schema, s.file_name, s.duration_s,"
    " s.overall_score, s.letter_grade, s.modules_json, s.findings_json"
) + _FLIGHTS


def normalise_airframe_label(label: Optional[str]) -> Optional[str]:
    """Trimmed, length-capped label, or None for empty and unusable labels.

    @relation(LLR-API-058, scope=function)"""
    if label is None:
        return None
    label = label.strip()[:MAX_AIRFRAME_LABEL_LEN].strip()
    if not label or _BAD_LABEL_CHARS.search(label):
        return None
    return label


class JobStore:
    # queued + running at once; past this /analyse answers 503
    MAX_JOBS = 100
    PARSED_CACHE = 32

    def __init__(self):
        # finished reports never change, so parsed ones are kept for the next request.
        # Keyed by db path too, tests open a fresh db per case w/ the same ids
        self._parsed: "OrderedDict[tuple[str, str], FlightMDReport]" = OrderedDict()
        self._lock = threading.Lock()

    def create(
        self,
        report_id: str,
        airframe_label: Optional[str] = None,
        log_sha256: Optional[str] = None,
        brief_sha256: Optional[str] = None,
        log_format: Optional[str] = None,
    ) -> Job:
        """@relation(LLR-API-060, scope=function)"""
        now = time.time()
        label = normalise_airframe_label(airframe_label)
        with db.get().transaction() as c:
            running = c.execute("SELECT COUNT(*) FROM reports WHERE status = ?", (JobStatus.PROCESSING.value,)).fetchone()[0]
            if running >= self.MAX_JOBS:
                raise StoreFull()
            c.execute(
                "INSERT INTO reports (report_id, status, progress, message, airframe_label, log_format,"
                " log_sha256, brief_sha256, created_at, updated_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
                (report_id, JobStatus.PROCESSING.value, "Queued…", label, log_format, log_sha256,
                 brief_sha256, now, now),
            )
        return Job(report_id=report_id, message="Queued…", airframe_label=label, created_at=now,
                   log_sha256=log_sha256)

    def discard(self, report_id: str) -> None:
        """@relation(LLR-API-021, scope=function)"""
        db.get().execute("DELETE FROM reports WHERE report_id = ?", (report_id,))
        self._forget(report_id)

    def get(self, report_id: str) -> Optional[Job]:
        """@relation(LLR-API-059, LLR-API-065, scope=function)"""
        if not REPORT_ID_RE.match(report_id):
            return None
        row = db.get().query_one("SELECT * FROM reports WHERE report_id = ?", (report_id,))
        if row is None:
            return None
        job = self._job(row)
        if job.status == JobStatus.COMPLETE:
            try:
                job.report = self._parse(report_id, row["report_json"])
            except ValueError as e:
                logger.error(f"could not load report {report_id}: {e}")
                return None
        return job

    def update_progress(self, report_id: str, progress: int, message: str = "",
                        eta_s: Optional[float] = None) -> None:
        """@relation(LLR-API-061, scope=function)"""
        now = time.time()
        eta_at = now + max(0.0, eta_s) if eta_s is not None else None
        db.get().execute(
            "UPDATE reports SET progress = ?, message = ?, eta_at = ?, updated_at = ?"
            " WHERE report_id = ? AND status = ?",
            (min(100, max(0, int(progress))), message, eta_at, now, report_id, JobStatus.PROCESSING.value),
        )

    def complete(self, report_id: str, report: FlightMDReport) -> None:
        """@relation(LLR-API-062, scope=function)"""
        now = time.time()
        body = report.model_dump_json()
        sha = getattr(report.metadata, "log_sha256", None)
        summary = self._summarise(report_id, body)
        with db.get().transaction() as c:
            # upsert: a job that was discarded meanwhile still gets its report saved, untagged
            c.execute(
                "INSERT INTO reports (report_id, status, progress, message, log_sha256, created_at, updated_at, report_json)"
                " VALUES (?, ?, 100, ?, ?, ?, ?, ?)"
                " ON CONFLICT (report_id) DO UPDATE SET status = excluded.status, progress = 100,"
                " message = excluded.message, eta_at = NULL, error = NULL, updated_at = excluded.updated_at,"
                " report_json = excluded.report_json,"
                " log_sha256 = COALESCE(reports.log_sha256, excluded.log_sha256)",
                (report_id, JobStatus.COMPLETE.value, "Analysis complete.", sha, now, now, body),
            )
            self._save_summary(c, report_id, now, summary)
        self._forget(report_id)

    def fail(self, report_id: str, error: str) -> None:
        """@relation(LLR-API-063, scope=function)"""
        db.get().execute(
            "UPDATE reports SET status = ?, error = ?, message = ?, eta_at = NULL, updated_at = ? WHERE report_id = ?",
            (JobStatus.FAILED.value, error, f"Analysis failed: {error}", time.time(), report_id),
        )

    def status_summary(self, report_id: str) -> dict:
        """@relation(LLR-API-059, LLR-API-064, scope=function)"""
        if not REPORT_ID_RE.match(report_id):
            return {"status": "not_found"}
        row = db.get().query_one(
            "SELECT status, progress, message, error, eta_at FROM reports WHERE report_id = ?", (report_id,)
        )
        if row is None:
            return {"status": "not_found"}
        eta = None
        if row["status"] == JobStatus.PROCESSING.value and row["eta_at"] is not None:
            eta = round(max(0.0, row["eta_at"] - time.time()), 1)
        result = {
            "status": row["status"],
            "progress": row["progress"],
            "message": row["message"],
            "eta_seconds": eta,
        }
        if row["error"]:
            result["error"] = row["error"]
        return result

    def find_recent_duplicate(
        self,
        log_sha256: str,
        airframe_label: Optional[str],
        brief_sha256: Optional[str],
        max_age_s: float = REPORT_TTL_SECONDS,
    ) -> Optional[tuple[str, str]]:
        """(report_id, status) of a running or finished analysis of the same bytes,
        same airframe tag and same brief hash, started within max_age_s.

        @relation(LLR-API-066, scope=function)"""
        row = db.get().query_one(
            "SELECT report_id, status FROM reports"
            " WHERE log_sha256 = ? AND status IN (?, ?) AND created_at >= ?"
            " AND COALESCE(airframe_label, '') = ? AND COALESCE(brief_sha256, '') = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (log_sha256, JobStatus.PROCESSING.value, JobStatus.COMPLETE.value, time.time() - max_age_s,
             airframe_label or "", brief_sha256 or ""),
        )
        return (row["report_id"], row["status"]) if row else None

    def report_version(self, report_id: str) -> Optional[float]:
        """When the report was stored, None unless it is finished. A report is written once,
        so the same value means the same text.

        @relation(LLR-API-121, scope=function)"""
        if not REPORT_ID_RE.match(report_id):
            return None
        row = db.get().query_one(
            "SELECT updated_at FROM reports WHERE report_id = ? AND status = ?", (report_id, JobStatus.COMPLETE.value)
        )
        return row[0] if row else None

    def report_text(self, report_id: str) -> Optional[str]:
        """The stored JSON, if it is known to be exactly what the current model would write.

        @relation(LLR-API-121, scope=function)"""
        if not REPORT_ID_RE.match(report_id):
            return None
        row = db.get().query_one(
            "SELECT r.report_json FROM reports r JOIN report_summaries s ON s.report_id = r.report_id"
            " WHERE r.report_id = ? AND r.status = ? AND s.version = ? AND s.body_schema = ?",
            (report_id, JobStatus.COMPLETE.value, SUMMARY_VERSION, CURRENT_SCHEMA),
        )
        return row[0] if row else None

    def flights(self, airframe_label: str) -> list[FlightSummary]:
        """Every finished flight tagged with this airframe, oldest first.

        @relation(LLR-API-067, scope=function)"""
        return self._flights(airframe_label, " ORDER BY r.created_at, r.report_id")

    def recent_flights(self, airframe_label: str, limit: int,
                       before: Optional[FlightSummary] = None) -> list[FlightSummary]:
        """The newest `limit` flights (uploaded before `before`, if given), oldest first.

        @relation(LLR-API-119, scope=function)"""
        where, params = "", ()
        if before:
            where, params = " AND (r.created_at, r.report_id) < (?, ?)", (before.created_at, before.report_id)
        out = self._flights(airframe_label, where + " ORDER BY r.created_at DESC, r.report_id DESC", params, limit)
        return out[::-1]

    def flight(self, airframe_label: str, report_id: str) -> Optional[FlightSummary]:
        """@relation(LLR-API-067, scope=function)"""
        found = self._flights(airframe_label, " AND r.report_id = ?", (report_id,))
        return found[0] if found else None

    def next_flight(self, airframe_label: str, after: float, other_than: str) -> Optional[FlightSummary]:
        """First flight uploaded after `after` that isn't the report `other_than`.

        @relation(LLR-API-067, scope=function)"""
        found = self._flights(
            airframe_label,
            " AND r.created_at > ? AND r.report_id <> ? ORDER BY r.created_at, r.report_id",
            (after, other_than), limit=1,
        )
        return found[0] if found else None

    def flight_count(self, airframe_label: str) -> int:
        """@relation(LLR-API-119, scope=function)"""
        # a row without modules is a report that can't be read, unless its summary is out of date
        row = db.get().query_one(
            "SELECT COUNT(*)" + _FLIGHTS + " AND (s.modules_json IS NOT NULL OR s.version IS NULL OR s.version <> ?)",
            (normalise_airframe_label(airframe_label), SUMMARY_VERSION),
        )
        return row[0]

    def _flights(self, airframe_label: str, tail: str, params: tuple = (),
                 limit: Optional[int] = None) -> list[FlightSummary]:
        """@relation(LLR-API-067, LLR-API-118, scope=function)"""
        label = normalise_airframe_label(airframe_label)
        if not label:
            return []
        out, rebuilt = [], []
        cur = db.get().conn().execute(_SELECT_FLIGHTS + tail, (label, *params))
        # the limit is counted here, not in SQL: an unreadable report only shows once it is opened
        for r in cur:
            row = dict(r)
            if row["version"] != SUMMARY_VERSION:
                row.update(self._summarise(row["report_id"], self._body(row["report_id"])))
                rebuilt.append(row)
            if row["modules_json"] is None:
                continue
            out.append(FlightSummary(**{k: row[k] for k in FlightSummary.__dataclass_fields__}))
            if len(out) == limit:
                break
        cur.close()
        self._save_rebuilt(rebuilt)
        return out

    def fill_summaries(self, after: str = "", batch: int = 50) -> Optional[str]:
        """Build up to `batch` missing or outdated summaries, in report id order after `after`.
        Returns the last id handled, or None when there are none left.

        @relation(LLR-API-120, scope=function)"""
        rows = db.get().query(
            "SELECT r.report_id, r.updated_at FROM reports r LEFT JOIN report_summaries s ON s.report_id = r.report_id"
            " WHERE r.report_id > ? AND r.status = ? AND (s.version IS NULL OR s.version <> ?)"
            " ORDER BY r.report_id LIMIT ?",
            (after, JobStatus.COMPLETE.value, SUMMARY_VERSION, batch),
        )
        if not rows:
            return None
        self._save_rebuilt([{**dict(r), **self._summarise(r["report_id"], self._body(r["report_id"]))} for r in rows])
        return rows[-1]["report_id"]

    def _body(self, report_id: str) -> Optional[str]:
        """@relation(LLR-API-118, scope=function)"""
        row = db.get().query_one("SELECT report_json FROM reports WHERE report_id = ?", (report_id,))
        return row[0] if row else None

    def _summarise(self, report_id: str, body: Optional[str]) -> dict:
        """@relation(LLR-API-118, scope=function)"""
        try:
            return summaries.build(body)
        except ValueError as e:
            logger.error(f"report {report_id} can't be read, left out of its airframe's history: {e}")
            return summaries.unreadable()

    def _save_rebuilt(self, rows: list[dict]) -> None:
        """@relation(LLR-API-118, scope=function)"""
        if not rows:
            return
        try:
            with db.get().transaction() as c:
                for row in rows:
                    self._save_summary(c, row["report_id"], row["updated_at"], row)
        except sqlite3.Error as e:
            # the caller has its answer already, the next read builds them again
            logger.warning(f"could not store {len(rows)} flight summaries: {e}")

    def _save_summary(self, c, report_id: str, updated_at: float, summary: dict) -> None:
        """@relation(LLR-API-118, scope=function)"""
        # from `reports`, so nothing is written for a report deleted or replaced in the meantime
        c.execute(
            "INSERT INTO report_summaries (report_id, version, body_schema, report_schema, file_name, duration_s,"
            " overall_score, letter_grade, modules_json, findings_json)"
            " SELECT report_id, ?, ?, ?, ?, ?, ?, ?, ?, ? FROM reports WHERE report_id = ? AND updated_at = ?"
            " ON CONFLICT (report_id) DO UPDATE SET version = excluded.version, body_schema = excluded.body_schema,"
            " report_schema = excluded.report_schema, file_name = excluded.file_name, duration_s = excluded.duration_s,"
            " overall_score = excluded.overall_score, letter_grade = excluded.letter_grade,"
            " modules_json = excluded.modules_json, findings_json = excluded.findings_json",
            (*(summary[k] for k in summaries.COLUMNS), report_id, updated_at),
        )

    def cleanup_expired(self, ttl_seconds: int = REPORT_TTL_SECONDS) -> list[str]:
        """Delete untagged reports and failed jobs older than ttl_seconds. Returns their ids.

        @relation(LLR-API-068, scope=function)"""
        cutoff = time.time() - ttl_seconds
        with db.get().transaction() as c:
            rows = c.execute(
                "SELECT report_id FROM reports WHERE created_at < ? AND"
                " ((status = ? AND airframe_label IS NULL) OR status = ?)",
                (cutoff, JobStatus.COMPLETE.value, JobStatus.FAILED.value),
            ).fetchall()
            ids = [r[0] for r in rows]
            c.executemany("DELETE FROM reports WHERE report_id = ?", [(i,) for i in ids])
            # reports deleted by hand: the sqlite3 shell doesn't enforce foreign keys
            c.execute("DELETE FROM report_summaries WHERE report_id NOT IN (SELECT report_id FROM reports)")
        for report_id in ids:
            self._forget(report_id)
        if ids:
            logger.info(f"Cleaned up {len(ids)} expired report(s).")
        return ids

    def interrupt_running(self) -> int:
        """At startup: whatever was mid-analysis died with the old process.

        @relation(LLR-API-069, scope=function)"""
        n = db.get().execute(
            "UPDATE reports SET status = ?, error = ?, message = ?, eta_at = NULL, updated_at = ? WHERE status = ?",
            (JobStatus.FAILED.value, INTERRUPTED, f"Analysis failed: {INTERRUPTED}", time.time(),
             JobStatus.PROCESSING.value),
        )
        if n:
            logger.warning(f"{n} analysis job(s) interrupted by the restart")
        return n

    def fail_stale(self, max_idle_s: float) -> int:
        """Fail jobs with no progress for max_idle_s (a worker that was killed outright).

        @relation(LLR-API-070, scope=function)"""
        return db.get().execute(
            "UPDATE reports SET status = ?, error = ?, message = ?, eta_at = NULL, updated_at = ?"
            " WHERE status = ? AND updated_at < ?",
            (JobStatus.FAILED.value, INTERRUPTED, f"Analysis failed: {INTERRUPTED}", time.time(),
             JobStatus.PROCESSING.value, time.time() - max_idle_s),
        )

    @property
    def job_count(self) -> int:
        """@relation(LLR-API-071, scope=function)"""
        row = db.get().query_one("SELECT COUNT(*) FROM reports WHERE status = ?", (JobStatus.PROCESSING.value,))
        return row[0]

    def _job(self, row) -> Job:
        return Job(
            report_id=row["report_id"],
            status=JobStatus(row["status"]),
            progress=row["progress"],
            message=row["message"],
            error=row["error"],
            airframe_label=row["airframe_label"],
            created_at=row["created_at"],
            eta_at=row["eta_at"],
            log_sha256=row["log_sha256"],
        )

    def _parse(self, report_id: str, body: Optional[str]) -> FlightMDReport:
        """@relation(LLR-API-072, scope=function)"""
        key = (db.get().path, report_id)
        with self._lock:
            hit = self._parsed.get(key)
            if hit is not None:
                self._parsed.move_to_end(key)
                return hit
        if not body:
            raise ValueError("no report body")
        report = FlightMDReport.model_validate_json(body)
        with self._lock:
            self._parsed[key] = report
            while len(self._parsed) > self.PARSED_CACHE:
                self._parsed.popitem(last=False)
        return report

    def _forget(self, report_id: str) -> None:
        """@relation(LLR-API-072, scope=function)"""
        with self._lock:
            self._parsed.pop((db.get().path, report_id), None)


job_store = JobStore()
