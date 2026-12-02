"""Интервью и очередь предложений ИИ: /personas/{id}/interviews, /personas/{id}/proposals (ТЗ §6).

Читать — всем, кто видит черновики; запускать интервью и решать по предложениям — тем, кто правит
черновики (editor, author — решение владельца Q-002). Активация здесь не затрагивается.
"""

from collections.abc import Callable
from inspect import signature
from typing import Literal, TypeVar
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import select

from app import jobs
from app.ai.paid_steps import PaidStepStopped
from app.deps import DB, CurrentUser
from app.errors import ApiError, not_found
from app.models import ChangeProposal, InterviewSession, Persona
from app.rbac import Perm
from app.schemas import (
    AcceptIn,
    DecisionOut,
    DeepenIn,
    FieldSuggestionsIn,
    FieldSuggestionsOut,
    InterviewOut,
    ProposalApiOut,
    RejectIn,
    RoundIn,
    RoundOut,
)
from app.services import field_suggestions as fsvc
from app.services import interviews as isvc
from app.services import personas as psvc
from app.services import proposals as prsvc
from app.services.validation import schedule_signal

router = APIRouter(prefix="/personas", tags=["persona-ai"])


def _persona(db: DB, p: CurrentUser, persona_id: UUID) -> Persona:
    p.require(Perm.PERSONA_READ_ALL)
    return psvc.visible_persona(db, p, persona_id)


def _session(db: DB, persona: Persona, sid: UUID) -> InterviewSession:
    s = db.get(InterviewSession, sid)
    if s is None or s.persona_id != persona.id:
        raise not_found("Интервью")
    return s


def _proposal(db: DB, persona: Persona, prid: UUID) -> ChangeProposal:
    pr = db.get(ChangeProposal, prid)
    if pr is None or pr.persona_id != persona.id:
        raise not_found("Предложение")
    return pr


InterviewResponse = TypeVar("InterviewResponse", bound=BaseModel)


def _direct_action(
    db: DB,
    p: CurrentUser,
    request: Request,
    *,
    scope: str,
    action: str,
    payload: dict,
    response_type: type[InterviewResponse],
    execute: Callable[[], InterviewResponse],
) -> InterviewResponse:
    fingerprint = jobs.digest(payload)
    intent = jobs.request_intent(request, p, payload)
    key = (
        intent.key
        if intent
        else uuid5(NAMESPACE_URL, f"{p.user.id}:{scope}:{action}:{fingerprint}")
    )
    try:
        with jobs.direct_paid_context(
            actor_id=p.user.id,
            scope_key=scope,
            input_digest=fingerprint,
            intent_key=key,
            action_key=action,
        ) as context:
            # Release the caller transaction before the context manager consults E-040 on error.
            try:
                result = execute()
                jobs.complete_direct_action(db, context, response=result.model_dump(mode="json"))
                db.commit()
            except Exception:
                db.rollback()
                raise
            return result
    except jobs.DirectReplay as replay:
        return response_type.model_validate(replay.response)
    except PaidStepStopped as exc:
        code = exc.reason_code
        if code in {
            "ai_budget_exhausted",
            "ai_budget_uncertain",
            "ai_price_unavailable",
            "ai_budget_not_configured",
            "payment_outcome_unknown",
        }:
            raise ApiError(409, code, "Платный вызов не допущен") from exc
        raise ApiError(409, "operation_changed", "Действие не завершилось") from exc


# ---------- Интервью ----------


@router.get("/{persona_id}/interviews", response_model=list[InterviewOut])
def list_interviews(persona_id: UUID, db: DB, p: CurrentUser) -> list[InterviewSession]:
    persona = _persona(db, p, persona_id)
    return list(
        db.scalars(
            select(InterviewSession)
            .where(InterviewSession.persona_id == persona.id)
            .order_by(InterviewSession.created_at.desc())
            .limit(20)
        ).all()
    )


