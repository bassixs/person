"""Проверка целостности и «светофор»: /personas/{id}/validations, /personas/{id}/consistency.

Читать — тем, кто видит черновики; запускать и превращать замечания в предложения —
тем, кто их правит.
"""

from uuid import UUID

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app import jobs
from app.deps import DB, CurrentUser, Principal
from app.errors import ApiError, not_found
from app.models import Persona, PersonaVersion, ValidationIssue, ValidationRun
from app.rbac import Perm
from app.schemas import (
    OperationView,
    ProposalApiOut,
    SignalOut,
    ValidationRunOut,
    ValidationStartIn,
)
from app.services import personas as psvc
from app.services import proposals
from app.services import validation as vsvc

router = APIRouter(prefix="/personas", tags=["validation"])


def _persona(db: DB, p: CurrentUser, persona_id: UUID) -> Persona:
    p.require(Perm.PERSONA_READ_ALL)
    return psvc.visible_persona(db, p, persona_id)


def _out(run: ValidationRun, p: Principal) -> ValidationRunOut:
    out = ValidationRunOut.model_validate(run)
    # Проверка актуальна, пока содержимое её версии не менялось (в т.ч. после активации).
    v = object_session_version(run)
    out.is_current = v is not None and run.content_hash == v.content_hash
    return ValidationRunOut.model_validate({**out.model_dump(), **jobs.project_run(run, p)})


def object_session_version(run: ValidationRun) -> PersonaVersion | None:
    from sqlalchemy.orm import object_session

    s = object_session(run)
    return s.get(PersonaVersion, run.version_id) if s is not None else None


@router.get("/{persona_id}/validations", response_model=list[ValidationRunOut])
def list_runs(persona_id: UUID, db: DB, p: CurrentUser) -> list[ValidationRunOut]:
    persona = _persona(db, p, persona_id)
    runs = db.scalars(
        select(ValidationRun)
        .where(ValidationRun.persona_id == persona.id)
        .order_by(ValidationRun.created_at.desc())
        .limit(20)
    ).all()
    return [_out(r, p) for r in runs]


@router.post("/{persona_id}/validations", response_model=ValidationRunOut, status_code=202)
def start_run(
    persona_id: UUID,
    body: ValidationStartIn,
    db: DB,
    p: CurrentUser,
    request: Request,
    _intent_key: UUID | None = Header(None, alias="Idempotency-Key"),
) -> ValidationRunOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    run = jobs.start(db, p, request, "validation", persona, body.kind)
    assert isinstance(run, ValidationRun)
    return _out(run, p)


@router.get("/{persona_id}/validations/{run_id}", response_model=ValidationRunOut)
def get_run(persona_id: UUID, run_id: UUID, db: DB, p: CurrentUser) -> ValidationRunOut:
    persona = _persona(db, p, persona_id)
    run = db.get(ValidationRun, run_id)
    if run is None or run.persona_id != persona.id:
        raise not_found("Проверка")
    return _out(run, p)


@router.post(
    "/{persona_id}/validations/{run_id}/issues/{issue_id}/propose",
    response_model=ProposalApiOut,
    status_code=201,
)
def propose_fix(
    persona_id: UUID, run_id: UUID, issue_id: UUID, db: DB, p: CurrentUser, request: Request
):
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    jobs.lock_persona(db, persona)
    issue = db.get(ValidationIssue, issue_id)
    if issue is None or issue.run_id != run_id:
        raise not_found("Замечание")
    run = db.get(ValidationRun, run_id)
    if run is None or run.persona_id != persona.id:
        raise not_found("Проверка")
    pr = vsvc.propose_fix(db, p, persona, issue, request)
    db.commit()
    db.refresh(pr)
    return pr


@router.get("/{persona_id}/consistency", response_model=SignalOut)
def consistency(persona_id: UUID, db: DB, p: CurrentUser) -> SignalOut:
    """«Светофор» для текущего черновика; читает сохранённый результат."""
    persona = _persona(db, p, persona_id)
    version = db.scalar(
        select(PersonaVersion).where(
            PersonaVersion.persona_id == persona.id, PersonaVersion.state == "draft"
        )
    )
    if version is None:
        return SignalOut(status="unavailable")
    sig = vsvc.current_signal(db, version)
    job = jobs.signal_operation(db, version)
    operation_fields = jobs.operation_fields(db, p, job)
    operation = OperationView.model_validate(operation_fields) if operation_fields else None
    if operation and operation.state in ("unknown", "failed"):
        return SignalOut(
            status="ready", level="error", content_hash=version.content_hash, operation=operation
        )
    if sig is None:
        if operation and operation.state in ("queued", "running", "retry"):
            return SignalOut(
                status="pending", content_hash=version.content_hash, operation=operation
            )
        return SignalOut(
            status="unavailable", operation=operation, content_hash=version.content_hash
        )
    return SignalOut(
        operation=operation,
        status="ready",
        level=sig.level,  # type: ignore[arg-type]
        p_conflict=sig.p_conflict,
        severity=sig.severity,
        model=sig.model,
        content_hash=sig.content_hash,
    )


class ReportFixes(BaseModel):
    expected_revision: int = Field(ge=1)
    issue_ids: list[UUID] = Field(min_length=1, max_length=30)


@router.post("/{persona_id}/validations/{run_id}/apply-fixes")
def apply_fixes(
    persona_id: UUID, run_id: UUID, body: ReportFixes, db: DB, p: CurrentUser, request: Request
) -> dict[str, int]:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    draft = jobs.persona_draft(db, persona)
    run = db.get(ValidationRun, run_id)
    if run is None or run.persona_id != persona.id:
        raise not_found("Проверка")
    if run.status != "done" or run.version_id != draft.id or run.content_hash != draft.content_hash:
        raise ApiError(409, "run_outdated", "Паспорт изменился после проверки.")
    issues = db.scalars(
        select(ValidationIssue)
        .where(
            ValidationIssue.run_id == run.id,
            ValidationIssue.id.in_(body.issue_ids),
            ValidationIssue.severity != "info",
        )
        .order_by(ValidationIssue.id)
    ).all()
    if len(issues) != len(body.issue_ids):
        raise ApiError(409, "invalid_selection", "Проверьте выбранные замечания.")
    changes = [vsvc.propose_fix(db, p, persona, issue, request) for issue in issues]
    version = proposals.accept_report(
        db, p, persona, draft, changes, body.expected_revision, request
    )
    result = {"revision": version.revision, "applied": len(changes)}
    jobs.commit(db)
    return result
