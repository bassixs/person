"""Transactional PostgreSQL outbox. Broker delivery and domain admission live above this module."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_engine, session_factory
from app.errors import ApiError
from app.model_identity import matches_requested_model
from app.models import (
    QUEUE_ACTIVE,
    QUEUE_KINDS,
    AnalysisTask,
    BackgroundJob,
    KnowledgeItem,
    LabRun,
    MonitorRun,
    PaidAttempt,
    PaidStep,
    QueueControl,
    QueueIntent,
    QueueRetryAuthorization,
    QueueScheduleSlot,
    QueueScope,
    SkillRun,
    Topic,
    TopicMonitorSettings,
    TopicUnderstandingRun,
    ValidationRun,
)

RUN_MODELS: dict[
    str, type[ValidationRun | LabRun | TopicUnderstandingRun | MonitorRun | SkillRun | AnalysisTask]
] = {
    "validation": ValidationRun,
    "lab": LabRun,
    "understanding": TopicUnderstandingRun,
    "monitor": MonitorRun,
    "skill_card": SkillRun,
    "task_context": AnalysisTask,
}
DUE = ("queued", "retry")
TERMINAL = ("unknown", "done", "failed")
PAYMENT_UNKNOWN = "payment_outcome_unknown"
UNKNOWN_MESSAGE = "Исход обращения к провайдеру неизвестен. Возможна оплата."


@dataclass(frozen=True)
class JobSpec:
    kind: str
    domain_id: UUID
    domain_key: str
    scope_key: str
    input_digest: str
    trigger: str
    actor_id: UUID | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    scheduled_for: datetime | None = None


@dataclass(frozen=True)
class Intent:
    actor_id: UUID
    key: UUID
    fingerprint: str


@dataclass(frozen=True)
class Execution:
    id: UUID
    token: UUID
    attempt: int
    max_attempts: int


current_execution: ContextVar[Execution | None] = ContextVar("queue_execution", default=None)


class LeaseLost(Exception):
    """The transaction no longer owns execution of this operation."""


def db_now(db: Session) -> datetime:
    now: datetime = db.execute(select(func.clock_timestamp())).scalar_one()
    return now


def _key(namespace: str, value: str) -> int:
    return int.from_bytes(sha256(f"e040:{namespace}:{value}".encode()).digest()[:8], signed=True)


def control(db: Session) -> QueueControl:
    return db.execute(
        select(QueueControl).with_for_update(read=True).execution_options(populate_existing=True)
    ).scalar_one()


def lock_scope(db: Session, kind: str, scope_key: str) -> QueueScope:
    db.execute(insert(QueueScope).values(kind=kind, scope_key=scope_key).on_conflict_do_nothing())
    return db.execute(
        select(QueueScope)
        .where(QueueScope.kind == kind, QueueScope.scope_key == scope_key)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def lock_job(db: Session, operation_id: UUID) -> BackgroundJob | None:
    return db.scalar(
        select(BackgroundJob)
        .where(BackgroundJob.id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_domain(db: Session, job: BackgroundJob) -> None:
    # Shared lock order: domain first, then scope/job/step. Reports can be absent in core tests.
    if job.kind == "monitor":
        topic_id = db.scalar(select(MonitorRun.topic_id).where(MonitorRun.id == job.domain_id))
        if topic_id is not None:
            db.execute(select(Topic.id).where(Topic.id == topic_id).with_for_update())
            db.execute(
                select(TopicMonitorSettings.topic_id)
                .where(TopicMonitorSettings.topic_id == topic_id)
                .with_for_update()
            )
    model = RUN_MODELS.get(job.kind)
    if model is not None:
        db.execute(select(model.id).where(model.id == job.domain_id).with_for_update())
    elif job.kind == "index":
        db.execute(
            select(KnowledgeItem.id).where(KnowledgeItem.id == job.domain_id).with_for_update()
        )


def lock_identity(db: Session, namespace: str, value: str) -> None:
    db.execute(select(func.pg_advisory_xact_lock(_key(namespace, value))))


def lookup_intent(db: Session, intent: Intent) -> QueueIntent | None:
    lock_identity(db, "intent", f"{intent.actor_id}:{intent.key}")
    previous = db.get(QueueIntent, (intent.actor_id, intent.key))
    if previous is not None and previous.fingerprint != intent.fingerprint:
        raise ApiError(409, "idempotency_conflict", "Этот ключ уже связан с другим запросом")
    return previous


def bind_intent(
    db: Session, intent: Intent, operation_id: UUID | None, response: dict[str, Any] | None = None
) -> None:
    previous = lookup_intent(db, intent)
    if previous is not None:
        if (previous.operation_id, previous.response) != (operation_id, response):
            raise ApiError(409, "idempotency_conflict", "Этот ключ уже связан с другим результатом")
        return
    db.add(
        QueueIntent(
            actor_id=intent.actor_id,
            key=intent.key,
            fingerprint=intent.fingerprint,
            operation_id=operation_id,
            response=response,
        )
    )
    db.flush()


def _new_job(
    db: Session, spec: JobSpec, epoch_id: UUID, *, parent_id: UUID | None = None
) -> BackgroundJob:
    now = db_now(db)
    job = BackgroundJob(
        kind=spec.kind,
        domain_id=spec.domain_id,
        scope_key=spec.scope_key,
        domain_key=spec.scope_key if spec.kind == "monitor" else spec.domain_key,
        input_digest=spec.input_digest,
        inputs=spec.inputs,
        trigger=spec.trigger,
        actor_id=spec.actor_id,
        admission="authorized_retry" if parent_id else "new",
        epoch_id=epoch_id,
        parent_id=parent_id,
        scheduled_for=spec.scheduled_for,
        state="queued",
        queued_at=now,
        available_at=now,
        max_attempts=get_settings().queue_max_attempts,
    )
    db.add(job)
    db.flush()
    return job


def runtime_enabled(epoch_id: UUID | None) -> bool:
    settings = get_settings()
    return bool(
        settings.queue_execution_enabled
        and epoch_id is not None
        and (
            settings.queue_runtime_epoch == epoch_id
            or (
                settings.app_env == "test"
                and "PYTEST_CURRENT_TEST" in os.environ
                and settings.queue_runtime_epoch is None
            )
        )
    )


def accepting(db: Session) -> bool:
    gate = db.scalar(select(QueueControl).execution_options(populate_existing=True))
    return gate is not None and gate.mode == "open" and runtime_enabled(gate.epoch_id)


def require_admission(db: Session) -> None:
    if not accepting(db):
        raise ApiError(503, "queue_paused", "Приём фоновых операций закрыт")


def _admitting_epoch(db: Session) -> UUID:
    gate = control(db)
    if gate.mode != "open" or gate.epoch_id is None or not runtime_enabled(gate.epoch_id):
        raise ApiError(503, "queue_paused", "Приём фоновых операций закрыт")
    return gate.epoch_id


def assert_scope_available(db: Session, kind: str, scope_key: str) -> None:
    scope = lock_scope(db, kind, scope_key)
    if scope.blocked_operation_id:
        blocked = db.get(BackgroundJob, scope.blocked_operation_id)
        assert blocked is not None
        raise ApiError(
            409,
            "payment_confirmation_required",
            UNKNOWN_MESSAGE,
            {"operation_id": str(blocked.id), "revision": blocked.revision},
        )


def enqueue(
    db: Session,
    spec: JobSpec,
    intent: Intent | None = None,
    *,
    create_domain: Callable[[], UUID] | None = None,
    require_intent_after_terminal: bool = False,
) -> BackgroundJob:
    """Find or persist an operation in the caller's domain transaction. Never publish here."""
    if spec.kind not in QUEUE_KINDS:
        raise ValueError("Unknown operation kind")
    if spec.scheduled_for is not None and (spec.kind, spec.trigger) != ("monitor", "schedule"):
        raise ValueError("A planned slot is only valid for scheduled monitoring")
    if intent is not None and (stored := lookup_intent(db, intent)) is not None:
        result = db.get(BackgroundJob, stored.operation_id) if stored.operation_id else None
        if result is None:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с пакетной операцией")
        return result
    if intent is not None:
        if spec.actor_id not in (None, intent.actor_id):
            raise ValueError("Intent actor differs from operation actor")
        spec = replace(spec, actor_id=intent.actor_id)
    epoch = _admitting_epoch(db)
    assert_scope_available(db, spec.kind, spec.scope_key)
    jobs = select(BackgroundJob).where(BackgroundJob.kind == spec.kind)
    domain_key = spec.scope_key if spec.kind == "monitor" else spec.domain_key
    if spec.kind in RUN_MODELS:
        job = db.scalar(jobs.where(BackgroundJob.domain_id == spec.domain_id))
    else:
        job = db.scalar(
            jobs.where(
                BackgroundJob.domain_id == spec.domain_id,
                BackgroundJob.domain_key == domain_key,
                BackgroundJob.parent_id.is_(None),
            )
        )
    slot = None
    if spec.scheduled_for is not None:
        slot = db.get(QueueScheduleSlot, (spec.scope_key, spec.scheduled_for))
        if slot is not None:
            job = db.get(BackgroundJob, slot.operation_id)
            assert job is not None
    if job is None:
        job = db.scalar(
            jobs.where(
                BackgroundJob.domain_key == domain_key,
                BackgroundJob.state.in_(QUEUE_ACTIVE),
            )
        )
    if job is None:
        held = db.scalar(
            jobs.where(
                BackgroundJob.domain_key == domain_key,
                BackgroundJob.state == "held",
                BackgroundJob.reason_code.is_distinct_from("legacy_missed_slot"),
            ).limit(1)
        )
        if held is not None:
            raise ApiError(409, "operation_held", "Историческая операция удержана до сверки")
        if (
            require_intent_after_terminal
            and intent is None
            and db.scalar(
                jobs.where(
                    BackgroundJob.domain_key == domain_key,
                    BackgroundJob.input_digest == spec.input_digest,
                    BackgroundJob.state.in_(TERMINAL),
                ).limit(1)
            )
            is not None
        ):
            raise ApiError(409, "intent_key_required", "Для нового запуска нужен Idempotency-Key")
        if create_domain is not None:
            spec = replace(spec, domain_id=create_domain())
        job = _new_job(db, spec, epoch)
    if job.state == "held" or (job.state in QUEUE_ACTIVE and job.epoch_id != epoch):
        raise ApiError(409, "operation_held", "Операция удержана до сверки")
    if spec.scheduled_for is not None and slot is None:
        db.add(
            QueueScheduleSlot(
                scope_key=spec.scope_key,
                scheduled_for=spec.scheduled_for,
                operation_id=job.id,
            )
        )
        db.flush()
    if intent is not None:
        bind_intent(db, intent, job.id)
    return job