@router.post("/{persona_id}/interviews", response_model=InterviewOut, status_code=201)
def start_interview(persona_id: UUID, db: DB, p: CurrentUser, request: Request) -> InterviewOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    if jobs.legacy_test_inline():
        session = isvc.start(db, p, persona, request)
        db.commit()
        return InterviewOut.model_validate(session)

    version = jobs.persona_draft(db, persona)
    if not request.headers.get("Idempotency-Key"):
        active = isvc.active_session(db, persona)
        if active is not None and active.version_id == version.id:
            return InterviewOut.model_validate(active)

    predecessor = db.scalar(
        select(InterviewSession.id)
        .where(
            InterviewSession.persona_id == persona.id,
            InterviewSession.version_id == version.id,
            InterviewSession.status == "completed",
        )
        .order_by(InterviewSession.completed_at.desc(), InterviewSession.id.desc())
        .limit(1)
    )

    def execute() -> InterviewOut:
        jobs.lock_persona(db, persona)
        if jobs.persona_draft(db, persona).id != version.id:
            raise ApiError(409, "operation_changed", "Черновик интервью изменился")
        return InterviewOut.model_validate(isvc.start(db, p, persona, request))

    return _direct_action(
        db,
        p,
        request,
        scope=f"interview-start:{persona.id}",
        action=f"{version.id}:{predecessor}",
        payload={},
        response_type=InterviewOut,
        execute=execute,
    )


@router.get("/{persona_id}/interviews/{sid}", response_model=InterviewOut)
def get_interview(persona_id: UUID, sid: UUID, db: DB, p: CurrentUser) -> InterviewSession:
    return _session(db, _persona(db, p, persona_id), sid)


@router.post("/{persona_id}/interviews/{sid}/rounds", response_model=RoundOut)
def submit_round(
    persona_id: UUID, sid: UUID, body: RoundIn, db: DB, p: CurrentUser, request: Request
) -> RoundOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    jobs.lock_persona(db, persona)
    s = _session(db, persona, sid)
    rounds_by_question = {question.id: question.round_no for question in s.questions}
    answer_rounds = {rounds_by_question.get(answer.question_id) for answer in body.answers}
    if len(answer_rounds) != 1 or None in answer_rounds:
        raise ApiError(422, "answers_invalid", "Ответы должны относиться к одному раунду")
    expected = next(iter(answer_rounds))

    def execute() -> RoundOut:
        if s.rounds != expected:
            raise ApiError(409, "operation_changed", "Раунд интервью изменился")
        created = isvc.submit_round(
            db,
            p,
            persona,
            s,
            [isvc.AnswerIn(a.question_id, a.kind, a.text) for a in body.answers],
            finish=body.finish,
            request=request,
        )
        return RoundOut(interview=InterviewOut.model_validate(s), proposals_created=len(created))

    if jobs.legacy_test_inline():
        result = execute()
        db.commit()
        return result
    payload = body.model_dump(mode="json")
    payload["answers"].sort(key=lambda answer: answer["question_id"])
    return _direct_action(
        db,
        p,
        request,
        scope=f"interview-round:{s.id}",
        action=str(expected),
        payload=payload,
        response_type=RoundOut,
        execute=execute,
    )


@router.post("/{persona_id}/interviews/{sid}/complete", response_model=InterviewOut)
def complete_interview(
    persona_id: UUID, sid: UUID, db: DB, p: CurrentUser, request: Request
) -> InterviewSession:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    s = _session(db, persona, sid)
    isvc.complete(db, p, s, request)
    db.commit()
    db.refresh(s)
    return s


# ---------- Предложения ----------


@router.get("/{persona_id}/proposals", response_model=list[ProposalApiOut])
def list_proposals(
    persona_id: UUID,
    db: DB,
    p: CurrentUser,
    status: Literal["pending", "accepted", "rejected", "stale", "all"] = Query(default="pending"),
) -> list[ChangeProposal]:
    persona = _persona(db, p, persona_id)
    stmt = select(ChangeProposal).where(ChangeProposal.persona_id == persona.id)
    if status != "all":
        stmt = stmt.where(ChangeProposal.status == status)
    return list(db.scalars(stmt.order_by(ChangeProposal.created_at.desc()).limit(200)).all())


