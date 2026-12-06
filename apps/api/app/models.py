"""ORM-модели итерации 1: пользователи/роли/сессии/аудит + персоны и версии паспортов.

Инварианты, которые нельзя обойти даже прямым SQL, продублированы триггерами в миграции:
- persona_versions: содержимое не-draft версии неизменяемо;
- persona_source_materials: исходная легенда неизменяема и не удаляется.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    cast,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import UserDefinedType

from app.db import Base

ROLE_CODES = ("admin", "editor", "author", "operator")

PERSONA_STATUSES = (
    "draft",
    "pending_approval",
    "active",
    "needs_revision",
    "suspended",
    "archived",
)
VERSION_STATES = ("draft", "active", "superseded", "suspended")


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# E-040. Queue state and the payment ledger are separate from domain reports.
QUEUE_KINDS = (
    "validation",
    "lab",
    "understanding",
    "monitor",
    "index",
    "signal",
    "skill_card",
    "direct",
    "task_context",
)
QUEUE_ACTIVE = ("queued", "running", "retry")
QUEUE_STATES = ("held", *QUEUE_ACTIVE, "unknown", "done", "failed")
RUN_KINDS_SQL = "kind IN ('validation','lab','understanding','monitor','skill_card')"


class QueueEpoch(Base):
    __tablename__ = "queue_epochs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    reason: Mapped[str] = mapped_column(String(500))


class QueueControl(Base):
    __tablename__ = "queue_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("mode IN ('closed','open','draining')", name="mode_valid"),
        CheckConstraint("mode = 'closed' OR epoch_id IS NOT NULL", name="open_requires_epoch"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    mode: Mapped[str] = mapped_column(String(16), server_default="closed")
    epoch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("queue_epochs.id"))
    maintenance_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BackgroundJob(Base):
    __tablename__ = "background_jobs"
    __table_args__ = (
        CheckConstraint(f"kind IN {QUEUE_KINDS}", name="kind_valid"),
        CheckConstraint(f"state IN {QUEUE_STATES}", name="state_valid"),
        CheckConstraint(
            "attempt BETWEEN 0 AND max_attempts AND max_attempts BETWEEN 1 AND 10 AND revision > 0",
            name="limits_valid",
        ),
        CheckConstraint(
            "(state = 'running') = (claim_token IS NOT NULL AND lease_until IS NOT NULL "
            "AND lock_pid IS NOT NULL AND lock_backend_start IS NOT NULL)",
            name="lease_valid",
        ),
        CheckConstraint(
            "state NOT IN ('queued','running','retry') OR (epoch_id IS NOT NULL "
            "AND queued_at IS NOT NULL AND available_at IS NOT NULL)",
            name="admission_required",
        ),
        CheckConstraint(
            "scheduled_for IS NULL OR (kind = 'monitor' AND trigger = 'schedule')",
            name="schedule_valid",
        ),
        CheckConstraint(
            "kind <> 'monitor' OR (domain_key = scope_key AND "
            "(trigger = 'schedule') = (scheduled_for IS NOT NULL))",
            name="monitor_key_valid",
        ),
        Index("ix_jobs_due", "epoch_id", "state", "available_at"),
        Index("ix_jobs_lease", "state", "lease_until"),
        Index(
            "uq_jobs_direct_action",
            "domain_id",
            unique=True,
            postgresql_where=text("kind = 'direct'"),
        ),
        Index("ix_jobs_scope", "kind", "scope_key"),
        Index(
            "uq_jobs_active_key",
            "kind",
            "domain_key",
            unique=True,
            postgresql_where=text(f"state IN {QUEUE_ACTIVE}"),
        ),
        Index(
            "uq_jobs_domain_run",
            "kind",
            "domain_id",
            unique=True,
            postgresql_where=text(RUN_KINDS_SQL),
        ),
        Index(
            "uq_jobs_generation",
            "kind",
            "domain_id",
            "domain_key",
            unique=True,
            postgresql_where=text("kind IN ('index','signal') AND parent_id IS NULL"),
        ),
        UniqueConstraint("kind", "scope_key", "scheduled_for", name="uq_jobs_schedule"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String(32))
    domain_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    domain_key: Mapped[str] = mapped_column(String(256))
    scope_key: Mapped[str] = mapped_column(String(256))
    input_digest: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    direct_response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    trigger: Mapped[str] = mapped_column(String(32))
    admission: Mapped[str] = mapped_column(String(32))
    epoch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("queue_epochs.id"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("background_jobs.id"), unique=True
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lock_pid: Mapped[int | None] = mapped_column(Integer)
    lock_backend_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason_code: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QueueScope(Base):
    __tablename__ = "queue_scopes"

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    blocked_operation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("background_jobs.id"))


class QueueScheduleSlot(Base):
    __tablename__ = "queue_schedule_slots"

    scope_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("background_jobs.id"))


class QueueIntent(Base):
    __tablename__ = "queue_intents"

    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("background_jobs.id"))
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QueueRetryAuthorization(Base):
    __tablename__ = "queue_retry_authorizations"
    __table_args__ = (
        CheckConstraint("length(btrim(reason)) BETWEEN 1 AND 500", name="reason_valid"),
        CheckConstraint("acknowledged", name="risk_acknowledged"),
    )

    parent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("background_jobs.id"), primary_key=True)
    child_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("background_jobs.id"), unique=True)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("queue_paid_attempts.id"), unique=True
    )
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    intent_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    reason: Mapped[str] = mapped_column(String(500))
    acknowledged: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QueueJobEvent(Base):
    __tablename__ = "queue_job_events"

    operation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("background_jobs.id"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int] = mapped_column(Integer)
    reason_code: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaidStep(Base):
    __tablename__ = "queue_paid_steps"
    __table_args__ = (
        UniqueConstraint(
            "operation_id", "stage", "unit_key", "input_digest", name="uq_paid_step_input"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("background_jobs.id"))
    stage: Mapped[str] = mapped_column(String(64))
    unit_key: Mapped[str] = mapped_column(String(256))
    input_digest: Mapped[str] = mapped_column(String(64))
    requested_model: Mapped[str | None] = mapped_column(String(200))
    provider: Mapped[str] = mapped_column(String(128))
    request_meta: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    reused_from_step_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("queue_paid_steps.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaidAttempt(Base):
    __tablename__ = "queue_paid_attempts"
    __table_args__ = (
        UniqueConstraint("step_id", "attempt_no", name="uq_paid_attempt_number"),
        CheckConstraint("attempt_no BETWEEN 1 AND 3", name="attempt_limit"),
        CheckConstraint(
            "amount IS NULL OR (amount >= 0 AND currency IS NOT NULL AND cost_kind IS NOT NULL)",
            name="known_cost_valid",
        ),
        CheckConstraint(
            "(budget_upper_rub IS NULL AND tariff_version IS NULL) OR "
            "(budget_upper_rub IS NOT NULL AND budget_upper_rub >= 0 "
            "AND tariff_version IS NOT NULL)",
            name="budget_quote_valid",
        ),
        CheckConstraint(
            "state IN ('possibly_sent','unknown','confirmed_result','confirmed_error')",
            name="state_valid",
        ),
        Index(
            "uq_paid_attempt_unresolved",
            "step_id",
            unique=True,
            postgresql_where=text("state = 'possibly_sent'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    step_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("queue_paid_steps.id"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    operation_attempt: Mapped[int] = mapped_column(Integer)
    reservation_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    reservation_epoch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("queue_epochs.id"))
    send_consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), unique=True, default=_uuid
    )
    state: Mapped[str] = mapped_column(String(24))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(26, 12))
    budget_upper_rub: Mapped[Decimal | None] = mapped_column(Numeric(26, 12))
    tariff_version: Mapped[str | None] = mapped_column(String(128))
    currency: Mapped[str | None] = mapped_column(String(16))
    cost_kind: Mapped[str | None] = mapped_column(String(64))
    ai_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ai_runs.id"), unique=True)
    reconcile_required: Mapped[bool] = mapped_column(Boolean, default=False)
    reason_code: Mapped[str | None] = mapped_column(String(48))
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PaidReceipt(Base):
    __tablename__ = "queue_paid_receipts"
    __table_args__ = (UniqueConstraint("attempt_id", "digest", name="uq_paid_receipt_evidence"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    attempt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("queue_paid_attempts.id"))
    digest: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(24))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB)
    conflict: Mapped[bool] = mapped_column(Boolean)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PaidArtifact(Base):
    __tablename__ = "queue_paid_artifacts"
    __table_args__ = (UniqueConstraint("attempt_id", "digest", name="uq_paid_artifact_digest"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    attempt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("queue_paid_attempts.id"))
    digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Role(Base):
    __tablename__ = "roles"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)


class User(TimestampMixin, Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    role_links: Mapped[list["UserRole"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def roles(self) -> set[str]:
        return {link.role_code for link in self.role_links}


class UserRole(Base):
    __tablename__ = "user_roles"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role_code: Mapped[str] = mapped_column(String(32), ForeignKey("roles.code"), primary_key=True)


class UserSession(Base):
    __tablename__ = "user_sessions"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user: Mapped[User] = relationship(lazy="joined")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), index=True)
    entity_version: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64))
    actor: Mapped[User | None] = relationship(lazy="joined")


class Persona(TimestampMixin, Base):
    __tablename__ = "personas"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','pending_approval','active',"
            "'needs_revision','suspended','archived')",
            name="status_valid",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    short_context: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="draft", nullable=False, index=True)
    status_before_archive: Mapped[str | None] = mapped_column(String(32))
    creation_mode: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    is_seed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persona_versions.id", use_alter=True, name="fk_personas_active_version"),
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    versions: Mapped[list["PersonaVersion"]] = relationship(
        back_populates="persona",
        foreign_keys="PersonaVersion.persona_id",
        order_by="(PersonaVersion.version_major, PersonaVersion.version_minor)",
    )


class PersonaVersion(Base):
    __tablename__ = "persona_versions"
    __table_args__ = (
        UniqueConstraint("persona_id", "version_major", "version_minor", name="uq_persona_version"),
        CheckConstraint("state IN ('draft','active','superseded','suspended')", name="state_valid"),
        Index(
            "uq_persona_one_draft",
            "persona_id",
            unique=True,
            postgresql_where=text("state = 'draft'"),
        ),
        Index(
            "uq_persona_one_active",
            "persona_id",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_major: Mapped[int] = mapped_column(Integer, nullable=False)
    version_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    passport: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_versions.id")
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    persona: Mapped[Persona] = relationship(back_populates="versions", foreign_keys=[persona_id])
    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    updated_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[updated_by_id])

    @property
    def label(self) -> str:
        return f"{self.version_major}.{self.version_minor}"


class PersonaSourceMaterial(Base):
    """Исходный материал (например, стартовая легенда). Неизменяем."""

    __tablename__ = "persona_source_materials"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # original_legend
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# Итерация 2: интервью, очередь предложений ИИ, учёт вызовов ИИ
# ---------------------------------------------------------------------------


class InterviewSession(Base):
    """ИИ-интервью по черновику: адаптивные раунды по 3–5 вопросов (ТЗ §3)."""

    __tablename__ = "persona_interview_sessions"
    __table_args__ = (
        Index(
            "uq_interview_active_persona",
            "persona_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        CheckConstraint("status IN ('active','completed')", name="interview_status_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_versions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    rounds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship(lazy="joined")
    questions: Mapped[list["InterviewAnswer"]] = relationship(
        order_by="(InterviewAnswer.round_no, InterviewAnswer.position)",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class InterviewAnswer(Base):
    """Вопрос интервью и ответ редактора: уточнение внутренней модели, не «реальная биография»."""

    __tablename__ = "persona_interview_answers"
    __table_args__ = (
        CheckConstraint(
            "answer_kind IS NULL OR answer_kind IN ('answered','unknown','skipped')",
            name="answer_kind_valid",
        ),
        UniqueConstraint("session_id", "round_no", "position", name="uq_interview_question"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persona_interview_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    why: Mapped[str] = mapped_column(Text, default="", nullable=False)
    field_paths: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    answer_kind: Mapped[str | None] = mapped_column(String(16))
    answer_text: Mapped[str | None] = mapped_column(Text)
    answered_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChangeProposal(Base):
    """Предложение ИИ по одному полю или нарративу черновика.

    Исходное предложение (proposed_*) неизменно; правка редактора хранится отдельно (edited_*).
    В паспорт попадает только через accept: сервер, optimistic lock, аудит.
    """

    __tablename__ = "persona_change_proposals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','accepted','rejected','stale')", name="proposal_status_valid"
        ),
        CheckConstraint(
            "proposed_certainty IN ('defined','hypothesis')", name="proposal_certainty_valid"
        ),
        Index("ix_proposals_version_status", "version_id", "status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_versions.id", ondelete="CASCADE"), nullable=False
    )
    # interview | deepen | validation | field
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    interview_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_interview_sessions.id", ondelete="SET NULL")
    )
    # section.field или section.narrative
    field_path: Mapped[str] = mapped_column(String(64), nullable=False)
    before_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    proposed_value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    proposed_certainty: Mapped[str] = mapped_column(String(16), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, default="", nullable=False)
    related_paths: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    base_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    edited_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    edited_certainty: Mapped[str | None] = mapped_column(String(16))
    decision_note: Mapped[str | None] = mapped_column(Text)
    stale_reason: Mapped[str | None] = mapped_column(Text)
    generator: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    decided_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[decided_by_id])


class AnalysisTask(Base):
    __tablename__ = "analysis_tasks"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')", name="status_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    selected_topic_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    skill_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    perspective_plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    result_plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AnalysisTaskMaterial(Base):
    __tablename__ = "analysis_task_materials"
    __table_args__ = (
        UniqueConstraint("task_id", "position"),
        CheckConstraint("role IN ('comment','publication','supplement')", name="role_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    extraction_status: Mapped[str] = mapped_column(String(16), nullable=False)
    extraction_note: Mapped[str] = mapped_column(Text, nullable=False)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stored_files.id")
    )


class AiRun(Base):
    """Трасса вызова ИИ: навык, модель, статус, токены, задержка, ошибка (учёт расхода, ТЗ §6)."""

    __tablename__ = "ai_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    skill: Mapped[str] = mapped_column(String(64), nullable=False)
    skill_version: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | error
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64), index=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    cost_rub: Mapped[float | None] = mapped_column()


# ---------------------------------------------------------------------------
# Итерация 2: проверка целостности паспорта и «светофор» согласованности
# ---------------------------------------------------------------------------


class ValidationRun(Base):
    """Полная проверка паспорта ИИ. Действительна только для своего content_hash (ТЗ §3)."""

    __tablename__ = "persona_validation_runs"
    __table_args__ = (
        CheckConstraint("kind IN ('check','final')", name="validation_kind_valid"),
        CheckConstraint(
            "status IN ('queued','running','done','failed')", name="validation_status_valid"
        ),
        Index("ix_validation_version_hash", "version_id", "content_hash"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_versions.id", ondelete="CASCADE"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # check | final
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    model: Mapped[str | None] = mapped_column(String(128))
    summary: Mapped[str | None] = mapped_column(Text)
    critical_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    warning_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    info_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    started_by: Mapped[User | None] = relationship(lazy="joined")
    issues: Mapped[list["ValidationIssue"]] = relationship(
        order_by="(ValidationIssue.severity_rank, ValidationIssue.position)",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class ValidationIssue(Base):
    """Замечание проверки: проблема, поля, серьёзность, аргументация, предложенное исправление."""

    __tablename__ = "persona_validation_issues"
    __table_args__ = (
        CheckConstraint("severity IN ('critical','warning','info')", name="issue_severity_valid"),
        CheckConstraint(
            "kind IN ('contradiction','unspecified','unusual_compatible')",
            name="issue_kind_valid",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persona_validation_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    severity_rank: Mapped[int] = mapped_column(Integer, nullable=False)  # 0 critical … 2 info
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    field_paths: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    suggestion: Mapped[str | None] = mapped_column(Text)
    fix_field_path: Mapped[str | None] = mapped_column(String(64))
    fix_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_change_proposals.id", ondelete="SET NULL")
    )


class ConsistencySignal(Base):
    """«Светофор» согласованности: быстрый вероятностный ответ Decisions API для content_hash.

    Это подсказка, а не проверка: барьер активации опирается только на ValidationRun(final).
    """

    __tablename__ = "persona_consistency_signals"
    __table_args__ = (
        CheckConstraint(
            "level IN ('green','yellow','red','unavailable','error')", name="signal_level_valid"
        ),
        Index("ix_signal_version_hash", "version_id", "content_hash"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persona_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    p_conflict: Mapped[float | None] = mapped_column()
    severity: Mapped[str | None] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# Итерация 2: лаборатория (6 групп испытаний, PROJECT_CONTEXT §7.3)
# ---------------------------------------------------------------------------

LAB_GROUPS = ("biography", "character", "competence", "perception", "language", "uncertainty")


class LabRun(Base):
    """Прогон лаборатории по стандартному набору тестов.

    Действителен только для своего content_hash.
    """

    __tablename__ = "persona_test_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')", name="lab_status_valid"),
        Index("ix_lab_version_hash", "version_id", "content_hash"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    persona_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persona_versions.id", ondelete="CASCADE"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    suite_version: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    models: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    pass_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    warning_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    critical_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    started_by: Mapped[User | None] = relationship(lazy="joined")
    results: Mapped[list["LabResult"]] = relationship(
        order_by="LabResult.position", cascade="all, delete-orphan", lazy="selectin"
    )


class LabResult(Base):
    """Результат одного тест-кейса: ответ модели персоны, вердикт, уверенность, объяснение."""

    __tablename__ = "persona_test_results"
    __table_args__ = (
        CheckConstraint("verdict IN ('pass','warning','critical')", name="lab_verdict_valid"),
        CheckConstraint(
            "lab_group IN ('biography','character','competence','perception',"
            "'language','uncertainty')",
            name="lab_group_valid",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persona_test_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    lab_group: Mapped[str] = mapped_column(String(16), nullable=False)
    case_key: Mapped[str] = mapped_column(String(48), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    response: Mapped[str] = mapped_column(Text, nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float | None] = mapped_column()
    explanation: Mapped[str | None] = mapped_column(Text)
    suggestion: Mapped[str | None] = mapped_column(Text)


# ---------- итерация 3: темы ----------

TOPIC_STATUSES = ("draft", "under_review", "active", "needs_update", "suspended", "archived")


class Topic(TimestampMixin, Base):
    """Досье реального события/вопроса (PROJECT_CONTEXT §8). Содержимое — в версиях."""

    __tablename__ = "topics"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','under_review','active','needs_update','suspended','archived')",
            name="status_valid",
        ),
        CheckConstraint("creation_mode IN ('manual','ai_suggestion')", name="mode_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    geography: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    category: Mapped[str] = mapped_column(String(100), default="", nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="draft", nullable=False, index=True)
    status_before_archive: Mapped[str | None] = mapped_column(String(32))
    creation_mode: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("topic_versions.id", use_alter=True, name="fk_topics_active_version"),
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    versions: Mapped[list["TopicVersion"]] = relationship(
        back_populates="topic",
        foreign_keys="TopicVersion.topic_id",
        order_by="(TopicVersion.version_major, TopicVersion.version_minor)",
    )


class TopicVersion(Base):
    """Версия досье. Не-draft версия неизменна (триггер в миграции 0005)."""

    __tablename__ = "topic_versions"
    __table_args__ = (
        UniqueConstraint("topic_id", "version_major", "version_minor", name="uq_topic_version"),
        CheckConstraint("state IN ('draft','active','superseded','suspended')", name="state_valid"),
        Index(
            "uq_topic_one_draft",
            "topic_id",
            unique=True,
            postgresql_where=text("state = 'draft'"),
        ),
        Index(
            "uq_topic_one_active",
            "topic_id",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_major: Mapped[int] = mapped_column(Integer, nullable=False)
    version_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    dossier: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topic_versions.id")
    )
    change_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    topic: Mapped[Topic] = relationship(back_populates="versions", foreign_keys=[topic_id])
    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    updated_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[updated_by_id])
    approved_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[approved_by_id])

    @property
    def label(self) -> str:
        return f"{self.version_major}.{self.version_minor}"


class TopicClaimFlag(Base):
    """Срочная пометка утверждения активной версии (§8.5): «не использовать как подтверждённое».

    Журнал только на добавление (триггер): текущее состояние — последняя запись по claim_id.
    Снятие пометки — новая запись `flag = 'cleared'`.
    """

    __tablename__ = "topic_claim_flags"
    __table_args__ = (
        CheckConstraint("flag IN ('refuted','disputed','stale','cleared')", name="flag_valid"),
        Index("ix_topic_claim_flags_claim", "topic_id", "claim_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topic_versions.id", ondelete="CASCADE"), nullable=False
    )
    claim_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    flag: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(String(32), default="editor", nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])


# ---------- итерация 3: источники и база знаний ----------

SOURCE_KINDS = ("official", "media", "rss", "api", "community", "file", "other")


class Source(TimestampMixin, Base):
    """Реестр источников (PROJECT_CONTEXT §9.3). Приоритет не заменяет проверку достоверности."""

    __tablename__ = "source_registry"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('official','media','rss','api','community','file','other')", name="kind_valid"
        ),
        CheckConstraint("access_method IN ('manual','web','rss','api')", name="method_valid"),
        CheckConstraint("check_interval IN ('none','4h','daily','weekly')", name="interval_valid"),
        CheckConstraint("status IN ('active','disabled')", name="status_valid"),
        CheckConstraint("priority BETWEEN 1 AND 5", name="priority_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    url: Mapped[str | None] = mapped_column(String(2000))
    kind: Mapped[str] = mapped_column(String(16), default="other", nullable=False)
    geography: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    topics: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    access_method: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)
    access_notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    check_interval: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False, index=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])


class SourceFetch(Base):
    """Журнал обращений к источнику (только добавление): проверки соединения и импорты."""

    __tablename__ = "source_fetches"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("source_registry.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    purpose: Mapped[str] = mapped_column(String(16), default="check", nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer)
    final_url: Mapped[str | None] = mapped_column(String(2000))
    bytes: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    knowledge_item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class StoredFile(Base):
    """Исходный файл (адаптер хранения «db», E-035). Содержимое неизменно."""

    __tablename__ = "stored_files"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    mime: Mapped[str] = mapped_column(String(200), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class KnowledgeItem(Base):
    """Материал базы знаний: документ, страница или текст. Материал — не утверждённый факт."""

    __tablename__ = "knowledge_items"
    __table_args__ = (
        CheckConstraint("kind IN ('file','url','text')", name="kind_valid"),
        CheckConstraint("layer IN ('global','topic')", name="layer_valid"),
        CheckConstraint(
            "extraction_status IN ('ok','partial','failed','unsupported')", name="extraction_valid"
        ),
        Index("ix_knowledge_items_search", "search_vector", postgresql_using="gin"),
        Index(
            "uq_knowledge_items_active_sha",
            "sha256",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    layer: Mapped[str] = mapped_column(String(8), default="global", nullable=False, index=True)
    format: Mapped[str] = mapped_column(String(16), nullable=False)
    mime: Mapped[str] = mapped_column(String(200), nullable=False)
    filename: Mapped[str | None] = mapped_column(String(500))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stored_files.id")
    )
    url: Mapped[str | None] = mapped_column(String(2000))
    final_url: Mapped[str | None] = mapped_column(String(2000))
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("source_registry.id", ondelete="SET NULL"), index=True
    )
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    text_chars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    extraction_status: Mapped[str] = mapped_column(String(16), nullable=False)
    extraction_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    pages_total: Mapped[int | None] = mapped_column(Integer)
    pages_with_text: Mapped[int | None] = mapped_column(Integer)
    published_at: Mapped[date | None] = mapped_column(Date)
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('russian', coalesce(title, '')), 'A') || "
            "setweight(to_tsvector('russian', left(coalesce(text, ''), 300000)), 'B')",
            persisted=True,
        ),
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Смысловой индекс (E-037): none | pending | ok | failed | skipped
    index_status: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    index_error: Mapped[str | None] = mapped_column(Text)
    index_model: Mapped[str | None] = mapped_column(String(200))
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    chunks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[created_by_id])
    source: Mapped[Source | None] = relationship(lazy="joined")
    topic_links: Mapped[list["KnowledgeItemTopic"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )


class KnowledgeItemTopic(Base):
    """Связь материала с темами: одна справка может относиться к нескольким темам (§9.1)."""

    __tablename__ = "knowledge_item_topics"
    item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_items.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("topics.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )


class TopicUnderstandingRun(Base):
    """Карточка понимания темы (§8.4). Привязана к содержимому досье и набору материалов.

    Завершённая карточка неизменна (триггер в миграции 0007). Карточка не меняет досье:
    редактор переносит из неё пункты в черновик по одному.
    """

    __tablename__ = "topic_understanding_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')", name="status_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topic_versions.id", ondelete="CASCADE"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    materials_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    materials: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    model: Mapped[str | None] = mapped_column(String(200))
    skill_version: Mapped[str] = mapped_column(String(16), nullable=False)
    card: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[started_by_id])


# ---------- итерация 4: смысловой поиск (E-037) ----------

VECTOR_DIM = 1024  # должно совпадать с EMBEDDING_DIMENSIONS; смена — новая миграция


class Vector(UserDefinedType):
    """Тип pgvector без отдельной зависимости: список float ↔ текст '[x,y,…]'."""

    cache_ok = True

    def __init__(self, dim: int) -> None:
        self.dim = dim

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dim})"

    def bind_expression(self, bindvalue: Any) -> Any:
        # psycopg передаёт строку как text — явное приведение к vector.
        return cast(bindvalue, self)

    def bind_processor(self, dialect: Any) -> Any:
        def process(value: Any) -> Any:
            if value is None:
                return None
            return "[" + ",".join(f"{float(x):.7g}" for x in value) + "]"

        return process

    def result_processor(self, dialect: Any, coltype: Any) -> Any:
        def process(value: Any) -> Any:
            if value is None or isinstance(value, list):
                return value
            return [float(x) for x in str(value).strip("[]").split(",") if x]

        return process


class KnowledgeChunk(Base):
    """Кусок текста материала с вектором смысла. Пересоздаётся при переиндексации."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("item_id", "position", name="uq_chunk_position"),
        Index(
            "ix_knowledge_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    page: Mapped[int | None] = mapped_column(Integer)
    embedding: Mapped[list[float]] = mapped_column(Vector(VECTOR_DIM), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ---------- итерация 4: мониторинг избранных тем и уведомления ----------


class TopicMonitorSettings(Base):
    """Настройки мониторинга темы (§10.1). По умолчанию выключен (D-24)."""

    __tablename__ = "topic_monitor_settings"
    __table_args__ = (
        CheckConstraint("frequency IN ('4h','daily','weekly')", name="frequency_valid"),
        CheckConstraint("max_items_per_run BETWEEN 1 AND 100", name="max_items_valid"),
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    frequency: Mapped[str] = mapped_column(String(8), default="daily", nullable=False)
    source_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    keywords: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    web_search: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    max_items_per_run: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    monthly_budget_rub: Mapped[float] = mapped_column(Float, default=300.0, nullable=False)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class MonitorRun(Base):
    """Прогон мониторинга. Завершённый неизменен (триггер)."""

    __tablename__ = "monitor_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','done','partial','failed','skipped')",
            name="status_valid",
        ),
        CheckConstraint("trigger IN ('schedule','manual')", name="trigger_valid"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topic_versions.id", ondelete="SET NULL")
    )
    sources_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sources_ok: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sources_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_new: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_duplicate: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    findings_new: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    findings_duplicate: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    web_search: Mapped[str] = mapped_column(String(16), default="off", nullable=False)
    model: Mapped[str | None] = mapped_column(String(200))
    cost_rub: Mapped[float | None] = mapped_column(Float)
    log: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MonitorFinding(Base):
    """Находка мониторинга (§10.4) в очереди редактора. Исходный текст неизменен (триггер)."""

    __tablename__ = "monitor_findings"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('new','confirmation','conflict','new_question')", name="kind_valid"
        ),
        CheckConstraint("circuit IN ('facts','public')", name="circuit_valid"),
        CheckConstraint("severity IN ('critical','important','normal')", name="severity_valid"),
        CheckConstraint("status IN ('pending','accepted','rejected','stale')", name="status_valid"),
        UniqueConstraint("topic_id", "fingerprint", name="uq_finding_fingerprint"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("monitor_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    circuit: Mapped[str] = mapped_column(String(8), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, default="", nullable=False)
    claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    claim_text: Mapped[str | None] = mapped_column(Text)
    knowledge_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_items.id", ondelete="SET NULL")
    )
    quote: Mapped[str | None] = mapped_column(Text)
    quote_found: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    auto_flagged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    decision_text: Mapped[str | None] = mapped_column(Text)
    decision_note: Mapped[str | None] = mapped_column(Text)
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topic_versions.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    decided_by: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[decided_by_id])


class Notification(Base):
    """Уведомление сотруднику (§10.5): критичное — сразу, обычное — сводкой за прогон."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("severity IN ('critical','important','normal')", name="severity_valid"),
        Index("ix_notifications_user_unread", "user_id", "read_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="normal", nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    link: Mapped[str | None] = mapped_column(String(500))
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SkillConfig(Base):
    __tablename__ = "ai_skill_configs"
    __table_args__ = (
        ForeignKeyConstraint(
            ("slug", "active"),
            ("ai_skill_versions.slug", "ai_skill_versions.label"),
            name="ai_skill_configs_slug_active_fkey",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ("slug", "previous"),
            ("ai_skill_versions.slug", "ai_skill_versions.label"),
            name="ai_skill_configs_slug_previous_fkey",
            use_alter=True,
        ),
    )
    slug: Mapped[str] = mapped_column(String(64), primary_key=True)
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    active: Mapped[str] = mapped_column(String(16))
    previous: Mapped[str | None] = mapped_column(String(16))


class SkillVersion(Base):
    __tablename__ = "ai_skill_versions"
    __table_args__ = (
        UniqueConstraint("slug", "ordinal", name="ai_skill_versions_slug_ordinal_key"),
        UniqueConstraint(
            "slug", "source_revision", name="ai_skill_versions_slug_source_revision_key"
        ),
    )
    slug: Mapped[str] = mapped_column(ForeignKey("ai_skill_configs.slug"), primary_key=True)
    label: Mapped[str] = mapped_column(String(16), primary_key=True)
    ordinal: Mapped[int]
    source_revision: Mapped[int | None]
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published_by_id: Mapped[uuid.UUID | None]
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SkillRun(Base):
    __tablename__ = "ai_skill_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')", name="status_valid"),
        Index(
            "ix_ai_skill_runs_history",
            "slug",
            "started_by_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_ai_skill_runs_profile_history",
            text("(profile_input ->> 'persona_id')"),
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("slug = 'persona-profile'"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(ForeignKey("ai_skill_configs.slug"))
    title: Mapped[str] = mapped_column(String(500))
    material_ids: Mapped[list[str]] = mapped_column(JSONB)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    profile_input: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    profile_review: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    input_digest: Mapped[str] = mapped_column(String(64))
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(16), default="queued")
    model: Mapped[str | None] = mapped_column(String(200))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