def authorize_retry(
    db: Session,
    parent_id: UUID,
    intent: Intent,
    expected_revision: int,
    reason: str,
    acknowledge_possible_charge: bool,
    create_domain: Callable[[BackgroundJob], UUID],
) -> BackgroundJob:
    """Use after caller locks/validates the domain, rights, budget and unchanged input."""
    previous = lookup_intent(db, intent)
    if previous is not None:
        child = db.get(BackgroundJob, previous.operation_id) if previous.operation_id else None
        if child is None or child.parent_id != parent_id:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        return child
    identity = db.get(BackgroundJob, parent_id)
    if identity is None:
        raise ApiError(404, "not_found", "Операция не найдена")
    epoch = _admitting_epoch(db)
    scope = lock_scope(db, identity.kind, identity.scope_key)
    parent = lock_job(db, parent_id)
    assert parent is not None
    child = db.scalar(select(BackgroundJob).where(BackgroundJob.parent_id == parent_id))
    if child is not None:
        raise ApiError(
            409, "retry_already_authorized", "Повтор уже разрешён", {"operation_id": str(child.id)}
        )
    if parent.revision != expected_revision:
        raise ApiError(409, "operation_changed", "Состояние операции изменилось")
    if parent.state != "unknown" or scope.blocked_operation_id != parent.id:
        raise ApiError(409, "retry_not_allowed", "Эту операцию нельзя повторить")
    reason = reason.strip()
    if not acknowledge_possible_charge or not 1 <= len(reason) <= 500:
        raise ApiError(422, "validation_error", "Подтвердите риск оплаты и укажите причину")
    blocked_attempt = _authorization_attempt(db, parent.id)
    operation = _new_job(
        db,
        JobSpec(
            kind=parent.kind,
            domain_id=create_domain(parent),
            domain_key=parent.domain_key,
            scope_key=parent.scope_key,
            input_digest=parent.input_digest,
            inputs=parent.inputs,
            actor_id=intent.actor_id,
            trigger="retry_authorized",
        ),
        epoch,
        parent_id=parent.id,
    )
    db.add(
        QueueRetryAuthorization(
            parent_id=parent.id,
            child_id=operation.id,
            actor_id=intent.actor_id,
            attempt_id=blocked_attempt,
            intent_key=intent.key,
            reason=reason,
            acknowledged=True,
        )
    )
    parent.revision += 1
    scope.blocked_operation_id = operation.id
    bind_intent(db, intent, operation.id)
    return operation


