"""E040-00A paid-step port. Each public call owns a short PostgreSQL transaction."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import Numeric, String, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import audit, job_queue
from app.ai.paid_steps import (
    FINISH_REASONS,
    RESULT_ISSUES,
    is_profile_v2_step,
    validate_profile_issues,
)
from app.config import get_settings
from app.db import session_factory
from app.model_identity import matches_requested_model
from app.models import (
    AiRun,
    AuditEvent,
    BackgroundJob,
    PaidArtifact,
    PaidAttempt,
    PaidReceipt,
    PaidStep,
    PersonaVersion,
    QueueScope,
    SkillRun,
    User,
)

ReceiptOutcome = Literal["confirmed_result", "confirmed_error", "financial_only"]
Disposition = Literal["recorded", "already_recorded", "reconciliation_required"]
MONITOR_BUDGET_DENIED = "monitor_budget_denied"
BUDGET_DENIED = "budget_denied"
LEGACY_RECONCILED = "queue.legacy_cost_reconciled"


class StepView(TypedDict):
    state: str
    result_ref: str | None
    input_digest: str
    actual_model: str | None


class Reservation(TypedDict):
    status: Literal["reserved", "reused", "blocked", "lost_lease"]
    attempt_id: UUID | None
    client_request_id: UUID | None
    reason_code: NotRequired[str]


class ResultRef(TypedDict):
    result_ref: str
    result_hash: str


def _reservation(
    status: Literal["reserved", "reused", "blocked", "lost_lease"], reason: str | None = None
) -> Reservation:
    result: Reservation = {"status": status, "attempt_id": None, "client_request_id": None}
    if reason is not None:
        result["reason_code"] = reason
    return result


def prepare(
    operation_id: UUID,
    token: UUID,
    stage: str,
    unit_key: str,
    input_digest: str,
    requested_model: str | None,
    provider: str,
    *,
    endpoint: str | None = None,
    instruction_version: str | None = None,
    schema_version: str | None = None,
) -> UUID:
    metadata = _validated_evidence(
        "confirmed_error",
        {
            key: value
            for key, value in (
                ("endpoint", endpoint),
                ("instruction_version", instruction_version),
                ("schema_version", schema_version),
            )
            if value is not None
        },
    )
    with session_factory().begin() as db:
        job_queue.control(db)
        identity = db.get(BackgroundJob, operation_id)
        if identity is None:
            raise job_queue.LeaseLost
        scope = job_queue.lock_scope(db, identity.kind, identity.scope_key)
        job = job_queue.lock_job(db, operation_id)
        if job is None or not job_queue.live(db, job, token, starting=True):
            raise job_queue.LeaseLost
        if scope.blocked_operation_id not in (None, job.id):
            raise job_queue.LeaseLost("Payment authorization is required")
        step = db.scalar(
            select(PaidStep).where(
                PaidStep.operation_id == operation_id,
                PaidStep.stage == stage,
                PaidStep.unit_key == unit_key,
                PaidStep.input_digest == input_digest,
            )
        )
        if step is None:
            step = PaidStep(
                operation_id=operation_id,
                stage=stage,
                unit_key=unit_key,
                input_digest=input_digest,
                requested_model=requested_model,
                provider=provider,
                request_meta=metadata,
            )
            db.add(step)
            db.flush()
        elif (step.requested_model, step.provider, step.request_meta) != (
            requested_model,
            provider,
            metadata,
        ):
            raise ValueError("Paid step key already identifies a different provider or model")
        return step.id


def _latest(db: Session, step_id: UUID) -> PaidAttempt | None:
    return db.scalar(
        select(PaidAttempt)
        .where(PaidAttempt.step_id == step_id)
        .order_by(PaidAttempt.attempt_no.desc())
        .limit(1)
    )


def _result(step: PaidStep, attempt: PaidAttempt | None) -> StepView | None:
    if attempt is None or attempt.state != "confirmed_result" or attempt.reconcile_required:
        return None
    evidence = attempt.evidence
    actual = evidence.get("actual_model")
    if not evidence.get("result_ref") or (
        step.requested_model
        and not matches_requested_model(
            step.requested_model, actual, step.provider, step.request_meta.get("endpoint")
        )
    ):
        return None
    return {
        "state": "confirmed_result",
        "result_ref": evidence["result_ref"],
        "input_digest": step.input_digest,
        "actual_model": actual,
    }


def _compatible_attempt(db: Session, step: PaidStep) -> PaidAttempt | None:
    if step.reused_from_step_id is not None:
        attempt = _latest(db, step.reused_from_step_id)
        return attempt if _result(step, attempt) else None
    own = _latest(db, step.id)
    if own is not None:
        return own if _result(step, own) else None
    job = db.get(BackgroundJob, step.operation_id)
    while job is not None and job.parent_id is not None:
        ancestor = db.scalar(
            select(PaidStep).where(
                PaidStep.operation_id == job.parent_id,
                PaidStep.stage == step.stage,
                PaidStep.unit_key == step.unit_key,
                PaidStep.input_digest == step.input_digest,
                PaidStep.provider == step.provider,
                PaidStep.requested_model.is_not_distinct_from(step.requested_model),
            )
        )
        if ancestor is not None:
            attempt = _latest(db, ancestor.reused_from_step_id or ancestor.id)
            if ancestor.request_meta == step.request_meta and _result(step, attempt):
                return attempt
        job = db.get(BackgroundJob, job.parent_id)
    return None


def load(step_id: UUID) -> StepView | None:
    with session_factory()() as db:
        step = db.get(PaidStep, step_id)
        if step is None:
            return None
        latest = _latest(db, step.reused_from_step_id or step_id)
        if view := _result(step, latest):
            return view
        return {
            "state": latest.state if latest else "prepared",
            "result_ref": None,
            "input_digest": step.input_digest,
            "actual_model": latest.evidence.get("actual_model") if latest else None,
        }


def load_compatible_result(step_id: UUID) -> StepView | None:
    with session_factory()() as db:
        step = db.get(PaidStep, step_id)
        return _result(step, _compatible_attempt(db, step)) if step is not None else None


def calendar_month(now: datetime) -> tuple[datetime, datetime]:
    start = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, (start + timedelta(days=32)).replace(day=1)


def attempt_not_sent():
    return (PaidAttempt.state == "confirmed_error") & (
        (
            PaidAttempt.send_consumed_at.is_(None)
            & PaidAttempt.evidence["error_code"]
            .as_string()
            .in_((MONITOR_BUDGET_DENIED, BUDGET_DENIED))
        )
        | (
            (PaidAttempt.evidence["error_code"].as_string() == "connection_not_established")
            & PaidAttempt.evidence["safe_to_retry"].as_boolean().is_(True)
        )
    )


def budget_terms(now: datetime):
    start, end = calendar_month(now)
    accounted_at = func.coalesce(PaidAttempt.send_consumed_at, PaidAttempt.reserved_at)
    period = (accounted_at >= start) & (accounted_at < end)
    consumed = PaidAttempt.send_consumed_at.is_not(None)
    # An unconsumed candidate cannot have incurred a charge. An admitted send
    # must settle before another send can use the same budget.
    pending = (PaidAttempt.state == "possibly_sent") & consumed
    known = PaidAttempt.amount.is_not(None) & (PaidAttempt.currency == "RUB")
    hold = PaidAttempt.reconcile_required | ((PaidAttempt.state == "unknown") & ~known)
    uncertain = (
        pending
        | hold
        | (
            period
            & (consumed | (PaidAttempt.state != "possibly_sent"))
            & ~known
            & ~func.coalesce(attempt_not_sent(), False)
        )
    )
    return period, pending, known, uncertain, hold


def _budget_denial(
    db: Session,
    job: BackgroundJob,
    now: datetime,
    *,
    own_reservation: UUID | None = None,
    lock_application: bool = True,
) -> str | None:
    if job.kind == "monitor":
        from app.services.monitoring import paid_send_denial

        return paid_send_denial(db, job, now=now, own_reservation=own_reservation)

    limit = get_settings().ai_monthly_budget_rub
    if limit is None:
        return None
    # Retain this lock until the reservation or consumption is committed.
    if lock_application:
        job_queue.lock_identity(db, "paid-budget", "application")
        if own_reservation is None:
            now = job_queue.db_now(db)
    period, pending, known, uncertain, hold = budget_terms(now)
    statement = (
        select(
            func.sum(PaidAttempt.amount).filter(period, known),
            func.count().filter(uncertain),
        )
        .select_from(PaidAttempt)
        .join(PaidStep)
        .join(BackgroundJob)
        .where(BackgroundJob.kind != "monitor", period | pending | hold)
    )
    if own_reservation is not None:
        statement = statement.where(PaidAttempt.id != own_reservation)
    paid, unresolved = db.execute(statement).one()
    legacy_paid, legacy_unknown = _legacy_application_budget(db, now)
    if unresolved or legacy_unknown:
        return "ai_budget_uncertain"
    if (paid or Decimal(0)) + legacy_paid >= limit:
        return "ai_budget_exhausted"
    return None


def _manual_rebuild_retry(db: Session, job: BackgroundJob, *, lock: bool) -> bool:
    """Only eligibility for jobs.authorize. Never dispatch or settle the original attempt."""
    if (
        job.kind != "skill_card"
        or job.inputs.get("slug") != "persona-profile"
        or job.parent_id is not None
        or job.admission != "new"
        or job.trigger != "manual"
        or job.state != "unknown"
        or job.reason_code != job_queue.PAYMENT_UNKNOWN
    ):
        return False
    run = db.get(SkillRun, job.domain_id)
    if not run or run.started_by_id != job.actor_id or run.status != "failed":
        return False
    from app.services import profiles

    data = profiles.context(run)
    if (
        data.mode != "rebuild"
        or db.scalar(select(PersonaVersion.revision).where(PersonaVersion.id == data.version_id))
        != data.base_revision
    ):
        return False
    stmt = (
        select(PaidAttempt, PaidStep).join(PaidStep).where(PaidStep.operation_id == job.id).limit(2)
    )
    if lock:
        stmt = stmt.with_for_update(of=PaidAttempt).execution_options(populate_existing=True)
    rows = db.execute(stmt).all()
    if len(rows) != 1:
        return False
    attempt, step = rows[0]
    return (
        is_profile_v2_step(step.stage, step.request_meta.get("schema_version"))
        and attempt.state == "unknown"
        and attempt.reason_code == "provider_response_unclear"
        and attempt.send_consumed_at is not None
        and attempt.amount is None
        and not attempt.reconcile_required
        and db.scalar(select(PaidReceipt.id).where(PaidReceipt.attempt_id == attempt.id)) is None
    )


def application_retry_denial(db: Session, job: BackgroundJob, *, lock: bool = False) -> str | None:
    """A manual rebuild may accept one ambiguous response only with the cap disabled."""
    now = job_queue.db_now(db)
    if (
        job.parent_id is not None
        and job.kind == "skill_card"
        and job.inputs.get("slug") == "persona-profile"
    ):
        # A late receipt on the child alone cannot clear the original exposure.
        if (
            db.scalar(
                select(PaidAttempt.id)
                .join(PaidStep)
                .where(
                    PaidStep.operation_id == job.parent_id,
                    PaidAttempt.reason_code == "provider_response_unclear",
                    PaidAttempt.state == "unknown",
                    or_(PaidAttempt.amount.is_(None), PaidAttempt.reconcile_required),
                )
                .limit(1)
            )
            is not None
        ):
            return "ai_budget_uncertain"
    if get_settings().ai_monthly_budget_rub is not None:
        return _budget_denial(db, job, now, lock_application=lock)
    _, _, _, uncertain, _ = budget_terms(now)
    unresolved = db.scalar(
        select(PaidAttempt.id)
        .join(PaidStep)
        .where(PaidStep.operation_id == job.id, uncertain)
        .limit(1)
    )
    if unresolved is None or _manual_rebuild_retry(db, job, lock=lock):
        return None
    return "ai_budget_uncertain"


def _linked_to_paid_attempt():
    return (
        select(PaidAttempt.id)
        .where(or_(PaidAttempt.ai_run_id == AiRun.id, PaidAttempt.id == AiRun.id))
        .exists()
    )


def _legacy_application_budget(db: Session, now: datetime) -> tuple[Decimal, int]:
    start, end = calendar_month(now)
    period = (AiRun.created_at >= start) & (AiRun.created_at < end)
    needs_reconciliation = AiRun.status.in_(("unknown", "possibly_sent", "running", "pending"))
    amount = cast(AuditEvent.details["amount_rub"].as_string(), Numeric(26, 12))
    confirmed, unknown = db.execute(
        select(func.sum(amount).filter(period), func.count().filter(amount.is_(None)))
        .select_from(AiRun)
        .outerjoin(
            AuditEvent,
            (AuditEvent.entity_type == "ai_run")
            & (AuditEvent.entity_id == cast(AiRun.id, String))
            & (AuditEvent.action == LEGACY_RECONCILED),
        )
        .where(
            period | needs_reconciliation,
            AiRun.entity_type.is_distinct_from("monitor_run"),
            ~_linked_to_paid_attempt(),
        )
    ).one()
    return confirmed or Decimal(0), unknown


def reconcile_legacy_application_cost(
    run_id: UUID, actor_id: UUID, *, amount_rub: Decimal, evidence_ref: str
) -> Literal["recorded", "already_recorded"]:
    """Record operator-verified external evidence for a legacy application trace."""
    if not (
        isinstance(amount_rub, Decimal)
        and amount_rub.is_finite()
        and 0 <= amount_rub < 10**13
        and amount_rub == amount_rub.quantize(Decimal("0.000000000001"))
    ):
        raise ValueError("Provide a confirmed nonnegative RUB amount")
    evidence_ref = evidence_ref.strip()
    if not evidence_ref or len(evidence_ref) > 500:
        raise ValueError("Provide a reference to the verified external receipt")
    with session_factory().begin() as db:
        actor = db.get(User, actor_id)
        if actor is None or not actor.is_active or "admin" not in actor.roles:
            raise ValueError("An active administrator is required")
        job_queue.lock_identity(db, "paid-budget", "application")
        run = db.scalar(
            select(AiRun).where(
                AiRun.id == run_id,
                AiRun.entity_type.is_distinct_from("monitor_run"),
                ~_linked_to_paid_attempt(),
            )
        )
        if run is None:
            raise ValueError("The trace is not eligible for legacy reconciliation")
        previous = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == LEGACY_RECONCILED,
                AuditEvent.entity_type == "ai_run",
                AuditEvent.entity_id == str(run_id),
            )
        )
        if previous is not None:
            if (
                previous.details["evidence_ref"] == evidence_ref
                and Decimal(previous.details["amount_rub"]) == amount_rub
            ):
                return "already_recorded"
            raise ValueError("A different confirmation is already on record")
        duplicate = db.scalar(
            select(AuditEvent.id)
            .where(
                AuditEvent.action == LEGACY_RECONCILED,
                AuditEvent.details["evidence_ref"].as_string() == evidence_ref,
            )
            .limit(1)
        )
        if duplicate is not None:
            raise ValueError("The external reference is already attributed to another trace")
        audit.record(
            db,
            actor_id=actor_id,
            action=LEGACY_RECONCILED,
            entity_type="ai_run",
            entity_id=run_id,
            details={"amount_rub": str(amount_rub), "evidence_ref": evidence_ref},
        )
        return "recorded"


def reserve(step_id: UUID, token: UUID, *, reuse_only: bool = False) -> Reservation:
    """Record a candidate for one send, without reserving any money."""
    with session_factory().begin() as db:
        step = db.get(PaidStep, step_id)
        if step is None:
            return _reservation("blocked")
        identity = db.get(BackgroundJob, step.operation_id)
        assert identity is not None
        if identity.kind == "monitor":
            job_queue.lock_domain(db, identity)
        job_queue.control(db)
        scope = job_queue.lock_scope(db, identity.kind, identity.scope_key)
        job = job_queue.lock_job(db, identity.id)
        if job is None or not job_queue.live(db, job, token, starting=True):
            return _reservation("lost_lease")
        if scope.blocked_operation_id not in (None, job.id) or job_queue.unresolved_attempt(
            db, job.id
        ):
            return _reservation("blocked")
        db.refresh(step, with_for_update=True)
        if compatible := _compatible_attempt(db, step):
            if compatible.step_id != step.id:
                step.reused_from_step_id = compatible.step_id
            return _reservation("reused")
        if reuse_only:
            return _reservation("blocked")
        if job.kind == "direct" and job.attempt > 1:
            prior_attempt = db.scalar(
                select(PaidAttempt.id)
                .join(PaidStep)
                .where(PaidStep.operation_id == job.id, PaidAttempt.operation_attempt < job.attempt)
                .limit(1)
            )
            if prior_attempt is not None:
                return _reservation("blocked")
        latest = _latest(db, step.id)
        if step.reused_from_step_id is not None or (
            latest is not None
            and (
                latest.attempt_no >= 3
                or latest.state != "confirmed_error"
                or latest.evidence.get("safe_to_retry") is not True
                or latest.reconcile_required
            )
        ):
            return _reservation("blocked")
        reason = _budget_denial(db, job, job_queue.db_now(db))
        if reason is not None:
            return _reservation("blocked", reason)
        assert job.epoch_id is not None
        attempt = PaidAttempt(
            step_id=step.id,
            attempt_no=latest.attempt_no + 1 if latest else 1,
            operation_attempt=job.attempt,
            reservation_token=token,
            reservation_epoch_id=job.epoch_id,
            state="possibly_sent",
        )
        db.add(attempt)
        db.flush()
        return {
            "status": "reserved",
            "attempt_id": attempt.id,
            "client_request_id": attempt.client_request_id,
        }


def confirm_send(
    operation_id: UUID, token: UUID, attempt_id: UUID, client_request_id: UUID
) -> bool:
    """Consume an existing reservation immediately before a single transport call.

    True is returned only after commit. The marker records local consumption, even if the
    caller crashes before sending. The external call is outside the database transaction.
    """
    try:
        with session_factory().begin() as db:
            identity = db.get(BackgroundJob, operation_id)
            if identity is None:
                return False
            if identity.kind == "monitor":
                job_queue.lock_domain(db, identity)
            job_queue.control(db)
            scope = db.get(QueueScope, (identity.kind, identity.scope_key), with_for_update=True)
            if scope is None or scope.blocked_operation_id not in (None, operation_id):
                return False
            job = job_queue.lock_job(db, operation_id)
            if job is None:
                return False
            attempt = db.scalar(
                select(PaidAttempt)
                .join(PaidStep)
                .where(
                    PaidAttempt.id == attempt_id,
                    PaidAttempt.client_request_id == client_request_id,
                    PaidStep.operation_id == operation_id,
                )
                .with_for_update(of=PaidAttempt)
            )
            if (
                attempt is None
                or attempt.state != "possibly_sent"
                or attempt.reconcile_required
                or attempt.send_consumed_at is not None
                or attempt.operation_attempt != job.attempt
                or attempt.reservation_token != token
                or attempt.reservation_epoch_id != job.epoch_id
                or not job_queue.live(db, job, token, starting=True)
            ):
                return False
            now = job_queue.db_now(db)
            if job.lease_until is None or job.lease_until <= now:
                return False
            if attempt.amount is not None:
                return False
            denial = _budget_denial(db, job, now, own_reservation=attempt.id)
            after_check = job_queue.db_now(db)
            if job.lease_until <= after_check:
                return False
            # A local rejection is proof of no send, including an intervening month boundary.
            if denial is not None or calendar_month(now) != calendar_month(after_check):
                code = MONITOR_BUDGET_DENIED if job.kind == "monitor" else BUDGET_DENIED
                evidence = {"error_code": code, "safe_to_retry": False}
                attempt.state = "confirmed_error"
                attempt.evidence = {**attempt.evidence, **evidence}
                db.add(
                    PaidReceipt(
                        attempt_id=attempt.id,
                        digest=_digest([attempt.state, evidence]),
                        outcome=attempt.state,
                        evidence=evidence,
                        conflict=False,
                    )
                )
                return False
            attempt.send_consumed_at = after_check
        return True
    except SQLAlchemyError:
        # The commit may already have succeeded. Do not turn that ambiguity into a send.
        return False


def _digest(value: Any) -> str:
    return sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def store_result(attempt_id: UUID, payload: Any) -> ResultRef:
    """Store a protected response, referenced by UUID, without making it usable yet."""
    digest = _digest(payload)
    with session_factory().begin() as db:
        artifact_id = db.scalar(
            insert(PaidArtifact)
            .values(
                attempt_id=attempt_id,
                digest=digest,
                payload=payload,
            )
            .on_conflict_do_nothing(index_elements=["attempt_id", "digest"])
            .returning(PaidArtifact.id)
        )
        if artifact_id is None:
            artifact_id = db.execute(
                select(PaidArtifact.id).where(
                    PaidArtifact.attempt_id == attempt_id,
                    PaidArtifact.digest == digest,
                )
            ).scalar_one()
        return {"result_ref": f"pg:{artifact_id}", "result_hash": digest}


def read_result(result_ref: str) -> Any:
    prefix, _, key = result_ref.partition(":")
    if prefix != "pg":
        raise ValueError("Unsupported result reference")
    with session_factory()() as db:
        artifact = db.get(PaidArtifact, UUID(key))
        if artifact is None or _digest(artifact.payload) != artifact.digest:
            raise ValueError("Missing or invalid result artifact")
        return artifact.payload


_DIAGNOSTICS = {"finish_reason": FINISH_REASONS, "result_issue": RESULT_ISSUES}
_TEXT_FIELDS = {
    "provider",
    "endpoint",
    "requested_model",
    "actual_model",
    "instruction_version",
    "schema_version",
    "provider_request_id",
    "provider_result_id",
    "result_ref",
    "result_hash",
    "cost_kind",
    "currency",
    "error_code",
    "responded_at",
    "proof_ref",
}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
_HEX = re.compile(r"[a-f0-9]{64}\Z")


def _validated_evidence(outcome: ReceiptOutcome, evidence: dict[str, Any]) -> dict[str, Any]:
    if outcome not in ("confirmed_result", "confirmed_error", "financial_only"):
        raise ValueError("Unsupported receipt outcome")
    clean: dict[str, Any] = {}
    for key, value in evidence.items():
        if key == "validation_issues":
            issues = validate_profile_issues(value)
            if issues is None:
                raise ValueError("Invalid validation issues")
            clean[key] = issues
        elif key in _DIAGNOSTICS:
            if not isinstance(value, str) or value not in _DIAGNOSTICS[key]:
                raise ValueError(f"Invalid receipt field: {key}")
            clean[key] = value
        elif key in _TEXT_FIELDS:
            if value is not None and (not isinstance(value, str) or not value or len(value) > 500):
                raise ValueError(f"Invalid receipt field: {key}")
            clean[key] = value
        elif key in (
            "safe_to_retry",
            "amount",
            "ai_run_id",
            "prompt_tokens",
            "completion_tokens",
            "latency_ms",
        ):
            clean[key] = value
        else:
            raise ValueError(f"Unsupported receipt field: {key}")
    endpoint = clean.get("endpoint")
    if endpoint:
        parsed = urlsplit(endpoint)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Endpoint must not contain credentials or query parameters")
    if clean.get("amount") is not None:
        try:
            amount = Decimal(str(clean["amount"]))
        except InvalidOperation as exc:
            raise ValueError("Invalid receipt amount") from exc
        if (
            not amount.is_finite()
            or amount < 0
            or amount.adjusted() > 12
            or int(amount.as_tuple().exponent) < -12
            or not 1 <= len(clean.get("currency") or "") <= 16
            or not 1 <= len(clean.get("cost_kind") or "") <= 64
        ):
            raise ValueError("A known amount requires a valid amount, currency and cost kind")
        clean["amount"] = format(amount.normalize(), "f")
    if clean.get("ai_run_id") is not None:
        clean["ai_run_id"] = str(UUID(str(clean["ai_run_id"])))
    for key in ("prompt_tokens", "completion_tokens", "latency_ms"):
        if key in clean and (type(clean[key]) is not int or clean[key] < 0):
            raise ValueError(f"Invalid receipt field: {key}")
    if "validation_issues" in clean and (
        clean.get("result_issue") != "schema_violation" or clean.get("finish_reason") == "length"
    ):
        raise ValueError("Validation issues require a schema violation")
    if "result_issue" in clean and (
        outcome != "confirmed_error"
        or clean.get("error_code") != "invalid_result"
        or clean.get("safe_to_retry") is not False
    ):
        raise ValueError("Result issue requires a non-retryable invalid result")
    if "safe_to_retry" in clean and (
        type(clean["safe_to_retry"]) is not bool or outcome != "confirmed_error"
    ):
        raise ValueError("Retry evidence is only allowed for confirmed errors")
    if outcome == "confirmed_result" and (
        not clean.get("result_ref")
        or not _HEX.fullmatch(clean.get("result_hash") or "")
        or not clean.get("actual_model")
    ):
        raise ValueError("A confirmed result requires a result reference, hash and actual model")
    if outcome == "financial_only" and (clean.get("amount") is None or "result_ref" in clean):
        raise ValueError("Financial evidence must contain a known amount without a result")
    return clean


def _receipt_target(
    db: Session, attempt_id: UUID
) -> tuple[PaidAttempt, PaidStep, BackgroundJob, QueueScope]:
    identity = db.get(PaidAttempt, attempt_id)
    if identity is None:
        raise LookupError("Unknown paid attempt")
    step = db.get(PaidStep, identity.step_id)
    assert step is not None
    job = db.get(BackgroundJob, step.operation_id)
    assert job is not None
    job_queue.lock_domain(db, job)
    scope = job_queue.lock_scope(db, job.kind, job.scope_key)
    job = job_queue.lock_job(db, job.id)
    assert job is not None
    if job.kind != "monitor":
        job_queue.lock_identity(db, "paid-budget", "application")
    db.refresh(step, with_for_update=True)
    db.refresh(identity, with_for_update=True)
    return identity, step, job, scope


def record_receipt(
    attempt_id: UUID, outcome: ReceiptOutcome, evidence: dict[str, Any]
) -> Disposition:
    """Append evidence idempotently. Receipts can be recorded even after execution loses fencing."""
    clean = _validated_evidence(outcome, evidence)
    digest = _digest([outcome, clean])
    with session_factory().begin() as db:
        attempt, step, job, scope = _receipt_target(db, attempt_id)
        if "validation_issues" in clean and (
            not is_profile_v2_step(step.stage, step.request_meta.get("schema_version"))
            or clean.get("schema_version", step.request_meta["schema_version"])
            != step.request_meta["schema_version"]
        ):
            raise ValueError("Validation issues require a v2 profile step")
        existing = db.scalar(
            select(PaidReceipt).where(
                PaidReceipt.attempt_id == attempt_id,
                PaidReceipt.digest == digest,
            )
        )
        if existing is not None:
            return "reconciliation_required" if existing.conflict else "already_recorded"
        conflict = (
            attempt.reconcile_required
            or clean.get("provider", step.provider) != step.provider
            or clean.get("requested_model", step.requested_model) != step.requested_model
            or any(clean.get(key, value) != value for key, value in step.request_meta.items())
            or (
                outcome != "financial_only"
                and attempt.state.startswith("confirmed")
                and attempt.state != outcome
            )
            or any(
                attempt.evidence.get(key) is not None
                and value is not None
                and attempt.evidence[key] != value
                for key, value in clean.items()
            )
        )
        ref = clean.get("result_ref")
        if ref and ref.startswith("pg:"):
            artifact = db.get(PaidArtifact, UUID(ref[3:]))
            conflict |= (
                artifact is None
                or artifact.attempt_id != attempt.id
                or artifact.digest != clean["result_hash"]
            )
        if clean.get("ai_run_id"):
            ai_run_id = UUID(clean["ai_run_id"])
            # Serialize two concurrent attempts that receive the same accounting identity.
            job_queue.lock_identity(db, "ai-run", str(ai_run_id))
            conflict |= (
                db.scalar(
                    select(PaidAttempt.id).where(
                        PaidAttempt.ai_run_id == ai_run_id,
                        PaidAttempt.id != attempt.id,
                    )
                )
                is not None
            )
        db.add(
            PaidReceipt(
                attempt_id=attempt_id,
                digest=digest,
                outcome=outcome,
                evidence=clean,
                conflict=conflict,
            )
        )
        if conflict:
            attempt.reconcile_required = True
            attempt.state = "unknown"
            attempt.reason_code = job_queue.PAYMENT_UNKNOWN
            was_terminal = job.state in job_queue.TERMINAL
            job_queue.close_unknown(db, job, scope)
            if was_terminal:
                job.revision += 1
            return "reconciliation_required"
        attempt.evidence = {**attempt.evidence, **{k: v for k, v in clean.items() if v is not None}}
        if clean.get("ai_run_id"):
            attempt.ai_run_id = UUID(clean["ai_run_id"])
        if clean.get("amount") is not None:
            attempt.amount = Decimal(clean["amount"])
            attempt.currency, attempt.cost_kind = clean["currency"], clean["cost_kind"]
        if outcome != "financial_only":
            attempt.state = outcome
        if job.state in job_queue.TERMINAL:
            job.revision += 1
        return "recorded"


def mark_unknown(attempt_id: UUID, reason: str) -> Disposition:
    if not _CODE.fullmatch(reason):
        raise ValueError("Use a machine-readable reason code for an unknown request")
    with session_factory().begin() as db:
        attempt, _, job, scope = _receipt_target(db, attempt_id)
        if attempt.state == "unknown":
            return "already_recorded"
        if attempt.state != "possibly_sent":
            return "already_recorded"
        attempt.state, attempt.reason_code = "unknown", reason
        job_queue.close_unknown(db, job, scope)
        return "recorded"
