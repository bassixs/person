from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from app.models import ROLE_CODES
from app.passport import Passport

T = TypeVar("T")

# Внутренние учётки могут жить на служебных доменах (.local, .test, корпоративные зоны),
# которые строгая проверка email-validator отвергает. Проверяем только форму адреса.
Email = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class UserRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    display_name: str


# ---------- auth / users ----------


class LoginIn(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=512)


class MeOut(BaseModel):
    id: UUID
    email: str
    display_name: str
    roles: list[str]
    permissions: list[str]
    csrf_token: str


class UserOut(BaseModel):
    id: UUID
    email: str
    display_name: str
    roles: list[str]
    is_active: bool
    created_at: datetime


def _check_roles(v: list[str]) -> list[str]:
    bad = [r for r in v if r not in ROLE_CODES]
    if bad:
        raise ValueError(f"Неизвестные роли: {', '.join(bad)}")
    return sorted(set(v))


class UserCreate(BaseModel):
    email: Email
    display_name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=10, max_length=512)
    roles: list[str] = Field(default_factory=list)

    @field_validator("roles")
    @classmethod
    def _r(cls, v: list[str]) -> list[str]:
        return _check_roles(v)


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    roles: list[str] | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=10, max_length=512)

    @field_validator("roles")
    @classmethod
    def _r(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _check_roles(v)


# ---------- personas ----------


class VersionRef(BaseModel):
    id: UUID
    label: str
    state: str
    content_hash: str
    revision: int


class CompletenessOut(BaseModel):
    fields_filled: int
    fields_total: int


class PersonaListItem(BaseModel):
    id: UUID
    display_name: str
    short_context: str
    status: str
    creation_mode: str
    is_seed: bool
    created_by: UserRef | None
    created_at: datetime
    updated_at: datetime
    active_version: VersionRef | None
    draft_version: VersionRef | None
    completeness: CompletenessOut | None
    # Итерация 1: проверки ещё не запускаются; None = «проверка не запускалась», а не 0 замечаний.
    open_issues: int | None = None


class PersonaCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=200)
    short_context: str = Field(default="", max_length=2000)
    mode: Literal["manual", "legend", "ai_draft"] = "manual"
    legend_text: str | None = Field(default=None, max_length=20000)


class PersonaPatch(BaseModel):
    short_context: str | None = Field(default=None, max_length=2000)


class SourceMaterialOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    kind: str
    content: str
    created_at: datetime


class VersionSummary(BaseModel):
    id: UUID
    label: str
    state: str
    content_hash: str
    revision: int
    created_at: datetime
    updated_at: datetime
    created_by: UserRef | None
    approved_at: datetime | None


class PersonaCapabilities(BaseModel):
    can_edit: bool
    can_archive: bool
    can_activate: bool
    can_create_version: bool
    can_suspend: bool = False


class PersonaDetail(PersonaListItem):
    versions: list[VersionSummary]
    source_materials: list[SourceMaterialOut]
    capabilities: PersonaCapabilities
    pending_proposals: int = 0
    ai_configured: bool = False


class ProfileProvenance(BaseModel):
    run_id: UUID
    source_id: UUID
    quote: str


class VersionDetail(VersionSummary):
    persona_id: UUID
    schema_version: int
    passport: dict[str, Any]
    completeness: dict[str, Any]
    updated_by: UserRef | None
    profile_provenance: dict[str, ProfileProvenance] | None = None


class VersionUpdate(BaseModel):
    passport: Passport
    expected_revision: int = Field(ge=1)


class PassportChecksIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: UUID
    expected_revision: int = Field(ge=1, strict=True)


class PassportChecksOut(BaseModel):
    version_id: UUID
    content_hash: str
    final_run_id: UUID
    lab_run_id: UUID


class ActivateIn(BaseModel):
    version_id: UUID