class ProposalListOut(BaseModel):
    items: list[ProposalApiOut]


@router.post("/{persona_id}/proposals/deepen", response_model=list[ProposalApiOut], status_code=201)
def deepen(
    persona_id: UUID, body: DeepenIn, db: DB, p: CurrentUser, request: Request
) -> list[ProposalApiOut]:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)

    def execute() -> ProposalListOut:
        created = isvc.deepen(db, p, persona, body.section, request)
        db.flush()
        return ProposalListOut(items=[ProposalApiOut.model_validate(item) for item in created])

    if jobs.legacy_test_inline():
        result = execute()
        db.commit()
        return result.items
    version = jobs.persona_draft(db, persona)
    result = _direct_action(
        db,
        p,
        request,
        scope=f"persona-deepen:{persona.id}",
        action=f"{version.id}:{version.revision}:{body.section}",
        payload=body.model_dump(mode="json"),
        response_type=ProposalListOut,
        execute=execute,
    )
    return result.items


@router.post("/{persona_id}/proposals/{prid}/accept", response_model=DecisionOut)
def accept(
    persona_id: UUID, prid: UUID, body: AcceptIn, db: DB, p: CurrentUser, request: Request
) -> DecisionOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    jobs.lock_persona(db, persona)
    pr = _proposal(db, persona, prid)
    try:
        version = prsvc.accept(
            db,
            p,
            persona,
            pr,
            expected_revision=body.expected_revision,
            value=body.value,
            certainty=body.certainty,
            note=body.note,
            request=request,
        )
    except Exception:
        # Если предложение успело устареть — фиксируем это, а не откатываем.
        if pr.status == "stale":
            db.commit()
        else:
            db.rollback()
        raise
    jobs.record_signal(db, version, p.user.id)
    jobs.commit(db)
    if jobs.legacy_test_inline():
        schedule_signal(version, p.user.id)
    db.refresh(pr)
    return DecisionOut(
        proposal=ProposalApiOut.model_validate(pr),
        revision=version.revision,
        content_hash=version.content_hash,
    )


@router.post("/{persona_id}/field-suggestions", response_model=FieldSuggestionsOut)
def field_suggestions(
    persona_id: UUID,
    body: FieldSuggestionsIn,
    db: DB,
    p: CurrentUser,
    request: Request,
    generate: bool = False,
) -> FieldSuggestionsOut:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)

    def execute(**options: bool) -> FieldSuggestionsOut:
        items, message, context_hash = fsvc.suggest(
            db,
            p,
            persona,
            body.version_id,
            body.expected_revision,
            body.field_path,
            body.passport,
            request,
            **options,
        )
        db.flush()
        return FieldSuggestionsOut(
            proposals=[ProposalApiOut.model_validate(item) for item in items],
            message=message,
            context_hash=context_hash,
        )

    if jobs.legacy_test_inline():
        result = execute()
        db.commit()
        return result
    if "generate" not in signature(fsvc.suggest).parameters:
        raise ApiError(503, "suggestions_unavailable", "Подсказки временно недоступны")
    if not generate:
        return execute(generate=False)
    payload = body.model_dump(mode="json")
    jobs.request_intent(request, p, payload, required=True)
    return _direct_action(
        db,
        p,
        request,
        scope=f"field-suggestions:{persona.id}",
        action=jobs.digest(payload),
        payload=payload,
        response_type=FieldSuggestionsOut,
        execute=execute,
    )


@router.post("/{persona_id}/proposals/{prid}/reject", response_model=ProposalApiOut)
def reject(
    persona_id: UUID, prid: UUID, body: RejectIn, db: DB, p: CurrentUser, request: Request
) -> ChangeProposal:
    persona = _persona(db, p, persona_id)
    p.require(Perm.PERSONA_EDIT)
    jobs.lock_persona(db, persona)
    pr = _proposal(db, persona, prid)
    prsvc.reject(db, p, pr, note=body.note, request=request)
    db.commit()
    db.refresh(pr)
    return pr
