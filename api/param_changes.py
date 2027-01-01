"""
Tune, fly, verify: parameter changes someone applied after a flight, and
whether the next flight of the same airframe shows them working.

A change is recorded against the report it came from. Its verification
compares that report with the first tagged report of the same airframe
uploaded after the change was recorded, looking only at findings whose
`params` touch a changed parameter, plus the overall and module scores.
It is computed when read, and stored again whenever a tagged report lands.
"""

import json
import logging
import math
import time
import uuid
from typing import Optional

from api import db
from api.storage import job_store
from api.summaries import FlightSummary

logger = logging.getLogger(__name__)

# score moves smaller than this (points) count as noise
SCORE_TOLERANCE = 2.0


def pending() -> dict:
    """@relation(LLR-API-094, scope=function)"""
    return {
        "status": "pending",
        "next_report_id": None,
        "findings_resolved": [],
        "findings_new": [],
        "metric_deltas": {},
    }


def _finding_params(f) -> set[str]:
    """@relation(LLR-API-094, scope=function)"""
    # the model fills `params` from param_changes too, so pre-1.7 reports match as well
    return {n.upper() for n in f["params"]}


def _finding_key(f) -> str:
    """@relation(LLR-API-094, scope=function)"""
    # titles carry values ("... at 1.1 Hz"), kind doesn't
    return f["kind"] or f["title"]


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def verify(before: FlightSummary, after: Optional[FlightSummary], changed: set[str]) -> dict:
    """@relation(LLR-API-094, scope=function)"""
    if after is None:
        return pending()
    changed = {n.upper() for n in changed}

    rel_before = [f for f in before.findings if _finding_params(f) & changed]
    rel_after = [f for f in after.findings if _finding_params(f) & changed]
    keys_before = {_finding_key(f) for f in before.findings}
    keys_after = {_finding_key(f) for f in after.findings}

    resolved = _unique([f["title"] for f in rel_before if _finding_key(f) not in keys_after])
    new = _unique([f["title"] for f in rel_after if _finding_key(f) not in keys_before])

    # modules that raised a relevant finding in either flight
    rel_ids = {f["id"] for f in rel_before + rel_after}
    rel_categories = {f["category"] for f in rel_before + rel_after}
    modules = set()
    for m in before.modules + after.modules:
        if m["name"] in rel_categories or rel_ids.intersection(m["finding_ids"]):
            modules.add(m["name"])

    deltas = {"overall_score": round(after.overall_score - before.overall_score, 2)}
    scores_before = {m["name"]: m["score"] for m in before.modules}
    scores_after = {m["name"]: m["score"] for m in after.modules}
    module_deltas = {}
    for name in sorted(modules):
        a, b = scores_before.get(name), scores_after.get(name)
        if a is not None and b is not None:
            module_deltas[f"module.{name}"] = round(b - a, 2)
    deltas.update(module_deltas)

    # the overall score moves with everything else in the flight, so it only
    # decides when no module tied to the change could be compared
    moves = list(module_deltas.values()) or [deltas["overall_score"]]
    up = bool(resolved) or any(d >= SCORE_TOLERANCE for d in moves)
    down = bool(new) or any(d <= -SCORE_TOLERANCE for d in moves)
    if up and down:
        status = "mixed"
    elif up:
        status = "improved"
    elif down:
        status = "worse"
    else:
        status = "unchanged"

    return {
        "status": status,
        "next_report_id": after.report_id,
        "findings_resolved": resolved,
        "findings_new": new,
        "metric_deltas": deltas,
    }


def _row(r) -> dict:
    return {
        "id": r["id"],
        "airframe_label": r["airframe_label"],
        "report_id": r["report_id"],
        "changes": json.loads(r["changes_json"]),
        "applied_by": r["applied_by"],
        "note": r["note"],
        "created_at": r["created_at"],
    }


class ParamChangeStore:
    def add(self, airframe_label: str, report_id: str, changes: list[dict], applied_by: str,
            note: Optional[str] = None) -> dict:
        """@relation(LLR-API-093, scope=function)"""
        row = {
            "id": uuid.uuid4().hex,
            "airframe_label": airframe_label,
            "report_id": report_id,
            "changes": changes,
            "applied_by": applied_by,
            "note": note,
            "created_at": time.time(),
        }
        db.get().execute(
            "INSERT INTO param_changes (id, airframe_label, report_id, changes_json, applied_by, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row["id"], airframe_label, report_id, json.dumps(changes), applied_by, note, row["created_at"]),
        )
        return row

    def for_airframe(self, airframe_label: str, limit: int = -1, before: Optional[dict] = None) -> list[dict]:
        """Newest first; with `limit` at most that many, with `before` only the ones after that
        change in the list. -1 is SQLite's own "no limit".

        @relation(LLR-API-093, LLR-API-123, scope=function)"""
        at, last_id = (before["created_at"], before["id"]) if before else (math.inf, "")
        # created_at <= ? lets the index skip the newer rows; the rest is for changes of the same moment
        rows = db.get().query(
            "SELECT * FROM param_changes WHERE airframe_label = ? AND created_at <= ? AND (created_at < ? OR id > ?)"
            " ORDER BY created_at DESC, id LIMIT ?",
            (airframe_label, at, at, last_id, limit),
        )
        return [_row(r) for r in rows]

    def get(self, airframe_label: str, change_id: str) -> Optional[dict]:
        """@relation(LLR-API-123, scope=function)"""
        r = db.get().query_one(
            "SELECT * FROM param_changes WHERE id = ? AND airframe_label = ?", (change_id, airframe_label))
        return _row(r) if r else None

    def save_verify(self, change_id: str, result: dict) -> None:
        """@relation(LLR-API-096, scope=function)"""
        db.get().execute("UPDATE param_changes SET verify_json = ? WHERE id = ?", (json.dumps(result), change_id))


param_change_store = ParamChangeStore()


def with_verification(airframe_label: str, changes: list[dict]) -> list[dict]:
    """The changes with a fresh `verify` block each.

    @relation(LLR-API-095, scope=function)"""
    out = []
    for ch in changes:
        before = job_store.flight(airframe_label, ch["report_id"])
        if before is None:
            # the source flight is gone (or was a duplicate upload): nothing to compare with
            out.append({**ch, "verify": pending()})
            continue
        after = job_store.next_flight(airframe_label, ch["created_at"], other_than=before.report_id)
        names = {c["name"] for c in ch["changes"]}
        out.append({**ch, "verify": verify(before, after, names)})
    return out


def refresh_pending(airframe_label: str) -> int:
    """After a tagged report lands: store the verification of changes that were still pending.

    @relation(LLR-API-096, scope=function)"""
    pending = []
    for r in db.get().query(
        "SELECT id, verify_json FROM param_changes WHERE airframe_label = ?", (airframe_label,)
    ):
        if r["verify_json"] is None or json.loads(r["verify_json"]).get("status") == "pending":
            pending.append(r["id"])
    if not pending:
        return 0
    changes = [ch for ch in param_change_store.for_airframe(airframe_label) if ch["id"] in pending]
    n = 0
    for ch in with_verification(airframe_label, changes):
        param_change_store.save_verify(ch["id"], ch["verify"])
        if ch["verify"]["status"] != "pending":
            n += 1
            logger.info(f"change {ch['id']} on its next flight: {ch['verify']['status']}")
    return n