class SuspendIn(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class AuditOut(BaseModel):
    id: UUID
    occurred_at: datetime
    actor: UserRef | None
    action: str
    entity_type: str
    entity_id: str | None
    entity_version: str | None
    details: dict[str, Any]


# ---------- Итерация 2: интервью и предложения ----------


class InterviewQuestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    round_no: int
    position: int
    question: str
    why: str
    field_paths: list[str]
    answer_kind: Literal["answered", "unknown", "skipped"] | None
    answer_text: str | None
    answered_at: datetime | None


class InterviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version_id: UUID
    status: Literal["active", "completed"]
    rounds: int
    created_at: datetime
    completed_at: datetime | None
    created_by: UserRef | None
    questions: list[InterviewQuestionOut]


class AnswerItem(BaseModel):
    question_id: UUID
    kind: Literal["answered", "unknown", "skipped"]
    text: str | None = Field(default=None, max_length=4000)


class RoundIn(BaseModel):
    answers: list[AnswerItem] = Field(min_length=1, max_length=10)
    finish: bool = False


class RoundOut(BaseModel):
    interview: InterviewOut
    proposals_created: int


class ProposalApiOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version_id: UUID
    origin: str
    interview_session_id: UUID | None
    field_path: str
    before_value: Any
    proposed_value: Any
    proposed_certainty: Literal["defined", "hypothesis"]
    rationale: str
    related_paths: list[str]
    base_content_hash: str
    status: Literal["pending", "accepted", "rejected", "stale"]
    edited_value: Any
    edited_certainty: str | None
    decision_note: str | None
    stale_reason: str | None
    generator: dict[str, Any]
    created_by: UserRef | None
    decided_by: UserRef | None
    created_at: datetime
    decided_at: datetime | None


class AcceptIn(BaseModel):
    expected_revision: int = Field(ge=1)
    # Правка редактора перед принятием (исходное предложение сохраняется отдельно)
    value: str | list[str] | None = None
    certainty: Literal["defined", "hypothesis"] | None = None
    note: str | None = Field(default=None, max_length=1000)


class RejectIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class DecisionOut(BaseModel):
    proposal: ProposalApiOut
    revision: int
    content_hash: str


class DeepenIn(BaseModel):
    section: str = Field(min_length=1, max_length=32)


class FieldSuggestionsIn(BaseModel):
    version_id: UUID
    expected_revision: int = Field(ge=1)
    field_path: str = Field(min_length=3, max_length=64)
    passport: Passport


class FieldSuggestionsOut(BaseModel):
    proposals: list[ProposalApiOut]
    message: str
    context_hash: str


# ---------- Итерация 2: проверка целостности и «светофор» ----------


class ValidationIssueOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    severity: Literal["critical", "warning", "info"]
    kind: Literal["contradiction", "unspecified", "unusual_compatible"]
    title: str
    explanation: str
    field_paths: list[str]
    suggestion: str | None
    fix_field_path: str | None
    fix_value: Any
    proposal_id: UUID | None


class OperationView(BaseModel):
    id: UUID
    parent_id: UUID | None
    kind: Literal[
        "validation",
        "lab",
        "understanding",
        "monitor",
        "index",
        "signal",
        "skill_card",
        "task_context",
    ]
    state: Literal["held", "queued", "running", "retry", "unknown", "done", "failed"]
    revision: int
    attempt: int
    max_attempts: int
    queued_at: datetime | None
    next_attempt_at: datetime | None
    reason_code: str | None
    message: str | None
    can_authorize_retry: bool


class OperationRetryIn(BaseModel):
    acknowledge_possible_charge: Literal[True]
    expected_revision: int = Field(ge=1)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class OperationRetryOut(BaseModel):
    operation_id: UUID
    parent_id: UUID
    kind: str
    domain_id: UUID
    status_url: str


class ValidationRunOut(BaseModel):
    operation: OperationView | None = None
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version_id: UUID
    content_hash: str
    kind: Literal["check", "final"]
    status: Literal["queued", "running", "done", "failed"]
    model: str | None
    summary: str | None
    critical_count: int
    warning_count: int
    info_count: int
    error: str | None
    started_by: UserRef | None
    created_at: datetime
    finished_at: datetime | None
    issues: list[ValidationIssueOut]
    # Проверка действительна только для того содержимого, которое проверялось.
    is_current: bool = False


class ValidationStartIn(BaseModel):
    kind: Literal["check", "final"] = "check"


class SignalOut(BaseModel):
    operation: OperationView | None = None
    status: Literal["ready", "pending", "unavailable"]
    level: Literal["green", "yellow", "red", "unavailable", "error"] | None = None
    p_conflict: float | None = None
    severity: str | None = None
    model: str | None = None
    content_hash: str | None = None


# ---------- Итерация 2: лаборатория ----------


class LabResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    lab_group: str
    case_key: str
    prompt: str
    response: str
    verdict: Literal["pass", "warning", "critical"]
    confidence: float | None
    explanation: str | None
    suggestion: str | None


class LabRunOut(BaseModel):
    operation: OperationView | None = None
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version_id: UUID
    content_hash: str
    suite_version: str
    status: Literal["queued", "running", "done", "failed"]
    models: dict[str, Any]
    pass_count: int
    warning_count: int
    critical_count: int
    error: str | None
    started_by: UserRef | None
    created_at: datetime
    finished_at: datetime | None
    results: list[LabResultOut]
    is_current: bool = False
    version_label: str | None = None


class LabGroupOut(BaseModel):
    key: str
    title: str
    goal: str
    cases: list[dict[str, str]]


class LabOverviewOut(BaseModel):
    suite_version: str
    groups: list[LabGroupOut]
    runs: list[LabRunOut]
    # Для сравнения: последний прогон активной (утверждённой) версии, если она есть.
    baseline: LabRunOut | None = None
