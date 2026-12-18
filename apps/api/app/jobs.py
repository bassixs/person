"""Celery delivery and application admission. PostgreSQL owns every operation."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from enum import Enum
from time import perf_counter
from typing import Any, Literal, NotRequired, TypedDict, cast
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import Request
from sqlalchemy import event, func, or_, select, tuple_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, SessionTransaction, object_session

from app import audit, queue_store
from app import job_queue as queue
from app.ai import decisions, embeddings, monitor_analyst, report_rules, topic_researcher, validator
from app.ai import lab as lab_skill
from app.ai.paid_steps import PaidStepContext, PaidStepStopped, paid_step_scope
from app.config import get_settings, model_for
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError, not_found
from app.models import (
    AnalysisTask,
    BackgroundJob,
    ConsistencySignal,
    KnowledgeItem,
    LabRun,
    MonitorRun,
    Persona,
    PersonaVersion,
    QueueControl,
    QueueScope,
    SkillRun,
    Topic,
    TopicUnderstandingRun,
    TopicVersion,
    User,
    UserRole,
    UserSession,
    ValidationRun,
)
from app.passport import canonical_json
from app.rbac import Perm, permissions_for

log = logging.getLogger("lichnosti.jobs")
LONG_QUEUE = "lichnosti-long"
SERVICE_QUEUE = "lichnosti-service"
CHUNK_VERSION = "1"
SIGNAL_RULES_VERSION = "1"
Run = ValidationRun | LabRun | TopicUnderstandingRun | MonitorRun | SkillRun | AnalysisTask

REASONS = {
    "task_result_unrecoverable": "Расходы сверены, результат задания восстановить невозможно.",
    "legacy_held": "Историческая операция удержана до сверки.",
    "payment_outcome_unknown": queue.UNKNOWN_MESSAGE,
    "retry_exhausted": "Исчерпаны попытки выполнения.",
    "retry_scheduled": "Временная ошибка. Назначена следующая попытка.",
    "input_changed": "Исходные данные или настройки изменились.",
    "provider_rejected": "Провайдер отклонил запрос.",
    "invalid_result": "Провайдер вернул непригодный результат.",
    "model_mismatch": "Ответ получен от другой модели.",
    "worker_interrupted": "Работа прервана. Проверяется возможность восстановления.",
    "operation_failed": "Фоновая операция завершилась с ошибкой.",
    "ai_budget_exhausted": "Доступный бюджет ИИ исчерпан.",
    "ai_budget_uncertain": "Сначала необходимо сверить расходы ИИ.",
    "ai_budget_not_configured": "Бюджет ИИ не настроен.",
    "ai_price_unavailable": "Верхняя стоимость запроса не подтверждена.",
}


def legacy_test_inline() -> bool:
    # Compatibility harness for the pre-E040 synthetic-provider regression suite.
    settings = get_settings()
    return (
        settings.app_env == "test"
        and not settings.queue_execution_enabled
        and "PYTEST_CURRENT_TEST" in os.environ
        and (
            not settings.llm_api_key
            or urlsplit(settings.llm_base_url or "").hostname == "synthetic.invalid"
        )
        and os.getenv("E040_LEGACY_TEST_INLINE") == "1"
    )


def submit(fn: Callable[..., Any], *args: Any) -> None:
    if legacy_test_inline():
        fn(*args)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def request_intent(
    request: Request, p: Principal, payload: Any = None, *, required: bool = False
) -> queue.Intent | None:
    raw = request.headers.get("Idempotency-Key")
    if raw is None and not required:
        return None
    try:
        key = UUID(raw or "")
    except ValueError as exc:
        raise ApiError(422, "validation_error", "Idempotency-Key должен быть UUID") from exc
    return queue.Intent(
        p.user.id,
        key,
        digest(
            [request.method, request.url.path, sorted(request.query_params.multi_items()), payload]
        ),
    )


def register(db: Session, job: BackgroundJob) -> None:
    if job.state in queue.DUE:
        db.info.setdefault("outbox_ids", set()).add(job.id)


def commit(db: Session, *, deliver: bool = True) -> None:
    ids = db.info.pop("outbox_ids", ())
    db.commit()
    if deliver:
        for operation_id in ids:
            publish(operation_id)


def send_uuid(operation_id: UUID) -> None:
    from app.celery_app import app

    with app.connection_for_write() as connection:
        connection.ensure_connection(max_retries=0, timeout=2)
        app.send_task(
            "jobs.execute",
            args=[str(operation_id)],
            queue=LONG_QUEUE,
            task_id=str(operation_id),
            retry=False,
            connection=connection,
        )


class DeliveryResult(Enum):
    SENT = "sent"
    SKIPPED = "skipped"
    DEFERRED = "deferred"


def publish(operation_id: UUID) -> DeliveryResult:
    """Publish only a committed due UUID, with Redis I/O outside database transactions."""
    try:
        if not queue.dispatchable_ids(limit=1, operation_id=operation_id):
            return DeliveryResult.SKIPPED
        send_uuid(operation_id)
        queue.note_dispatched(operation_id)
        return DeliveryResult.SENT
    except Exception:  # noqa: BLE001 — durable outbox; never log broker URLs/credentials.
        log.warning("queue_delivery_deferred operation=%s", operation_id)
        return DeliveryResult.DEFERRED


def admit(
    db: Session, spec: queue.JobSpec, intent: queue.Intent | None = None, **kw: Any
) -> BackgroundJob:
    result = queue.enqueue(db, spec, intent, **kw)
    register(db, result)
    return result


def latest_operation(
    db: Session, kind: str, domain_id: UUID, input_digest: str | None = None
) -> BackgroundJob | None:
    stmt = select(BackgroundJob).where(
        BackgroundJob.kind == kind,
        BackgroundJob.domain_id == domain_id,
    )
    if input_digest is not None:
        stmt = stmt.where(BackgroundJob.input_digest == input_digest)
    return db.scalar(
        stmt.order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc()).limit(1)
    )


def latest_operations(
    db: Session,
    kind: str,
    domain_ids: list[UUID],
    *,
    fingerprints: dict[UUID, str] | None = None,
) -> dict[UUID, BackgroundJob]:
    if not domain_ids:
        return {}
    statement = select(BackgroundJob).where(
        BackgroundJob.kind == kind, BackgroundJob.domain_id.in_(domain_ids)
    )
    if fingerprints is not None:
        statement = statement.where(
            tuple_(BackgroundJob.domain_id, BackgroundJob.input_digest).in_(fingerprints.items())
        )
    statement = statement.distinct(BackgroundJob.domain_id).order_by(
        BackgroundJob.domain_id, BackgroundJob.created_at.desc(), BackgroundJob.id.desc()
    )
    return {job.domain_id: job for job in db.scalars(statement)}


def lock_persona(db: Session, persona: Persona) -> None:
    db.refresh(persona, with_for_update={"of": Persona})


def lock_topic(db: Session, topic: Topic) -> None:
    db.refresh(topic, with_for_update={"of": Topic})


def persona_draft(db: Session, persona: Persona) -> PersonaVersion:
    lock_persona(db, persona)
    from app.services import validation

    draft = validation._draft(db, persona)
    db.refresh(draft, with_for_update={"of": PersonaVersion})
    return draft


def topic_draft(db: Session, topic: Topic) -> TopicVersion:
    from app.services import topics

    lock_topic(db, topic)
    if topic.status == "archived":
        raise ApiError(409, "topic_archived", "Тема в архиве")
    draft = topics.current_draft(db, topic.id)
    if draft is None:
        raise ApiError(409, "no_draft", "Создайте черновик темы")
    db.refresh(draft, with_for_update={"of": TopicVersion})
    return draft


def persona_inputs(kind: str, version: PersonaVersion, variant: str = "") -> dict[str, Any]:
    data: dict[str, Any] = {
        "persona_id": str(version.persona_id),
        "version_id": str(version.id),
        "content_hash": version.content_hash,
        "provider": report_rules.provider_id(),
    }
    if kind == "validation":
        from app.services.validation import validation_model, validation_rules_version

        data.update(
            kind=variant,
            model=validation_model(variant),
            skill_version=validator.VERSION,
            rules_version=validation_rules_version(version),
        )
    elif kind == "lab":
        from app.services.lab import scoring_rules_version

        s = get_settings()
        data.update(
            suite_version=lab_skill.SUITE_VERSION,
            rules_version=scoring_rules_version(version),
            models={
                "simulator": model_for("interview"),
                "judge": s.decisions_model
                if decisions.decisions_configured()
                else model_for("check"),
                "explainer": model_for("check"),
            },
        )
    else:
        data.update(model=get_settings().decisions_model, rules_version=SIGNAL_RULES_VERSION)
    return data


def understanding_inputs(db: Session, topic_id: UUID, version: TopicVersion) -> dict[str, Any]:
    from app.services import understanding

    items = understanding.topic_materials(db, topic_id)
    return {
        "topic_id": str(topic_id),
        "version_id": str(version.id),
        "content_hash": version.content_hash,
        "materials_hash": understanding.materials_hash(items),
        "materials": [[str(item.id), item.sha256] for item in items],
        "provider": report_rules.provider_id(),
        "model": model_for("check"),
        "skill_version": topic_researcher.VERSION,
    }


def monitor_inputs(db: Session, topic: Topic) -> dict[str, Any]:
    from app.services import monitoring

    settings = monitoring.settings_of(db, topic.id)
    version = db.get(TopicVersion, topic.active_version_id) if topic.active_version_id else None
    return {
        "topic_id": str(topic.id),
        "version_id": str(topic.active_version_id),
        "content_hash": version.content_hash if version else None,
        "source_ids": settings.source_ids,
        "keywords": settings.keywords,
        "max_items": settings.max_items_per_run,
        "web_search": monitoring.web_search_state(settings),
        "provider": report_rules.provider_id(),
        "model": model_for("check"),
        "skill_version": monitor_analyst.VERSION,
    }


def index_inputs(item: KnowledgeItem, *, text_hash: str | None = None) -> dict[str, Any]:
    return {
        "material_id": str(item.id),
        "text_hash": text_hash if text_hash is not None else digest(item.text),
        "title_hash": digest(item.title),
        "model": embeddings.model_name(),
        "dimensions": embeddings.dimensions(),
        "chunk_version": CHUNK_VERSION,
        "provider": report_rules.provider_id(),
    }


def record_signal(db: Session, version: PersonaVersion, actor_id: UUID) -> None:
    from app.services.validation import current_signal

    if (
        legacy_test_inline()
        or not decisions.decisions_configured()
        or version.state != "draft"
        or current_signal(db, version) is not None
        or not queue.accepting(db)
    ):
        return
    inputs = persona_inputs("signal", version)
    enqueue_optional(
        db,
        queue.JobSpec(
            "signal",
            version.id,
            f"{version.id}:{digest(inputs)}",
            str(version.id),
            digest(inputs),
            "generation",
            actor_id,
            inputs,
        ),
    )


def enqueue_optional(db: Session, spec: queue.JobSpec) -> bool:
    # A closed/held optional derivation never mutates the primary employee action.
    try:
        with db.begin_nested():
            admit(db, spec)
        return True
    except ApiError as exc:
        if exc.code not in ("payment_confirmation_required", "operation_held", "queue_paused"):
            raise
        return False


def record_index(
    db: Session, item: KnowledgeItem, actor_id: UUID | None, *, explicit: bool = False
) -> bool:
    if not embeddings.embeddings_configured() or not item.text or item.archived_at is not None:
        return False
    if not explicit and not queue.accepting(db):
        return False
    db.flush()
    inputs = index_inputs(item)
    fingerprint = digest(inputs)
    current = latest_operation(db, "index", item.id, fingerprint)
    if explicit:
        queue.control(db)
        queue.assert_scope_available(db, "index", str(item.id))
        if current is not None and current.state == "held":
            raise ApiError(409, "operation_held", "Историческая индексация удержана")
    if current and current.state in queue.QUEUE_ACTIVE:
        gate = queue.control(db)
        if current.epoch_id != gate.epoch_id:
            if explicit:
                raise ApiError(409, "operation_held", "Индексация удержана до сверки")
            return False
        register(db, current)
        return not explicit
    key = f"{item.id}:{fingerprint}" + (f":{uuid4()}" if explicit else "")
    spec = queue.JobSpec(
        "index",
        item.id,
        key,
        str(item.id),
        fingerprint,
        "reindex" if explicit else "generation",
        actor_id,
        inputs,
    )
    if explicit:
        admit(db, spec)
    elif not enqueue_optional(db, spec):
        return False
    item.index_status, item.index_error = "pending", None
    return True


class ReindexPage(TypedDict):
    queued: int
    next_after: NotRequired[str]


def reindex(
    db: Session, p: Principal, request: Request, all_items: bool, *, after: UUID | None = None
) -> ReindexPage:
    p.require(Perm.KNOWLEDGE_MANAGE)
    intent = request_intent(
        request,
        p,
        {"all": all_items, **({"after": str(after)} if after is not None else {})},
        required=after is not None,
    )
    if intent is None:
        name = f"e040-legacy-reindex:{all_items}"
        intent = queue.Intent(p.user.id, uuid5(NAMESPACE_URL, name), digest(name))
    stored = queue.lookup_intent(db, intent)
    if stored is not None and stored.response is not None:
        page: ReindexPage = {"queued": int(stored.response["queued"])}
        if stored.response.get("next_after"):
            page["next_after"] = str(stored.response["next_after"])
        return page
    queue.require_admission(db)
    if not embeddings.embeddings_configured():
        raise ApiError(503, "embeddings_not_configured", "Смысловой поиск не подключён")
    stmt = select(KnowledgeItem).where(
        KnowledgeItem.archived_at.is_(None),
        KnowledgeItem.text_chars > 0,
    )
    if not all_items:
        stmt = stmt.where(
            or_(
                KnowledgeItem.index_status.in_(("none", "failed")),
                KnowledgeItem.index_model.is_distinct_from(embeddings.model_name()),
            )
        )
    if after is not None:
        stmt = stmt.where(KnowledgeItem.id > after)
    candidates = list(
        db.scalars(stmt.with_only_columns(KnowledgeItem.id).order_by(KnowledgeItem.id).limit(101))
    )
    selected = candidates[:100]
    items = list(
        db.scalars(
            stmt.where(KnowledgeItem.id.in_(selected))
            .order_by(KnowledgeItem.id)
            .with_for_update(of=KnowledgeItem)
        )
    )
    count = sum(record_index(db, item, p.user.id, explicit=True) for item in items)
    response: ReindexPage = {"queued": count}
    if len(candidates) > len(selected):
        response["next_after"] = str(selected[-1])
    queue.bind_intent(db, intent, None, dict(response))
    audit.record(
        db,
        actor_id=p.user.id,
        action="knowledge.reindex",
        entity_type="knowledge_item",
        details={"queued": count},
        request=request,
    )
    commit(db, deliver=False)
    return response


def _load_run(db: Session, kind: str, domain_id: UUID) -> Run:
    model = queue.RUN_MODELS[kind]
    run = db.get(model, domain_id)
    if run is None:
        raise not_found("Прогон")
    return cast(Run, run)


def run_key(kind: str, scope: str, inputs: dict[str, Any]) -> str:
    if kind == "monitor":
        return scope
    identity = [inputs.get("content_hash")]
    if kind == "lab":
        identity += [inputs.get("suite_version"), inputs.get("rules_version")]
    elif kind == "understanding":
        identity += [inputs.get("materials_hash"), inputs.get("skill_version")]
    return f"{scope}:{digest(identity)}"


def start(
    db: Session,
    p: Principal,
    request: Request,
    kind: str,
    owner: Persona | Topic,
    variant: str = "",
    *,
    staged: bool = False,
) -> Run:
    """Called after the route verifies visibility and the existing write permission."""
    from app.services import lab, monitoring, understanding, validation

    budget: monitoring.BudgetUsage | None = None

    def factory() -> Run:
        if kind == "validation" and isinstance(owner, Persona):
            return validation.start(db, p, owner, variant, request)
        if kind == "lab" and isinstance(owner, Persona):
            return lab.start(db, p, owner, request)
        if kind == "understanding" and isinstance(owner, Topic):
            return understanding.start(db, p, owner, request)
        if kind == "monitor" and isinstance(owner, Topic):
            return monitoring.start_manual(db, p, owner, request, budget=budget)
        raise ValueError("Unsupported domain start")

    if not staged and legacy_test_inline():
        run = factory()
        db.commit()
        if run.status == "queued":
            _run_handler(kind, run.id, {}, p.user.id)
        db.refresh(run)
        return run

    intent = (
        None
        if staged
        else request_intent(request, p, {"kind": variant} if kind == "validation" else None)
    )
    if intent is not None:
        saved = queue.lookup_intent(db, intent)
        if saved is not None:
            if saved.operation_id:
                job = db.get(BackgroundJob, saved.operation_id)
                assert job is not None
                register(db, job)
                run = _load_run(db, kind, job.domain_id)
            else:
                assert saved.response is not None
                run = _load_run(db, kind, UUID(saved.response["domain_id"]))
            commit(db)
            return run
    queue.require_admission(db)
    if isinstance(owner, Persona):
        version = persona_draft(db, owner)
        inputs = persona_inputs(kind, version, variant)
        scope_key = f"{version.id}:{variant}" if kind == "validation" else str(version.id)
    elif kind == "understanding":
        topic_version = topic_draft(db, owner)
        inputs = understanding_inputs(db, owner.id, topic_version)
        scope_key = str(topic_version.id)
    else:
        settings = monitoring.manual_guard(db, owner)
        inputs = monitor_inputs(db, owner)
        scope_key = str(owner.id)
        existing = db.scalar(
            select(MonitorRun)
            .where(
                MonitorRun.topic_id == owner.id,
                MonitorRun.status.in_(("queued", "running")),
            )
            .limit(1)
        )
        budget = monitoring.budget_usage(db, owner.id) if existing is None else None
        if budget is not None and budget.block_reason(settings.monthly_budget_rub):
            queue.control(db)
            queue.assert_scope_available(db, kind, scope_key)
            run = factory()
            if intent is not None:
                queue.bind_intent(db, intent, None, {"domain_id": str(run.id)})
            commit(db)
            return run

    fingerprint = digest(inputs)
    key = run_key(kind, scope_key, inputs)

    def create_domain() -> UUID:
        candidate = factory()
        # The stable services may return a pre-cutover unfinished report. It must never be adopted.
        if candidate.id in previous_runs:
            raise ApiError(409, "operation_held", "Историческая операция удержана до сверки")
        return candidate.id

    model = queue.RUN_MODELS[kind]
    owner_filter = (
        model.__table__.c["persona_id" if isinstance(owner, Persona) else "topic_id"] == owner.id
    )
    previous_runs = set(
        db.scalars(
            select(model.id).where(
                owner_filter,
                model.status.in_(("queued", "running")),
            )
        )
    )
    job = admit(
        db,
        queue.JobSpec(kind, uuid4(), key, scope_key, fingerprint, "manual", p.user.id, inputs),
        intent,
        create_domain=create_domain,
        require_intent_after_terminal=not staged,
    )
    run = _load_run(db, kind, job.domain_id)
    if not staged:
        commit(db)
        db.refresh(run)
    return run


def passport_checks(
    db: Session,
    p: Principal,
    request: Request,
    persona: Persona,
    version_id: UUID,
    expected_revision: int,
) -> dict[str, Any]:
    from app.activation import _confirmed
    from app.services.lab import scoring_rules_version

    p.require(Perm.PERSONA_EDIT)
    p.require(Perm.PERSONA_READ_ALL)
    intent = request_intent(
        request,
        p,
        {"version_id": str(version_id), "expected_revision": expected_revision},
        required=True,
    )
    assert intent is not None
    if saved := queue.lookup_intent(db, intent):
        if saved.operation_id is not None or not saved.response:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        return saved.response
    version = persona_draft(db, persona)
    if version.id != version_id or version.revision != expected_revision:
        raise ApiError(409, "revision_conflict", "Черновик изменился")

    final = db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.version_id == version.id,
            ValidationRun.kind == "final",
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )
    model, provider = model_for("final"), report_rules.provider_id()
    if not (
        final is not None
        and final.status == "done"
        and final.content_hash == version.content_hash
        and model
        and provider
        and final.model == model
        and _confirmed(
            db,
            version,
            final,
            "persona.validation_done",
            kind="final",
            provider_id=provider,
            requested_model=model,
            actual_model=model,
        )
    ):
        final = cast(
            ValidationRun, start(db, p, request, "validation", persona, "final", staged=True)
        )
    lab = db.scalar(
        select(LabRun)
        .where(LabRun.version_id == version.id)
        .order_by(LabRun.created_at.desc(), LabRun.id.desc())
        .limit(1)
    )
    if not (
        lab is not None
        and lab.status == "done"
        and lab.content_hash == version.content_hash
        and lab.suite_version == lab_skill.SUITE_VERSION
        and _confirmed(
            db,
            version,
            lab,
            "persona.lab_done",
            suite_version=lab_skill.SUITE_VERSION,
            scoring_rules_version=scoring_rules_version(version),
        )
    ):
        lab = cast(LabRun, start(db, p, request, "lab", persona, staged=True))
    response = {
        "version_id": str(version.id),
        "content_hash": version.content_hash,
        "final_run_id": str(final.id),
        "lab_run_id": str(lab.id),
    }
    queue.bind_intent(db, intent, None, response)
    commit(db)
    return response


def operation_fields(
    db: Session, p: Principal | None, job: BackgroundJob | None
) -> dict[str, Any] | None:
    if job is None:
        return None
    allowed = False
    state, reason = job.state, job.reason_code
    gate = db.get(QueueControl, 1)
    if state in queue.QUEUE_ACTIVE and gate is not None and job.epoch_id != gate.epoch_id:
        state, reason = "held", "legacy_held"
    if p is not None and state == "unknown" and queue.accepting(db):
        try:
            _retry_access(db, p, job)
            scope = db.get(QueueScope, (job.kind, job.scope_key))
            allowed = (
                bool(scope and scope.blocked_operation_id == job.id)
                and retry_current(db, job)
                and not db.scalar(select(BackgroundJob.id).where(BackgroundJob.parent_id == job.id))
            )
        except ApiError:
            pass
    return {
        "id": job.id,
        "kind": job.kind,
        "parent_id": job.parent_id,
        "state": state,
        "revision": job.revision,
        "attempt": job.attempt,
        "max_attempts": job.max_attempts,
        "queued_at": job.queued_at,
        "next_attempt_at": job.available_at if job.state == "retry" else None,
        "reason_code": reason,
        "message": REASONS.get(reason or ""),
        "can_authorize_retry": allowed,
    }


def project_run(
    run: Run,
    p: Principal | None = None,
    *,
    operations: Mapping[UUID, BackgroundJob] | None = None,
) -> dict[str, Any]:
    db = object_session(run)
    if db is None:
        return {}
    job = (
        operations.get(run.id)
        if operations is not None
        else latest_operation(
            db,
            {
                ValidationRun: "validation",
                LabRun: "lab",
                TopicUnderstandingRun: "understanding",
                MonitorRun: "monitor",
                SkillRun: "skill_card",
                AnalysisTask: "task_context",
            }[type(run)],
            run.id,
        )
    )
    fields: dict[str, Any] = {"operation": operation_fields(db, p, job)}
    if job is not None and fields["operation"]["state"] != "held":
        if job.state in ("queued", "retry", "running"):
            fields.update(status="running" if job.state == "running" else "queued", error=None)
        elif job.state in ("unknown", "failed"):
            fields.update(
                status="failed",
                error=REASONS.get(job.reason_code or "") or run.error,
                finished_at=run.finished_at or job.finished_at,
            )
    return fields


def signal_operation(db: Session, version: PersonaVersion) -> BackgroundJob | None:
    return latest_operation(db, "signal", version.id, digest(persona_inputs("signal", version)))


def index_operation(db: Session, item: KnowledgeItem) -> BackgroundJob | None:
    latest = latest_operation(db, "index", item.id, digest(index_inputs(item)))
    if latest is None and not embeddings.embeddings_configured():
        latest = latest_operation(db, "index", item.id)
    return latest


def _owner(db: Session, job: BackgroundJob) -> Persona | Topic | KnowledgeItem:
    if job.kind in ("validation", "lab", "signal"):
        model: type[Persona] | type[Topic] | type[KnowledgeItem] = Persona
        fallback = db.get(PersonaVersion, job.domain_id) if job.kind == "signal" else None
        parent = job.inputs.get("persona_id") or (fallback and str(fallback.persona_id))
    elif job.kind in ("understanding", "monitor"):
        model = Topic
        parent = job.inputs.get("topic_id")
    else:
        model = KnowledgeItem
        parent = str(job.domain_id)
    owner = db.get(model, UUID(parent)) if parent else None
    if owner is None:
        raise not_found("Объект операции")
    return cast(Persona | Topic | KnowledgeItem, owner)


def _retry_access(
    db: Session, p: Principal, job: BackgroundJob
) -> Persona | Topic | KnowledgeItem | SkillRun:
    if job.kind == "task_context":
        raise not_found("Операция")
    if job.kind == "skill_card":
        from app.ai.skill_registry import PROFILE_SLUG
        from app.services import profiles, skills

        slug = job.inputs["slug"]
        skills.require_run_access(p, slug)
        if slug == PROFILE_SLUG:
            run = profiles.visible_run(db, p, UUID(job.inputs["persona_id"]), job.domain_id)
            if run.started_by_id != p.user.id:
                raise not_found("Операция")
            return run
        return skills.visible_run(db, p, slug, job.domain_id)
    owner = _owner(db, job)
    if isinstance(owner, Persona):
        p.require(Perm.PERSONA_READ_ALL)
        p.require(Perm.PERSONA_EDIT)
    elif isinstance(owner, KnowledgeItem):
        p.require(Perm.KNOWLEDGE_READ)
        p.require(Perm.KNOWLEDGE_MANAGE)
    else:
        p.require(Perm.TOPIC_READ_ALL)
        if job.kind == "monitor":
            p.require(Perm.MONITOR_READ)
            p.require(Perm.MONITOR_MANAGE)
        else:
            p.require(Perm.TOPIC_EDIT)
    return owner


def inputs_current(db: Session, job: BackgroundJob) -> bool:
    expected = job.input_digest
    if "legacy_status" in job.inputs:
        expected = digest(
            {k: v for k, v in job.inputs.items() if k not in ("legacy_status", "inventory_cutoff")}
        )
    return inputs_match(db, job, expected=expected)


def inputs_match(db: Session, job: BackgroundJob, *, expected: str) -> bool:
    if job.kind == "direct":
        # Recovery of an interactive action requires its original request.
        return False
    if job.kind == "task_context":
        from app.services import analysis_tasks

        task = db.get(AnalysisTask, job.domain_id)
        return (
            task is not None
            and task.input_digest == expected
            and analysis_tasks.perspective_inputs_current(db, task)
        )
    if job.kind == "skill_card":
        from app.services import skills

        return skills.inputs_match(db, job, expected=expected)
    try:
        owner = _owner(db, job)
    except ApiError:
        return False
    if isinstance(owner, Persona):
        if owner.status == "archived":
            return False
        version = db.get(PersonaVersion, UUID(job.inputs["version_id"]))
        return bool(
            version is not None
            and version.state == "draft"
            and digest(persona_inputs(job.kind, version, job.inputs.get("kind", ""))) == expected
        )
    if isinstance(owner, Topic):
        if owner.status == "archived" or (job.kind == "monitor" and owner.status == "suspended"):
            return False
        if job.kind == "monitor":
            from app.services import monitoring

            settings = monitoring.settings_of(db, owner.id)
            return (
                owner.active_version_id is not None
                and bool(settings.source_ids)
                and (job.trigger != "schedule" or settings.enabled)
                and digest(monitor_inputs(db, owner)) == expected
            )
        topic_version = db.get(TopicVersion, UUID(job.inputs["version_id"]))
        return bool(
            topic_version is not None
            and topic_version.state == "draft"
            and digest(understanding_inputs(db, owner.id, topic_version)) == expected
        )
    current = index_operation(db, owner)
    return (
        owner.archived_at is None
        and bool(owner.text)
        and digest(index_inputs(owner)) == expected
        and (current is None or current.id == job.id or current.parent_id == job.id)
    )


def _lock_owner(db: Session, job: BackgroundJob) -> None:
    if job.kind == "task_context":
        queue.lock_domain(db, job)
        return
    if job.kind == "skill_card":
        from app.services import skills

        skills.lock_inputs(db, job)
        return
    owner = _owner(db, job)
    if isinstance(owner, Topic):
        if job.kind == "monitor":
            from app.services import monitoring

            monitoring.lock_configuration(db, owner)
        else:
            lock_topic(db, owner)
    elif isinstance(owner, Persona):
        lock_persona(db, owner)
    else:
        db.refresh(
            owner,
            attribute_names=["title", "text", "archived_at"],
            with_for_update={"of": KnowledgeItem},
        )
    if job.kind in ("validation", "lab", "signal", "understanding"):
        model = TopicVersion if job.kind == "understanding" else PersonaVersion
        db.execute(
            select(model.id).where(model.id == UUID(job.inputs["version_id"])).with_for_update()
        )


def retry_current(db: Session, job: BackgroundJob) -> bool:
    if not inputs_current(db, job):
        return False
    if job.kind != "monitor":
        return queue_store.application_retry_denial(db, job) is None
    from app.services import monitoring

    topic_id = UUID(job.inputs["topic_id"])
    settings = monitoring.settings_of(db, topic_id)
    return monitoring.budget_usage(db, topic_id).block_reason(settings.monthly_budget_rub) is None


def _status_url(job: BackgroundJob) -> str:
    data, rid = job.inputs, job.domain_id
    match job.kind:
        case "validation":
            return f"/api/v1/personas/{data['persona_id']}/validations/{rid}"
        case "lab":
            return f"/api/v1/personas/{data['persona_id']}/lab/runs/{rid}"
        case "understanding":
            return f"/api/v1/topics/{data['topic_id']}/understanding/{rid}"
        case "task_context":
            return f"/api/v1/tasks/{rid}"
        case "skill_card":
            if "persona_id" in data:
                return f"/api/v1/personas/{data['persona_id']}/profile-runs/{rid}"
            return f"/api/v1/skills/{data['slug']}/runs/{rid}"
        case "monitor":
            return f"/api/v1/monitoring/runs/{rid}"
        case "signal":
            return f"/api/v1/personas/{data['persona_id']}/consistency"
        case _:
            return f"/api/v1/knowledge/{rid}"


def _child_domain(db: Session, job: BackgroundJob, p: Principal) -> UUID:
    if job.kind in ("index", "signal"):
        if job.kind == "index":
            item = db.get(KnowledgeItem, job.domain_id)
            assert item is not None
            item.index_status, item.index_error = "pending", None
        return job.domain_id
    old = _load_run(db, job.kind, job.domain_id)
    common = {"status": "queued", "started_by_id": p.user.id}
    if isinstance(old, ValidationRun):
        run: Run = ValidationRun(
            persona_id=old.persona_id,
            version_id=old.version_id,
            content_hash=old.content_hash,
            kind=old.kind,
            model=job.inputs.get("model"),
            **common,
        )
    elif isinstance(old, LabRun):
        run = LabRun(
            persona_id=old.persona_id,
            version_id=old.version_id,
            content_hash=old.content_hash,
            suite_version=old.suite_version,
            models=job.inputs["models"],
            **common,
        )
    elif isinstance(old, TopicUnderstandingRun):
        run = TopicUnderstandingRun(
            topic_id=old.topic_id,
            version_id=old.version_id,
            content_hash=old.content_hash,
            materials_hash=old.materials_hash,
            materials=old.materials,
            model=job.inputs.get("model"),
            skill_version=old.skill_version,
            **common,
        )
    elif isinstance(old, SkillRun):
        run = SkillRun(
            slug=old.slug,
            title=old.title,
            material_ids=old.material_ids,
            input_digest=old.input_digest,
            snapshot=old.snapshot,
            profile_input=old.profile_input,
            **common,
        )
    elif isinstance(old, MonitorRun):
        run = MonitorRun(
            topic_id=old.topic_id,
            version_id=old.version_id,
            trigger="manual",
            web_search=old.web_search,
            **common,
        )
    else:
        raise not_found("Операция")
    db.add(run)
    db.flush()
    return run.id


def _refresh_retry_principal(db: Session, p: Principal) -> None:
    active = db.scalar(
        select(User.is_active).where(User.id == p.user.id).with_for_update(read=True)
    )
    if not active:
        raise ApiError(401, "user_disabled", "Учётная запись отключена")
    session = db.execute(
        select(UserSession.revoked_at, UserSession.expires_at)
        .where(
            UserSession.id == p.session.id,
            UserSession.user_id == p.user.id,
        )
        .with_for_update(read=True)
    ).one_or_none()
    if session is None or session.revoked_at is not None or session.expires_at <= queue.db_now(db):
        raise ApiError(401, "session_expired", "Сессия истекла, войдите снова")
    roles = set(
        db.scalars(
            select(UserRole.role_code)
            .where(
                UserRole.user_id == p.user.id,
            )
            .with_for_update(read=True)
        )
    )
    p.roles, p.perms = roles, permissions_for(roles)


def authorize(
    db: Session,
    p: Principal,
    request: Request,
    parent_id: UUID,
    revision: int,
    reason: str,
    acknowledged: bool,
) -> dict[str, Any]:
    job = db.get(BackgroundJob, parent_id)
    if job is None or job.kind == "direct":
        raise not_found("Операция")
    _retry_access(db, p, job)
    intent = request_intent(
        request,
        p,
        {
            "expected_revision": revision,
            "reason": reason,
            "acknowledge_possible_charge": acknowledged,
        },
        required=True,
    )
    assert intent is not None
    replay = queue.lookup_intent(db, intent)
    _lock_owner(db, job)
    _refresh_retry_principal(db, p)
    _retry_access(db, p, job)

    def create_domain(parent: BackgroundJob) -> UUID:
        if not inputs_current(db, parent):
            raise ApiError(409, "content_changed", REASONS["input_changed"])
        if parent.kind == "monitor":
            if not retry_current(db, parent):
                raise ApiError(
                    409, "retry_not_allowed", "Невозможно подтвердить бюджет мониторинга"
                )
        elif denial := queue_store.application_retry_denial(db, parent, lock=True):
            raise ApiError(409, "retry_not_allowed", REASONS[denial], {"reason_code": denial})
        return _child_domain(db, parent, p)

    try:
        child = queue.authorize_retry(
            db, parent_id, intent, revision, reason, acknowledged, create_domain
        )
    except ApiError as exc:
        if exc.code == "retry_already_authorized":
            successor = db.get(BackgroundJob, UUID(exc.details["operation_id"]))
            if successor is not None:
                exc.details["status_url"] = _status_url(successor)
        raise
    if replay is None:
        audit.record(
            db,
            actor_id=p.user.id,
            action="job.retry_authorized",
            entity_type="background_job",
            entity_id=child.id,
            details={"parent_id": str(parent_id), "reason": reason},
            request=request,
        )
    register(db, child)
    result = {
        "operation_id": child.id,
        "parent_id": parent_id,
        "kind": child.kind,
        "domain_id": child.domain_id,
        "status_url": _status_url(child),
    }
    commit(db)
    return result


def _run_handler(
    kind: str, domain_id: UUID, inputs: Mapping[str, Any], actor_id: UUID | None
) -> None:
    from app.services import lab, monitoring, semantic, skills, understanding, validation

    match kind:
        case "validation":
            validation.execute(domain_id)
        case "lab":
            lab.execute(domain_id)
        case "understanding":
            understanding.execute(domain_id)
        case "skill_card":
            skills.execute(domain_id)
        case "task_context":
            from app.services import analysis_tasks

            analysis_tasks.execute(domain_id)
        case "monitor":
            monitoring.execute(domain_id)
        case "index":
            semantic.index_item(domain_id)
        case "signal":
            validation.compute_signal(domain_id, inputs["content_hash"], actor_id)
        case _:
            raise ValueError("Unsupported job kind")


def _eligible_actor(db: Session, job: BackgroundJob) -> bool:
    if job.actor_id is None:
        if job.kind == "monitor" and job.admission == "legacy_reviewed":
            return True
        return job.kind in ("monitor", "index") and job.trigger in ("schedule", "generation")
    actor = db.get(User, job.actor_id, populate_existing=True)
    if actor is None or not actor.is_active:
        return False
    permissions = permissions_for(actor.roles)
    if job.kind == "task_context":
        return bool({Perm.TOPIC_READ_ACTIVE, Perm.TOPIC_READ_ALL} & permissions)
    if job.kind == "skill_card":
        if "persona_id" in job.inputs:
            return {Perm.PERSONA_READ_ALL, Perm.PERSONA_EDIT} <= permissions
        return {Perm.TOPIC_EDIT, Perm.KNOWLEDGE_READ} <= permissions
    if job.kind == "index":
        needed = Perm.KNOWLEDGE_ADD if job.trigger == "generation" else Perm.KNOWLEDGE_MANAGE
    elif job.kind == "monitor":
        needed = Perm.MONITOR_MANAGE
    elif job.kind == "understanding":
        needed = Perm.TOPIC_EDIT
    else:
        needed = Perm.PERSONA_EDIT
    return needed in permissions


def fence(db: Session, execution: queue.Execution) -> BackgroundJob:
    """Lock current domain inputs before writing a result or any domain side effects."""
    identity = db.get(BackgroundJob, execution.id)
    if identity is None:
        raise queue.LeaseLost
    _lock_owner(db, identity)
    queue.control(db)
    scope = queue.lock_scope(db, identity.kind, identity.scope_key)
    job = queue.lock_job(db, execution.id)
    if (
        job is None
        or scope.blocked_operation_id not in (None, job.id)
        or not queue.live(db, job, execution.token)
        or not inputs_current(db, job)
        or not _eligible_actor(db, job)
    ):
        raise queue.LeaseLost
    return job


def _domain_outcome(db: Session, job: BackgroundJob) -> str | None:
    if job.kind in queue.RUN_MODELS:
        run = cast(
            Run | None, db.get(queue.RUN_MODELS[job.kind], job.domain_id, populate_existing=True)
        )
        if run is None:
            return None
        if run.status == "failed":
            return "failed"
        if run.status in ("done", "skipped", "partial"):
            return "done"
    elif job.kind == "index":
        item = db.get(KnowledgeItem, job.domain_id, populate_existing=True)
        if item is not None and inputs_current(db, job):
            if item.indexed_at and job.started_at and item.indexed_at >= job.started_at:
                return "done" if item.index_status == "ok" else None
            if item.index_status == "failed":
                return "failed"
    elif job.kind == "signal":
        signal = (
            db.scalar(
                select(ConsistencySignal)
                .where(
                    ConsistencySignal.version_id == job.domain_id,
                    ConsistencySignal.content_hash == job.inputs["content_hash"],
                    ConsistencySignal.created_at >= job.started_at,
                )
                .limit(1)
            )
            if job.started_at
            else None
        )
        if signal is not None:
            return "failed" if signal.level == "error" else "done"
    return None


def _domain_draft(db: Session, job: BackgroundJob, state: str, reason: str) -> None:
    if job.kind in queue.RUN_MODELS:
        run = cast(
            Run | None, db.get(queue.RUN_MODELS[job.kind], job.domain_id, populate_existing=True)
        )
        if run is not None and run.status in ("queued", "running"):
            run.status = "queued" if state == "retry" else "failed"
            run.error = (
                None if state == "retry" else REASONS.get(reason, REASONS["operation_failed"])
            )
            run.finished_at = None if state == "retry" else queue.db_now(db)
    elif job.kind == "index":
        item = db.get(KnowledgeItem, job.domain_id, populate_existing=True)
        if item is not None and inputs_current(db, job):
            item.index_status = "pending" if state == "retry" else "failed"
            item.index_error = (
                None if state == "retry" else REASONS.get(reason, REASONS["operation_failed"])
            )


def _heartbeat(execution: queue.Execution, stop: threading.Event) -> None:
    while not stop.wait(get_settings().queue_heartbeat_seconds):
        try:
            if not queue.heartbeat(execution.id, execution.token):
                return
        except Exception:  # noqa: BLE001 — subsequent fences remain authoritative.
            log.warning("queue_heartbeat_deferred operation=%s", execution.id)


def _settle(execution: queue.Execution, reason: str, *, retry: bool = False) -> None:
    try:
        _settle_transaction(execution, reason, retry=retry)
    except (queue.LeaseLost, SQLAlchemyError):
        log.warning("queue_settlement_deferred operation=%s", execution.id)


def _settle_transaction(execution: queue.Execution, reason: str, *, retry: bool = False) -> None:
    with session_factory()() as db:
        pending = queue.unresolved_attempt(db, execution.id)
    if pending is not None:
        queue_store.mark_unknown(pending, queue.PAYMENT_UNKNOWN)
        return
    with session_factory().begin() as db:
        job = db.get(BackgroundJob, execution.id)
        if job is None or job.state != "running":
            return
        if job.kind == "direct":
            recoverable = retry or queue.has_confirmed_artifact(db, job.id)
            retry = recoverable and not queue._nonretryable_receipt(db, job.id)
        else:
            _lock_owner(db, job)
            queue.lock_domain(db, job)
        state: Literal["retry", "failed"] = (
            "retry" if retry and job.attempt < job.max_attempts else "failed"
        )
        if retry and state == "failed":
            reason = "retry_exhausted"
        _domain_draft(db, job, state, reason)
        queue.finish(db, job.id, execution.token, state, reason)


def _paid_context(execution: queue.Execution, kind: str, actor_id: UUID | None) -> PaidStepContext:
    return PaidStepContext(
        execution.id,
        execution.token,
        kind,
        "call" if kind == "direct" else "domain",
        queue_store,
        queue_store,
        actor_id=actor_id,
    )


class DirectReplay(Exception):
    """The domain response is already committed for this authorized intent."""

    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__("The interactive action already completed")
        self.response = response


@contextmanager
def direct_paid_context(
    *,
    actor_id: UUID,
    scope_key: str,
    input_digest: str,
    intent_key: UUID,
    action_key: str | None = None,
) -> Iterator[PaidStepContext]:
    """Claim an interactive action durably without handing it to Celery."""
    scope = digest(scope_key)
    domain_id = uuid5(NAMESPACE_URL, f"e040:direct:{scope}:{action_key or intent_key}")
    intent = queue.Intent(actor_id, intent_key, digest(["direct", scope, input_digest]))
    with session_factory().begin() as db:
        replay = queue.lookup_intent(db, intent)
        if replay is not None:
            job = db.get(BackgroundJob, replay.operation_id)
        else:
            job = queue.enqueue(
                db,
                queue.JobSpec("direct", domain_id, scope, scope, input_digest, "manual", actor_id),
                intent,
            )
        if job is None or job.kind != "direct":
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        if (
            (replay is None and job.domain_id != domain_id)
            or job.actor_id != actor_id
            or job.input_digest != input_digest
        ):
            raise ApiError(409, "operation_changed", "Это действие уже выполняется или завершено")
        operation_id = job.id
        if replay is not None and job.state == "done" and job.direct_response is not None:
            raise DirectReplay(job.direct_response)
        if job.state == "unknown":
            raise ApiError(409, "payment_confirmation_required", queue.UNKNOWN_MESSAGE)
        if job.state in queue.TERMINAL:
            raise ApiError(409, "operation_changed", "Результат действия уже зафиксирован")

    with queue.claim(operation_id, direct=True) as execution:
        if execution is None:
            raise ApiError(
                409,
                "operation_changed",
                "Это действие уже выполняется",
                {"operation_id": str(operation_id)},
            )
        stop = threading.Event()
        heartbeat = threading.Thread(target=_heartbeat, args=(execution, stop), daemon=True)
        heartbeat.start()
        retry_unreserved = False
        try:
            context = _paid_context(execution, "direct", actor_id)
            with paid_step_scope(context):
                yield context
        except PaidStepStopped as exc:
            retry_unreserved = exc.reason_code in {
                "ai_budget_exhausted",
                "ai_budget_uncertain",
                "ai_budget_not_configured",
                "ai_price_unavailable",
            }
            raise
        finally:
            stop.set()
            heartbeat.join(timeout=2)
            # If the caller rolled back before completing, recover only a verified artifact.
            # Pending sends become unknown under the same E-040 rules as background work.
            _settle(execution, "operation_failed", retry=retry_unreserved)


def complete_direct_action(
    db: Session, context: PaidStepContext, *, response: dict[str, Any]
) -> None:
    execution = queue.current_execution.get()
    if (
        execution is None
        or execution.id != context.operation_id
        or execution.token != context.token
    ):
        raise queue.LeaseLost
    queue.finish(db, execution.id, execution.token, "done")
    job = db.get(BackgroundJob, execution.id)
    assert job is not None and job.kind == "direct"
    job.direct_response = response


def execute_job(operation_id: UUID) -> None:
    with queue.claim(operation_id, direct=False) as execution:
        if execution is None:
            return
        stop = threading.Event()
        heartbeat = threading.Thread(target=_heartbeat, args=(execution, stop), daemon=True)
        heartbeat.start()
        try:
            with session_factory()() as db:
                job = db.get(BackgroundJob, operation_id)
                assert job is not None
                if not _eligible_actor(db, job) or not inputs_current(db, job):
                    _settle(execution, "input_changed")
                    return
                context = _paid_context(execution, job.kind, job.actor_id)
                kind, domain_id, inputs, actor_id = (
                    job.kind,
                    job.domain_id,
                    job.inputs,
                    job.actor_id,
                )
            with paid_step_scope(context):
                _run_handler(kind, domain_id, inputs, actor_id)
            with session_factory().begin() as db:
                job = db.get(BackgroundJob, operation_id)
                if job is None or job.state != "running":
                    return
                outcome = _domain_outcome(db, job)
                if outcome == "done":
                    queue.finish(db, job.id, execution.token, "done")
                elif outcome == "failed":
                    queue.finish(db, job.id, execution.token, "failed", "operation_failed")
                else:
                    _settle(execution, "operation_failed")
        except queue.LeaseLost:
            # Leave possibly_sent evidence for lease recovery. Never try the provider again here.
            log.info("queue_lease_lost operation=%s attempt=%s", execution.id, execution.attempt)
        except PaidStepStopped as exc:
            reason = exc.reason_code if exc.reason_code in REASONS else "operation_failed"
            _settle(execution, reason, retry=exc.retryable)
        except Exception:  # noqa: BLE001 — recover durable state; log no model/provider payload.
            log.warning(
                "queue_operation_failed operation=%s attempt=%s", execution.id, execution.attempt
            )
            _settle(execution, "operation_failed")
        finally:
            stop.set()
            heartbeat.join(timeout=2)


def _recover_domain(db: Session, job: BackgroundJob, state: str, reason: str | None) -> None:
    if state in ("retry", "failed"):
        _domain_draft(db, job, state, reason or "operation_failed")


def maintenance() -> dict[str, int]:
    from app.services import monitoring

    with session_factory()() as db:
        gate = db.get(QueueControl, 1)
        recoverable = (
            list(
                db.scalars(
                    select(BackgroundJob.id)
                    .where(
                        BackgroundJob.epoch_id == gate.epoch_id,
                        BackgroundJob.state == "running",
                        BackgroundJob.lease_until <= func.clock_timestamp(),
                    )
                    .order_by(BackgroundJob.lease_until, BackgroundJob.id)
                    .limit(100)
                )
            )
            if (gate is not None and gate.mode != "closed" and queue.runtime_enabled(gate.epoch_id))
            else []
        )
    recovered = 0
    for operation_id in recoverable:
        try:
            changed = queue.recover(
                operation_id,
                domain_committed=_domain_outcome,
                synchronize=_recover_domain,
            )
            recovered += int(changed is not None)
        except SQLAlchemyError as exc:
            # Contention is isolated to the operation; an unreachable DB still fails the tick.
            if getattr(getattr(exc, "orig", None), "sqlstate", None) not in ("55P03", "40P01"):
                raise
    scheduled = monitoring.tick()
    deadline = perf_counter() + 5
    dispatched = 0
    for operation_id in queue.dispatchable_ids():
        if perf_counter() >= deadline:
            break
        result = publish(operation_id)
        if result is DeliveryResult.DEFERRED:
            break
        if result is DeliveryResult.SENT:
            dispatched += 1
    with session_factory().begin() as db:
        db.execute(
            update(QueueControl)
            .where(QueueControl.id == 1)
            .values(maintenance_at=func.clock_timestamp())
        )
    return {"recovered": recovered, "scheduled": scheduled, "dispatched": dispatched}


def _changed_domain_rows(db: Session) -> list[Run | KnowledgeItem | ConsistencySignal]:
    return [
        row
        for row in (*db.dirty, *db.new)
        if isinstance(
            row,
            ValidationRun
            | LabRun
            | TopicUnderstandingRun
            | SkillRun
            | AnalysisTask
            | MonitorRun
            | KnowledgeItem
            | ConsistencySignal,
        )
    ]


@event.listens_for(Session, "after_flush")
def _remember_domain_writes(db: Session, flush_context: Any) -> None:
    if queue.current_execution.get() is not None:
        db.info.setdefault("queue_domain_writes", set()).update(_changed_domain_rows(db))


@event.listens_for(Session, "after_transaction_end")
def _clear_domain_writes(db: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        db.info.pop("queue_domain_writes", None)
        db.info.pop("queue_finished", None)


@event.listens_for(Session, "before_commit")
def _fence_handler_commit(db: Session) -> None:
    """Fence domain writes even when the handler flushed them before commit."""
    execution = queue.current_execution.get()
    if execution is None or db.in_nested_transaction():
        return
    if db.info.get("queue_finished") == (db.get_transaction(), execution.id):
        return
    changed = [*_changed_domain_rows(db), *db.info.get("queue_domain_writes", ())]
    if not changed:
        return
    with db.no_autoflush:
        job = db.get(BackgroundJob, execution.id)
    if job is None:
        raise queue.LeaseLost
    run_model = queue.RUN_MODELS.get(job.kind)
    row = next(
        (
            row
            for row in changed
            if (
                (run_model is not None and isinstance(row, run_model) and row.id == job.domain_id)
                or (
                    job.kind == "index"
                    and isinstance(row, KnowledgeItem)
                    and row.id == job.domain_id
                )
                or (
                    job.kind == "signal"
                    and isinstance(row, ConsistencySignal)
                    and row.version_id == job.domain_id
                )
            )
        ),
        None,
    )
    if row is None:
        return
    with db.no_autoflush:
        fence(db, execution)
    outcome: str | None
    if isinstance(row, ConsistencySignal):
        outcome = "failed" if row.level == "error" else "done"
    elif isinstance(row, KnowledgeItem):
        outcome = {"ok": "done", "skipped": "done", "failed": "failed"}.get(row.index_status)
    else:
        outcome = {"done": "done", "partial": "done", "skipped": "done", "failed": "failed"}.get(
            row.status
        )
    if outcome == "done":
        queue.finish(db, job.id, execution.token, "done")
    elif outcome == "failed":
        queue.finish(db, job.id, execution.token, "failed", "operation_failed")