def dispatchable_ids(limit: int = 100, *, operation_id: UUID | None = None) -> list[UUID]:
    """Read committed due IDs only. The caller performs Redis I/O after this session closes."""
    if not get_settings().queue_execution_enabled:
        return []
    with session_factory()() as db:
        if not accepting(db):
            return []
        now = db_now(db)
        return list(
            db.scalars(
                select(BackgroundJob.id)
                .join(QueueControl, QueueControl.epoch_id == BackgroundJob.epoch_id)
                .join(
                    QueueScope,
                    (QueueScope.kind == BackgroundJob.kind)
                    & (QueueScope.scope_key == BackgroundJob.scope_key),
                )
                .where(
                    QueueControl.mode == "open",
                    BackgroundJob.kind != "direct",
                    BackgroundJob.id == operation_id if operation_id is not None else text("true"),
                    BackgroundJob.state.in_(DUE),
                    BackgroundJob.available_at <= now,
                    (QueueScope.blocked_operation_id.is_(None))
                    | (QueueScope.blocked_operation_id == BackgroundJob.id),
                    BackgroundJob.dispatched_at.is_(None)
                    | (
                        BackgroundJob.dispatched_at
                        <= now - timedelta(seconds=get_settings().queue_redispatch_seconds)
                    ),
                )
                .order_by(BackgroundJob.available_at, BackgroundJob.id)
                .limit(max(0, min(limit, 1000)))
            )
        )


