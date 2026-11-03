"""Authenticated task submission, case-scoped queries and immutable-output review."""

from typing import Annotated, Literal
from datetime import datetime
import re
import uuid

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.deps import CurrentUser
from app.taskflow.http_gateway import HttpTaskFlow, Scope


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            headers = {"Cache-Control": "no-store"}
            try:
                response = await original(request)
                response.headers.update(headers)
                return response
            except HTTPException as error:
                return JSONResponse(
                    status_code=error.status_code,
                    content={"detail": error.detail},
                    headers={**(error.headers or {}), **headers},
                )
            except RequestValidationError as error:
                # Do not echo raw invalid body values into a financial API error.
                detail = [
                    {k: e[k] for k in ["loc", "msg", "type"]} for e in error.errors()
                ]
                return JSONResponse(
                    status_code=422,
                    content=jsonable_encoder({"detail": detail}),
                    headers=headers,
                )
            except SQLAlchemyError:
                return JSONResponse(
                    status_code=503,
                    content={"detail": {"code": "identity_store_unavailable"}},
                    headers={**headers, "Retry-After": "1"},
                )

        return handler


router = APIRouter(route_class=PrivateRoute)


class ControlPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evidence_sha256: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    delta_raw: str = Field(pattern=r"^[0-9]{1,20}$")
    decimals: StrictInt = Field(ge=0, le=18)
    policy_version: str = Field(min_length=1, max_length=80)
    template_version: str = Field(min_length=1, max_length=80)
    model_config_version: str = Field(min_length=1, max_length=80)

    @field_validator("delta_raw")
    @classmethod
    def u64(cls, value):
        if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) > 2**64 - 1:
            raise ValueError("amount exceeds u64")
        return value


class SubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    payload: ControlPayload
    budget_seconds: StrictInt = Field(default=300, ge=1, le=300)
    max_attempts: StrictInt = Field(default=3, ge=1, le=3)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("review reason is required")
        return value


class TaskSummary(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID
    state: Literal[
        "queued",
        "running",
        "retry_wait",
        "failed",
        "review_pending",
        "approved",
        "rejected",
        "publishing",
        "uncertain",
        "completed",
    ]
    attempt: int
    max_attempts: int
    created_at: datetime
    next_run: datetime
    work_deadline: datetime
    output_hash: str | None
    reviewed_hash: str | None
    reviewer_id: str | None
    error_code: str | None


class SubmitResponse(TaskSummary):
    reused: bool


class Artifact(BaseModel):
    hash: str
    body: dict
    produced_at: datetime


class TaskDetail(TaskSummary):
    artifact: Artifact | None


class TaskPage(BaseModel):
    items: list[TaskSummary]
    next_cursor: uuid.UUID | None


class Event(BaseModel):
    sequence: int
    actor_id: str
    kind: str
    body: dict
    recorded_at: datetime


class EventPage(BaseModel):
    items: list[Event]
    next_cursor: int | None


class ReviewResponse(BaseModel):
    outcome: Literal["accepted", "duplicate"]
    task: TaskSummary


def scope(user, case_id, capability):
    return Scope(user.id, case_id, capability)


@router.post("", status_code=202, response_model=SubmitResponse)
def submit(
    case_id: uuid.UUID,
    body: SubmitRequest,
    user: CurrentUser,
    response: Response,
    idempotency_key: Annotated[
        str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    ],
):
    result = HttpTaskFlow().submit(
        scope(user, case_id, "submit"), idempotency_key, body
    )
    response.status_code = 200 if result["reused"] else 202
    response.headers["Location"] = f"/api/v1/cases/{case_id}/task-flow/{result['id']}"
    return result


@router.get("", response_model=TaskPage)
def listing(
    case_id: uuid.UUID,
    user: CurrentUser,
    limit: int = Query(20, ge=1, le=50),
    after: uuid.UUID | None = None,
):
    return HttpTaskFlow().listing(scope(user, case_id, "read"), limit, after)


@router.get("/{task_id}", response_model=TaskDetail)
def detail(case_id: uuid.UUID, task_id: uuid.UUID, user: CurrentUser):
    return HttpTaskFlow().detail(scope(user, case_id, "read"), task_id)


@router.get("/{task_id}/events", response_model=EventPage)
def history(
    case_id: uuid.UUID,
    task_id: uuid.UUID,
    user: CurrentUser,
    limit: int = Query(50, ge=1, le=100),
    after: int = Query(0, ge=0),
):
    return HttpTaskFlow().history(scope(user, case_id, "read"), task_id, limit, after)


@router.post("/{task_id}/reviews", response_model=ReviewResponse)
def review(
    case_id: uuid.UUID, task_id: uuid.UUID, body: ReviewRequest, user: CurrentUser
):
    return HttpTaskFlow().review(scope(user, case_id, "review"), task_id, body)
