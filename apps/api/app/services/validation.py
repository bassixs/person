"""Проверка целостности паспорта и «светофор» согласованности (PROJECT_CONTEXT §7.2, ТЗ §3).

- Проверка (ValidationRun) действительна только для своего content_hash:
  после правки она устаревает.
- kind=check — обычная проверка (`LLM_MODEL_CHECK`), kind=final — финальная перед активацией
  (`LLM_MODEL_FINAL`, решение владельца E-028). Барьер активации учитывает только final.
- «Светофор» — быстрая подсказка Decisions API после каждого изменения; активацию не блокирует.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from uuid import UUID

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, jobs
from app.ai import interviewer as iv
from app.ai import report_rules
from app.ai import validator as skill
from app.ai.client import SkillCall, llm_configured, run_skill
from app.ai.decisions import DecisionsUnavailable, decide, decisions_configured
from app.ai.paid_steps import (
    PaidStepStopped,
    background_execution,
    complete_background,
    fence_background,
    paid_unit,
)
from app.config import get_settings, model_for
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError
from app.models import (
    BackgroundJob,
    ChangeProposal,
    ConsistencySignal,
    Persona,
    PersonaSourceMaterial,
    PersonaVersion,
    ValidationIssue,
    ValidationRun,
)
from app.passport import Passport
from app.services.proposals import get_path

# Задача, «зависшая» дольше этого (например, после перезапуска API), считается сорванной.
STUCK_AFTER = timedelta(minutes=10)


def _draft(db: Session, persona: Persona) -> PersonaVersion:
    if persona.status == "archived":
        raise ApiError(409, "persona_archived", "Личность в архиве")
    v = db.scalar(
        select(PersonaVersion).where(
            PersonaVersion.persona_id == persona.id, PersonaVersion.state == "draft"
        )
    )
    if v is None:
        raise ApiError(409, "no_draft", "Проверяется черновик: создайте новую версию")
    return v


def validation_model(kind: str) -> str | None:
    """Проверка паспорта использует основную модель, финал — только назначенную."""
    return model_for("final") if kind == "final" else get_settings().llm_model


def validation_rules_version(version: PersonaVersion) -> str:
    adapter = studio_checks(version)
    return str(adapter.VALIDATION_RULES_V2) if adapter else report_rules.VALIDATION_RULES_VERSION


def studio_checks(version: PersonaVersion) -> ModuleType | None:
    if version.schema_version == 1:
        return None
    module = "app.ai.profile_checks"
    if find_spec(module) is None:
        raise ApiError(503, "passport_v2_checks_unavailable", "Проверка паспорта v2 недоступна")
    return import_module(module)


def _context(db: Session, persona: Persona, version: PersonaVersion) -> str:
    legend = db.scalar(
        select(PersonaSourceMaterial.content).where(
            PersonaSourceMaterial.persona_id == persona.id,
            PersonaSourceMaterial.kind == "original_legend",
        )
    )
    return iv.context_block(persona.display_name, Passport.model_validate(version.passport), legend)


def expire_stuck(db: Session, persona_id: UUID) -> None:
    limit = datetime.now(UTC) - STUCK_AFTER
    for r in db.scalars(
        select(ValidationRun).where(
            ValidationRun.persona_id == persona_id,
            ValidationRun.status.in_(("queued", "running")),
            ValidationRun.created_at < limit,
        )
    ).all():
        r.status = "failed"
        r.error = "Проверка прервана (сервер перезапускался). Запустите снова."
        r.finished_at = datetime.now(UTC)


def start(
    db: Session, p: Principal, persona: Persona, kind: str, request: Request | None = None
) -> ValidationRun:
    if kind not in ("check", "final"):
        raise ApiError(422, "invalid_kind", "Вид проверки: check или final")
    version = _draft(db, persona)
    model = validation_model(kind)
    if kind == "final" and not model:
        raise ApiError(503, "llm_not_configured", "Для финальной проверки задайте LLM_MODEL_FINAL.")
    if not llm_configured():
        raise ApiError(
            503, "llm_not_configured", "ИИ не подключён: проверка целостности недоступна."
        )
    busy = db.scalar(
        select(ValidationRun).where(
            ValidationRun.version_id == version.id,
            ValidationRun.content_hash == version.content_hash,
            ValidationRun.kind == kind,
            ValidationRun.status.in_(("queued", "running")),
        )
    )
    if busy is not None:
        return busy  # такая же проверка этого содержимого уже идёт
    run = ValidationRun(
        persona_id=persona.id,
        version_id=version.id,
        content_hash=version.content_hash,
        kind=kind,
        status="queued",
        model=model,
        started_by_id=p.user.id,
    )
    db.add(run)
    db.flush()
    audit.record(
        db,
        actor_id=p.user.id,
        action="persona.validation_start",
        entity_type="persona_version",
        entity_id=version.id,
        entity_version=version.label,
        details={"run_id": str(run.id), "kind": kind, "content_hash": version.content_hash},
        request=request,
    )
    return run


def execute(run_id: UUID) -> None:
    """Фоновая часть: вызывает модель и сохраняет отчёт. Своя сессия БД."""
    execution = background_execution("validation")
    with session_factory()() as db:
        fence_background(db, execution, run_id)
        run = db.get(ValidationRun, run_id)
        if run is None or run.status != "queued":
            return
        run.status = "running"
        db.commit()
        persona = db.get(Persona, run.persona_id)
        version = db.get(PersonaVersion, run.version_id)
        assert persona is not None and version is not None
        try:
            if version.content_hash != run.content_hash:
                raise ApiError(409, "content_changed", "Паспорт изменился до начала проверки")
            requested_model = run.model
            provider = report_rules.provider_id()
            final = run.kind == "final"
            if final and (not run.model or run.model != model_for("final")):
                raise ApiError(503, "llm_not_configured", "Настройка финальной модели изменилась.")
            adapter = studio_checks(version)
            rules = validation_rules_version(version)
            context = _context(db, persona, version)
            if adapter is not None:
                context = adapter.extend_context(context, version.passport)
            with paid_unit("validation", run.kind, schema_version=rules):
                result, model = run_skill(
                    SkillCall(
                        skill=skill.SKILL,
                        version=adapter.VALIDATION_VERSION if adapter else skill.VERSION,
                        system=adapter.VALIDATION_SYSTEM if adapter else skill.SYSTEM,
                        user=skill.prompt(context),
                        actor_id=run.started_by_id,
                        entity_type="persona",
                        entity_id=str(persona.id),
                        model=run.model,
                        require_model_match=final,
                    ),
                    adapter.ValidationOutV2 if adapter else skill.ValidationOut,
                )
        except ApiError as e:
            if execution is not None:
                reason = "input_changed" if e.code == "content_changed" else "operation_failed"
                raise PaidStepStopped(reason) from None
            run.status = "failed"
            run.error = e.message
            run.finished_at = datetime.now(UTC)
            db.commit()
            return
        fence_background(db, execution, run_id)
        db.refresh(run)
        if run.status != "running":
            return
        for i, it in enumerate(result.issues):
            run.issues.append(
                ValidationIssue(
                    position=i,
                    severity=it.severity,
                    severity_rank=skill.SEVERITY_RANK[it.severity],
                    kind=it.kind,
                    title=it.title,
                    explanation=it.explanation,
                    field_paths=it.field_paths,
                    suggestion=it.suggestion,
                    fix_field_path=it.fix.field_path if it.fix else None,
                    fix_value=it.fix.value if it.fix else None,
                )
            )
        run.critical_count = sum(1 for x in result.issues if x.severity == "critical")
        run.warning_count = sum(1 for x in result.issues if x.severity == "warning")
        run.info_count = sum(1 for x in result.issues if x.severity == "info")
        run.summary = result.summary or None
        run.model = model or run.model
        run.status = "done"
        run.finished_at = datetime.now(UTC)
        audit.record(
            db,
            actor_id=run.started_by_id,
            action="persona.validation_done",
            entity_type="persona_version",
            entity_id=version.id,
            entity_version=version.label,
            details={
                "run_id": str(run.id),
                "kind": run.kind,
                "content_hash": run.content_hash,
                "version_id": str(version.id),
                "validation_rules_version": rules,
                **(
                    {
                        "provider_id": provider,
                        "requested_model": requested_model,
                        "actual_model": model,
                    }
                    if final
                    else {}
                ),
                "critical": run.critical_count,
                "warning": run.warning_count,
                "model": run.model,
            },
        )
        complete_background(db, execution)


def schedule(run: ValidationRun) -> None:
    jobs.submit(execute, run.id)


def propose_fix(
    db: Session, p: Principal, persona: Persona, issue: ValidationIssue, request: Request | None
) -> ChangeProposal:
    """Исправление из отчёта → обычное предложение в очереди (решает редактор)."""
    db.refresh(issue, with_for_update=True)
    if issue.proposal_id is not None:
        existing = db.get(ChangeProposal, issue.proposal_id)
        if existing is not None:
            return existing
    if not issue.fix_field_path:
        raise ApiError(409, "no_fix", "У этого замечания нет готового исправления")
    run = db.get(ValidationRun, issue.run_id)
    version = _draft(db, persona)
    assert run is not None
    db.refresh(version, with_for_update={"of": PersonaVersion})
    if (
        run.status != "done"
        or run.version_id != version.id
        or version.state != "draft"
        or run.content_hash != version.content_hash
    ):
        raise ApiError(409, "run_outdated", "Паспорт изменился. Проверьте его заново.")
    passport = Passport.model_validate(version.passport)
    before = get_path(passport, issue.fix_field_path)
    pr = ChangeProposal(
        persona_id=persona.id,
        version_id=version.id,
        origin="validation",
        field_path=issue.fix_field_path,
        before_value=before,
        proposed_value=issue.fix_value,
        proposed_certainty="hypothesis",
        rationale=f"{issue.title}. {issue.explanation}"[:1500],
        related_paths=[x for x in issue.field_paths if x != issue.fix_field_path],
        base_content_hash=version.content_hash,
        status="pending",
        generator={"skill": skill.SKILL, "version": skill.VERSION, "model": run.model},
        created_by_id=p.user.id,
    )
    db.add(pr)
    db.flush()
    issue.proposal_id = pr.id
    audit.record(
        db,
        actor_id=p.user.id,
        action="persona.validation_fix_proposed",
        entity_type="persona_version",
        entity_id=version.id,
        entity_version=version.label,
        details={"issue_id": str(issue.id), "proposal_id": str(pr.id), "field_path": pr.field_path},
        request=request,
    )
    return pr


# ---------- «Светофор» ----------


def compute_signal(version_id: UUID, content_hash: str, actor_id: UUID | None) -> None:
    """Фоновая задача: Decisions API → уровень для конкретного content_hash."""
    execution = background_execution("signal")
    with session_factory()() as db:
        fence_background(db, execution, version_id)
        version = db.get(PersonaVersion, version_id)
        if version is None or version.content_hash != content_hash:
            return  # паспорт уже поменялся — посчитаем для нового содержимого
        if execution is None and db.scalar(
            select(ConsistencySignal.id).where(
                ConsistencySignal.version_id == version_id,
                ConsistencySignal.content_hash == content_hash,
            )
        ):
            return
        if execution is not None:
            db.commit()  # Release domain locks before Decisions.
        state = skill.signal_state(iv._passport_view(Passport.model_validate(version.passport)))
        try:
            with paid_unit("signal", "verdict"):
                answers, model = decide(
                    "consistency-signal",
                    state,
                    skill.SIGNAL_QUESTIONS,
                    actor_id=actor_id,
                    entity_type="persona_version",
                    entity_id=str(version_id),
                )
            level, p, sev = skill.signal_level(answers)
            fence_background(db, execution, version_id)
            db.add(
                ConsistencySignal(
                    version_id=version_id,
                    content_hash=content_hash,
                    level=level,
                    p_conflict=p,
                    severity=sev,
                    model=model,
                )
            )
        except DecisionsUnavailable:
            if execution is not None:
                raise PaidStepStopped("operation_failed") from None
            db.add(
                ConsistencySignal(
                    version_id=version_id, content_hash=content_hash, level="error", model=None
                )
            )
        complete_background(db, execution)


def schedule_signal(version: PersonaVersion, actor_id: UUID | None) -> None:
    if version.state == "draft" and decisions_configured():
        jobs.submit(compute_signal, version.id, version.content_hash, actor_id)


def current_signal(db: Session, version: PersonaVersion) -> ConsistencySignal | None:
    query = select(ConsistencySignal).where(
        ConsistencySignal.version_id == version.id,
        ConsistencySignal.content_hash == version.content_hash,
    )
    settings = get_settings()
    if settings.queue_execution_enabled and settings.decisions_model:
        query = query.where(ConsistencySignal.model == settings.decisions_model)
        signal_operation = getattr(jobs, "signal_operation", None)
        if signal_operation is not None:
            operation = signal_operation(db, version)
            if operation is not None:
                if operation.state != "done" or operation.started_at is None:
                    return None
                query = query.where(ConsistencySignal.created_at >= operation.started_at)
            elif (
                db.scalar(
                    select(BackgroundJob.id)
                    .where(
                        BackgroundJob.kind == "signal",
                        BackgroundJob.domain_id == version.id,
                        BackgroundJob.inputs["content_hash"].astext == version.content_hash,
                    )
                    .limit(1)
                )
                is not None
            ):
                return None  # A different set of rules or model produced the historical result.
    return db.scalar(query.order_by(ConsistencySignal.created_at.desc()).limit(1))


def current_final(db: Session, version: PersonaVersion) -> ValidationRun | None:
    return db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.version_id == version.id,
            ValidationRun.content_hash == version.content_hash,
            ValidationRun.kind == "final",
            ValidationRun.status == "done",
        )
        .order_by(ValidationRun.finished_at.desc())
    )