def note_dispatched(operation_id: UUID) -> None:
    with session_factory().begin() as db:
        db.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.id == operation_id,
                BackgroundJob.state.in_(DUE),
                BackgroundJob.available_at <= func.clock_timestamp(),
            )
            .values(dispatched_at=func.clock_timestamp())
        )


@dataclass(frozen=True)
class _Owner:
    pid: int
    started_at: datetime


@contextmanager
def _advisory(operation_id: UUID) -> Iterator[_Owner | None]:
    key = _key("execution", str(operation_id))
    with get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        if not conn.scalar(select(func.pg_try_advisory_lock(key))):
            yield None
            return
        try:
            pid, started = conn.execute(
                text("SELECT pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()")
            ).one()
            yield _Owner(pid, started)
        finally:
            if not conn.invalidated:
                try:
                    conn.execute(select(func.pg_advisory_unlock(key)))
                except DBAPIError:
                    conn.invalidate()


def live(db: Session, job: BackgroundJob, token: UUID, *, starting: bool = False) -> bool:
    gate = control(db)
    modes = ("open",) if starting else ("open", "draining")
    if (
        not runtime_enabled(gate.epoch_id)
        or gate.mode not in modes
        or job.epoch_id != gate.epoch_id
        or job.state != "running"
        or job.claim_token != token
        or job.lease_until is None
        or job.lease_until <= db_now(db)
    ):
        return False
    key = _key("execution", str(job.id))
    return bool(
        db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' AND l.granted AND l.mode = 'ExclusiveLock' "
                "AND l.objsubid = 1 AND l.database = (SELECT oid FROM pg_database "
                "WHERE datname = current_database()) AND l.pid = :pid "
                "AND a.backend_start = :started "
                "AND l.classid::bigint = :hi AND l.objid::bigint = :lo)"
            ),
            {
                "pid": job.lock_pid,
                "started": job.lock_backend_start,
                "hi": (key >> 32) & 0xFFFFFFFF,
                "lo": key & 0xFFFFFFFF,
            },
        )
    )


