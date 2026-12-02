"""Studio endpoints for preparing and explicitly applying a profile draft."""

import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import Field

from app import jobs
from app.ai import persona_profile as profile
from app.ai.skill_registry import RunSnapshot
from app.deps import DB, CurrentUser
from app.models import BackgroundJob, SkillRun
from app.routers.skills import Body, IntentKey
from app.schemas import OperationView
from app.services import profiles, skills

router = APIRouter(prefix="/personas", tags=["persona-profile"])


class ReviewIn(Body):
    expected_revision: int = Field(ge=1, strict=True)
    sections: list[str] | None = Field(default=None, min_length=1, max_length=9)


class StartIn(ReviewIn):
    version_id: UUID
    skill_draft_revision: int | None = Field(default=None, ge=1, strict=True)


class ProfileRunOut(Body):
    id: UUID
    persona_id: UUID
    version_id: UUID
    base_revision: int
    sections: tuple[str, ...]
    protected_paths: tuple[str, ...]
    skill_version: str
    skill_draft_revision: int | None
    definition_digest: str
    input_digest: str
    requested_model: str
    model: str | None
    result: profile.ProfileResult | None
    review: profiles.Review | None
    operation: OperationView | None
    status: str
    error: str | None
    created_at: datetime
    finished_at: datetime | None
    confirmed_cost_rub: str
    cost_uncertain: bool


def _out(
    db: DB,
    run: SkillRun,
    p: CurrentUser,
    *,
    spend: tuple[Decimal, bool] | None = None,
    operations: dict[UUID, BackgroundJob] | None = None,
) -> ProfileRunOut:
    data = profiles.context(run)
    snapshot = RunSnapshot.model_validate(run.snapshot)
    amount, uncertain = spend if spend is not None else skills.run_spend(db, [run.id])[run.id]
    return ProfileRunOut.model_validate(
        {
            "id": run.id,
            "persona_id": data.persona_id,
            "version_id": data.version_id,
            "base_revision": data.base_revision,
            "sections": data.sections,
            "protected_paths": data.protected_paths,
            "skill_version": snapshot.version,
            "skill_draft_revision": snapshot.draft_revision,
            "definition_digest": snapshot.definition.digest(),
            "input_digest": run.input_digest,
            "requested_model": snapshot.model,
            "model": run.model,
            "result": profile.ProfileResult.model_validate_json(json.dumps(run.result))
            if run.result
            else None,
            "review": run.profile_review,
            "operation": None,
            "status": run.status,
            "error": run.error,
            "created_at": run.created_at,
            "finished_at": run.finished_at,
            "confirmed_cost_rub": format(amount, "f"),
            "cost_uncertain": uncertain,
            **jobs.project_run(run, p, operations=operations),
        }
    )


@router.post("/{persona_id}/profile-runs", response_model=ProfileRunOut, status_code=202)
def start(
    persona_id: UUID,
    body: StartIn,
    db: DB,
    p: CurrentUser,
    request: Request,
    _intent_key: IntentKey,
) -> ProfileRunOut:
    run = profiles.start(
        db,
        p,
        request,
        persona_id,
        body.version_id,
        body.expected_revision,
        body.sections,
        body.skill_draft_revision,
    )
    return _out(db, run, p)


@router.get("/{persona_id}/profile-runs", response_model=list[ProfileRunOut])
def history(
    persona_id: UUID,
    db: DB,
    p: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ProfileRunOut]:
    runs = profiles.history(db, p, persona_id, limit, offset)
    ids = [run.id for run in runs]
    spend = skills.run_spend(db, ids)
    operations = jobs.latest_operations(db, skills.KIND, ids)
    return [_out(db, run, p, spend=spend[run.id], operations=operations) for run in runs]


@router.get("/{persona_id}/profile-runs/{run_id}", response_model=ProfileRunOut)
def detail(persona_id: UUID, run_id: UUID, db: DB, p: CurrentUser) -> ProfileRunOut:
    return _out(db, profiles.visible_run(db, p, persona_id, run_id), p)


@router.post("/{persona_id}/profile-runs/{run_id}/apply", response_model=profiles.Review)
def apply(
    persona_id: UUID,
    run_id: UUID,
    body: ReviewIn,
    db: DB,
    p: CurrentUser,
    request: Request,
) -> profiles.Review:
    return profiles.apply(db, p, request, persona_id, run_id, body.expected_revision, body.sections)
