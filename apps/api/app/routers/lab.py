"""Лаборатория персоны: /personas/{id}/lab.

Прогоны, набор тестов, сравнение с утверждённой версией.
"""

from uuid import UUID

from fastapi import APIRouter, Header, Request
from sqlalchemy import select

from app import jobs
from app.ai import lab as skill
from app.deps import DB, CurrentUser, Principal
from app.errors import not_found
from app.models import LabRun, Persona, PersonaVersion
from app.rbac import Perm
from app.schemas import LabGroupOut, LabOverviewOut, LabRunOut
from app.services import personas as psvc

router = APIRouter(prefix="/personas", tags=["lab"])


def _persona(db: DB, p: CurrentUser, persona_id: UUID) -> Persona:
    p.require(Perm.PERSONA_READ_ALL)
    return psvc.visible_persona(db, p, persona_id)


def _out(db: DB, run: LabRun, p: Principal) -> LabRunOut:
    out = LabRunOut.model_validate(run)
    v = db.get(PersonaVersion, run.version_id)
    # Прогон актуален, пока содержимое его версии не менялось (в т.ч. после активации).
    out.is_current = v is not None and run.content_hash == v.content_hash
    out.version_label = v.label if v else None
    return LabRunOut.model_validate({**out.model_dump(), **jobs.project_run(run, p)})


@router.get("/{persona_id}/lab", response_model=LabOverviewOut)
def overview(persona_id: UUID, db: DB, p: CurrentUser) -> LabOverviewOut:
    persona = _persona(db, p, persona_id)
    runs = db.scalars(
        select(LabRun)
        .where(LabRun.persona_id == persona.id)
        .order_by(LabRun.created_at.desc())
        .limit(10)
    ).all()
    baseline = None
    if persona.active_version_id:
        b = db.scalar(
            select(LabRun)
            .where(LabRun.version_id == persona.active_version_id, LabRun.status == "done")
            .order_by(LabRun.finished_at.desc())
        )
        baseline = _out(db, b, p) if b else None
    return LabOverviewOut(
        suite_version=skill.SUITE_VERSION,
        groups=[
            LabGroupOut(
                key=g.key,
                title=g.title,
                goal=g.goal,
                cases=[{"key": c.key, "prompt": c.prompt} for c in skill.SUITE if c.group == g.key],
            )
            for g in skill.GROUPS.values()
        ],
        runs=[_out(db, r, p) for r in runs],
        baseline=baseline,
    )


@router.post("/{persona_id}/lab/runs", response_model=LabRunOut, status_code=202)
def start(
    persona_id: UUID,
    db: DB,
    p: CurrentUser,
    request: Request,
    _intent_key: UUID | None = Header(None, alias="Idempotency-Key"),
) -> LabRunOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    run = jobs.start(db, p, request, "lab", persona)
    assert isinstance(run, LabRun)
    return _out(db, run, p)


@router.get("/{persona_id}/lab/runs/{run_id}", response_model=LabRunOut)
def get_run(persona_id: UUID, run_id: UUID, db: DB, p: CurrentUser) -> LabRunOut:
    persona = _persona(db, p, persona_id)
    run = db.get(LabRun, run_id)
    if run is None or run.persona_id != persona.id:
        raise not_found("Прогон лаборатории")
    return _out(db, run, p)