@contextmanager
def claim(operation_id: UUID, *, direct: bool = False) -> Iterator[Execution | None]:
    """Hold the session advisory lock for the full execution; duplicate UUIDs are harmless."""
    if not get_settings().queue_execution_enabled:
        yield None
        return
    with _advisory(operation_id) as owner:
        execution = None
        if owner is not None:
            with session_factory().begin() as db:
                gate = control(db)
                identity = db.get(BackgroundJob, operation_id)
                if (
                    gate.mode == "open"
                    and runtime_enabled(gate.epoch_id)
                    and identity is not None
                    and (identity.kind == "direct") == direct
                    and identity.epoch_id == gate.epoch_id
                ):
                    scope = lock_scope(db, identity.kind, identity.scope_key)
                    job = lock_job(db, operation_id)
                    assert job is not None
                    now = db_now(db)
                    if (
                        job.state in DUE
                        and job.available_at is not None
                        and job.available_at <= now
                        and scope.blocked_operation_id in (None, job.id)
                    ):
                        if job.attempt >= job.max_attempts:
                            transition(job, "failed", now, "retry_exhausted")
                            if scope.blocked_operation_id == job.id:
                                scope.blocked_operation_id = None
                        else:
                            token = uuid4()
                            job.state, job.claim_token = "running", token
                            job.reason_code = None
                            job.revision += 1
                            job.attempt += 1
                            job.lock_pid, job.lock_backend_start = owner.pid, owner.started_at
                            job.started_at = job.heartbeat_at = now
                            job.lease_until = now + timedelta(
                                seconds=get_settings().queue_lease_seconds
                            )
                            execution = Execution(job.id, token, job.attempt, job.max_attempts)
        context_token = current_execution.set(execution)
        try:
            yield execution
        finally:
            current_execution.reset(context_token)


def heartbeat(operation_id: UUID, token: UUID) -> bool:
    with session_factory().begin() as db:
        control(db)
        job = lock_job(db, operation_id)
        if job is None or not live(db, job, token):
            return False
        now = db_now(db)
        job.heartbeat_at = now
        job.lease_until = now + timedelta(seconds=get_settings().queue_lease_seconds)
        return True


def transition(job: BackgroundJob, state: str, now: datetime, reason: str | None) -> None:
    job.state, job.reason_code = state, reason
    job.revision += 1
    job.claim_token = job.lease_until = None
    job.lock_pid = job.lock_backend_start = None
    job.finished_at = now if state in TERMINAL else None
    if state == "retry":
        seconds = get_settings().queue_retry_delay_seconds * 2 ** (job.attempt - 1)
        job.available_at = now + timedelta(seconds=min(300, seconds))
        job.dispatched_at = None


def has_confirmed_artifact(db: Session, operation_id: UUID) -> bool:
    return (
        db.scalar(
            select(PaidAttempt.id)
            .join(PaidStep)
            .where(
                PaidStep.operation_id == operation_id,
                PaidAttempt.state == "confirmed_result",
                PaidAttempt.reconcile_required.is_(False),
                PaidAttempt.evidence["result_ref"].as_string().is_not(None),
            )
            .limit(1)
        )
        is not None
    )


def unresolved_attempt(db: Session, operation_id: UUID) -> UUID | None:
    return db.scalar(
        select(PaidAttempt.id)
        .join(PaidStep)
        .where(
            PaidStep.operation_id == operation_id,
            PaidAttempt.state.in_(("possibly_sent", "unknown")),
        )
        .order_by(PaidAttempt.reserved_at, PaidAttempt.id)
        .limit(1)
    )


def _authorization_attempt(db: Session, operation_id: UUID) -> UUID | None:
    attempts = list(
        db.scalars(
            select(PaidAttempt.id)
            .join(PaidStep)
            .where(PaidStep.operation_id == operation_id, PaidAttempt.reason_code.is_not(None))
            .order_by(PaidAttempt.reserved_at, PaidAttempt.id)
            .limit(2)
        )
    )
    if len(attempts) > 1:
        raise ApiError(409, "retry_not_allowed", "Требуется сверка нескольких обращений")
    return next(iter(attempts), None)


def _nonretryable_receipt(db: Session, operation_id: UUID) -> bool:
    latest = db.execute(
        select(
            PaidAttempt.state,
            PaidAttempt.evidence,
            PaidStep.requested_model,
            PaidStep.provider,
            PaidStep.request_meta,
        )
        .join(PaidStep)
        .where(PaidStep.operation_id == operation_id)
        .distinct(PaidAttempt.step_id)
        .order_by(PaidAttempt.step_id, PaidAttempt.attempt_no.desc())
    )
    return any(
        (state == "confirmed_error" and evidence.get("safe_to_retry") is not True)
        or (
            state == "confirmed_result"
            and model
            and not matches_requested_model(
                model, evidence.get("actual_model"), provider, meta.get("endpoint")
            )
        )
        for state, evidence, model, provider, meta in latest
    )


