"""
Tune, fly, verify: record a parameter change applied after a flight, then see
whether the airframe's next flight shows it working. Both routes need the
airframe's X-Airframe-Token.

@relation(LLR-API-045, LLR-API-046, LLR-API-047, LLR-API-123, scope=file)
"""

import re
from typing import Literal, Optional, Union

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from api.param_changes import param_change_store, pending, with_verification
from api.routers.trends import MAX_PAGE
from api.security import check_airframe_token
from api.storage import JobStatus, job_store, normalise_airframe_label

router = APIRouter(tags=["Airframe"])

AUTH_RESPONSES = {
    401: {"description": "Token missing, or airframe not claimed yet"},
    403: {"description": "Wrong token"},
}

# PX4 and ArduPilot names are at most 16 chars; a bit of slack for other stacks
_PARAM_NAME = re.compile(r"^[A-Za-z0-9_]{1,32}$")


class ParamChange(BaseModel):
    name: str
    from_value: Optional[float] = None
    to_value: float

    @field_validator("name")
    @classmethod
    def _check_name(cls, v):
        if not _PARAM_NAME.match(v):
            raise ValueError("parameter names are letters, digits and _ (32 at most)")
        return v


class ChangeBody(BaseModel):
    report_id: str = Field(min_length=1, max_length=64)
    changes: list[ParamChange] = Field(min_length=1, max_length=50)
    applied_by: Literal["user", "uaop"] = "user"
    note: Optional[str] = Field(None, max_length=500)


def _label_or_400(label: str) -> str:
    """@relation(LLR-API-046, scope=function)"""
    normalised = normalise_airframe_label(label)
    if not normalised:
        raise HTTPException(status_code=400, detail="Invalid airframe label.")
    return normalised


@router.post("/airframe/{label}/changes", status_code=201, summary="Record applied parameter changes",
             responses={**AUTH_RESPONSES, 400: {"description": "report_id isn't a finished flight of this airframe"}})
def add_change(label: str, body: ChangeBody, x_airframe_token: Optional[str] = Header(None)) -> dict:
    normalised = _label_or_400(label)
    check_airframe_token(normalised, x_airframe_token)

    job = job_store.get(body.report_id)
    if job is None or job.status != JobStatus.COMPLETE or job.airframe_label != normalised:
        raise HTTPException(status_code=400, detail="report_id must be a finished flight tagged with this airframe.")

    row = param_change_store.add(
        normalised, body.report_id,
        [c.model_dump() for c in body.changes],
        body.applied_by, body.note,
    )
    # recorded just now, so there's no later flight yet
    return {**row, "verify": pending()}


@router.get("/airframe/{label}/changes", summary="Applied parameter changes and whether they worked",
            responses=AUTH_RESPONSES)
def list_changes(
    label: str,
    limit: Optional[int] = Query(None, ge=1, le=MAX_PAGE),
    before: Optional[str] = Query(None, max_length=64),
    x_airframe_token: Optional[str] = Header(None),
) -> Union[list[dict], dict]:
    """Newest first. `verify.status` is pending until a later tagged flight exists, then
    improved, unchanged, worse or mixed.

    With `limit` the answer is an object: the newest that many as `changes`, and `has_more`
    says whether there are older ones. Pass the last `id` you got as `before` to fetch them."""
    normalised = _label_or_400(label)
    check_airframe_token(normalised, x_airframe_token)

    if limit is None:
        if before is not None:
            raise HTTPException(status_code=400, detail="before needs a limit.")
        return with_verification(normalised, param_change_store.for_airframe(normalised))

    last = None
    if before is not None:
        last = param_change_store.get(normalised, before)
        if last is None:
            raise HTTPException(status_code=400, detail="before must be the id of a change of this airframe.")
    changes = param_change_store.for_airframe(normalised, limit + 1, last)   # one extra tells if there are more
    return {
        "airframe_label": normalised,
        "changes": with_verification(normalised, changes[:limit]),
        "has_more": len(changes) > limit,
    }