def close_unknown(db: Session, job: BackgroundJob, scope: QueueScope) -> None:
    if scope.blocked_operation_id is None:
        scope.blocked_operation_id = job.id
    if job.state not in (*QUEUE_ACTIVE, "held"):
        return
    now = db_now(db)
    transition(job, "unknown", now, PAYMENT_UNKNOWN)
    model = RUN_MODELS.get(job.kind)
    if model is not None:
        db.execute(
            update(model)
            .where(
                model.id == job.domain_id,
                model.status.in_(("queued", "running")),
            )
            .values(status="failed", error=UNKNOWN_MESSAGE, finished_at=now)
        )
    elif job.kind == "index":
        newer = (
            select(BackgroundJob.id)
            .where(
                BackgroundJob.kind == "index",
                BackgroundJob.domain_id == job.domain_id,
                BackgroundJob.id != job.id,
                BackgroundJob.created_at > job.created_at,
            )
            .exists()
        )
        db.execute(
            update(KnowledgeItem)
            .where(
                KnowledgeItem.id == job.domain_id,
                KnowledgeItem.index_status == "pending",
                ~newer,
            )
            .values(index_status="failed", index_error=UNKNOWN_MESSAGE)
        )


def finish(
    db: Session,
    operation_id: UUID,
    token: UUID,
    state: Literal["done", "failed", "retry"],
    reason: str | None = None,
) -> None:
    """Stage domain changes and finish in the same transaction; make this the last DB step."""
    control(db)
    identity = db.get(BackgroundJob, operation_id)
    if identity is None:
        raise LeaseLost
    scope = lock_scope(db, identity.kind, identity.scope_key)
    job = lock_job(db, operation_id)
    if job is None or not live(db, job, token) or scope.blocked_operation_id not in (None, job.id):
        raise LeaseLost
    if unresolved_attempt(db, job.id):
        raise LeaseLost("A possibly sent request must be resolved or held before completing")
    if state == "retry":
        if _nonretryable_receipt(db, job.id):
            raise ValueError("A confirmed permanent failure cannot be retried")
        if job.attempt >= job.max_attempts:
            state, reason = "failed", "retry_exhausted"
    transition(job, state, db_now(db), reason)
    if state in ("done", "failed") and scope.blocked_operation_id == job.id:
        scope.blocked_operation_id = None
    db.flush()
    db.info["queue_finished"] = (db.get_transaction(), job.id)


def recover(
    operation_id: UUID,
    *,
    domain_committed: Callable[[Session, BackgroundJob], bool | str | None],
    synchronize: Callable[[Session, BackgroundJob, str, str | None], None] | None = None,
) -> str | None:
    """Reconcile one exact UUID after expiry; callers supply proof of a prior domain commit."""
    if not get_settings().queue_execution_enabled:
        return None
    with _advisory(operation_id) as owner:
        if owner is None:
            return None
        with session_factory().begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '500ms'"))
            identity = db.get(BackgroundJob, operation_id)
            if identity is None:
                return None
            lock_domain(db, identity)
            gate = control(db)
            scope = lock_scope(db, identity.kind, identity.scope_key)
            job = lock_job(db, operation_id)
            now = db_now(db)
            if (
                job is None
                or gate.mode == "closed"
                or not runtime_enabled(gate.epoch_id)
                or job.epoch_id != gate.epoch_id
                or job.state != "running"
                or job.lease_until is None
                or job.lease_until > now
            ):
                return None
            unresolved = unresolved_attempt(db, job.id)
            if unresolved is not None:
                attempt = db.get(PaidAttempt, unresolved)
                assert attempt is not None
                attempt.state, attempt.reason_code = "unknown", "worker_interrupted"
                close_unknown(db, job, scope)
                return job.state
            outcome = domain_committed(db, job)
            if outcome == "failed":
                state, reason = "failed", "operation_failed"
            elif outcome is True or outcome == "done":
                state, reason = "done", None
            elif job.kind == "direct" and not has_confirmed_artifact(db, job.id):
                state, reason = "failed", "worker_interrupted"
            elif _nonretryable_receipt(db, job.id):
                state, reason = "failed", "provider_rejected"
            elif job.attempt >= job.max_attempts:
                state, reason = "failed", "retry_exhausted"
            else:
                state, reason = "retry", "worker_interrupted"
            if synchronize is not None:
                synchronize(db, job, state, reason)
            transition(job, state, now, reason)
            if state in ("done", "failed") and scope.blocked_operation_id == job.id:
                scope.blocked_operation_id = None
            return state
