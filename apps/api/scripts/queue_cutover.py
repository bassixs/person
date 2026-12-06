"""Offline cutover tools. Disable external queue execution and stop the old scheduler."""

from __future__ import annotations

import argparse
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit, jobs, queue_store
from app import job_queue as queue
from app.config import get_settings
from app.db import session_factory
from app.models import (
    AuditEvent,
    BackgroundJob,
    ConsistencySignal,
    KnowledgeItem,
    PaidAttempt,
    PaidStep,
    PersonaVersion,
    QueueControl,
    QueueEpoch,
    Topic,
    TopicMonitorSettings,
    User,
)


def lock_control(db: Session) -> QueueControl:
    return db.execute(select(QueueControl).with_for_update()).scalar_one()


def _require_offline() -> None:
    if get_settings().queue_execution_enabled:
        raise ValueError("Disable QUEUE_EXECUTION_ENABLED in the cutover environment")


def _held(
    db: Session,
    kind: str,
    domain_id: UUID,
    scope: str,
    inputs: dict,
    admission: str,
    *,
    key: str | None = None,
    reason: str = "legacy_held",
    actor_id: UUID | None = None,
) -> bool:
    fingerprint = jobs.digest(inputs)
    if db.scalar(
        select(BackgroundJob.id)
        .where(
            BackgroundJob.kind == kind,
            BackgroundJob.domain_id == domain_id,
            BackgroundJob.input_digest == fingerprint,
        )
        .limit(1)
    ):
        return False
    queue.lock_scope(db, kind, scope)
    db.add(
        BackgroundJob(
            id=uuid4(),
            kind=kind,
            domain_id=domain_id,
            domain_key=key or scope,
            scope_key=scope,
            input_digest=fingerprint,
            inputs=inputs,
            trigger="legacy",
            admission=admission,
            state="held",
            reason_code=reason,
            actor_id=actor_id,
        )
    )
    db.flush()
    return True


def _historical_job(db: Session, kind: str, run, cutoff: datetime) -> bool:
    if jobs.latest_operation(db, kind, run.id) is not None:
        return False
    if kind == "task_context":
        raise ValueError(f"Analysis task {run.id} is missing its E-040 operation")
    if kind in ("validation", "lab"):
        version = db.get(PersonaVersion, run.version_id)
        assert version is not None
        inputs = jobs.persona_inputs(kind, version, run.kind if kind == "validation" else "")
        scope = f"{version.id}:{run.kind}" if kind == "validation" else str(version.id)
    elif kind == "understanding":
        from app.models import TopicVersion

        topic_version = db.get(TopicVersion, run.version_id)
        assert topic_version is not None
        inputs = jobs.understanding_inputs(db, run.topic_id, topic_version)
        scope = str(topic_version.id)
    else:
        topic = db.get(Topic, run.topic_id)
        assert topic is not None
        inputs = jobs.monitor_inputs(db, topic)
        scope = str(topic.id)
    if hasattr(run, "content_hash"):
        inputs["content_hash"] = run.content_hash
    if hasattr(run, "model"):
        inputs["model"] = run.model
    if kind == "lab":
        inputs.update(models=run.models, suite_version=run.suite_version)
    if kind == "understanding":
        inputs.update(
            materials_hash=run.materials_hash,
            materials=[[i["item_id"], i["sha256"]] for i in run.materials],
            skill_version=run.skill_version,
        )
    if kind == "monitor":
        inputs["version_id"] = str(run.version_id)
    inputs.update(legacy_status=run.status, inventory_cutoff=cutoff.isoformat())
    return _held(
        db,
        kind,
        run.id,
        scope,
        inputs,
        "inventory",
        key=scope if kind == "monitor" else jobs.run_key(kind, scope, inputs),
        actor_id=run.started_by_id,
    )


def inventory(db: Session, actor_id: UUID, reason: str) -> int:
    _require_offline()
    gate = lock_control(db)
    if gate.mode != "closed":
        raise ValueError("Drain and close the queue before taking the inventory")
    cutoff = queue.db_now(db)
    count = 0
    for kind, model in queue.RUN_MODELS.items():
        for run in db.scalars(
            select(model)
            .where(
                model.status.in_(("queued", "running")),
                model.created_at <= cutoff,
            )
            .order_by(model.id)
        ):
            count += int(_historical_job(db, kind, run, cutoff))
    for item in db.scalars(
        select(KnowledgeItem)
        .where(
            KnowledgeItem.index_status == "pending",
            KnowledgeItem.created_at <= cutoff,
        )
        .order_by(KnowledgeItem.id)
    ):
        if jobs.latest_operation(db, "index", item.id) is None:
            inputs = jobs.index_inputs(item)
            count += _held(
                db,
                "index",
                item.id,
                str(item.id),
                inputs,
                "inventory",
                key=f"{item.id}:{jobs.digest(inputs)}",
            )
    for version in db.scalars(
        select(PersonaVersion)
        .where(
            PersonaVersion.state == "draft",
            PersonaVersion.created_at <= cutoff,
            ~select(ConsistencySignal.id)
            .where(
                ConsistencySignal.version_id == PersonaVersion.id,
                ConsistencySignal.content_hash == PersonaVersion.content_hash,
            )
            .exists(),
        )
        .order_by(PersonaVersion.id)
    ):
        if jobs.latest_operation(db, "signal", version.id) is None:
            inputs = jobs.persona_inputs("signal", version)
            count += _held(
                db,
                "signal",
                version.id,
                str(version.id),
                inputs,
                "inventory",
                key=f"{version.id}:{jobs.digest(inputs)}",
                reason="legacy_signal_absent",
            )
    for st in db.scalars(
        select(TopicMonitorSettings)
        .where(
            TopicMonitorSettings.enabled.is_(True),
            TopicMonitorSettings.next_run_at <= cutoff,
        )
        .order_by(TopicMonitorSettings.topic_id)
    ):
        scope = str(st.topic_id)
        assert st.next_run_at is not None
        slot = st.next_run_at.isoformat()
        inputs = {"topic_id": scope, "scheduled_for": slot}
        count += _held(
            db,
            "monitor",
            uuid5_slot(st.topic_id, slot),
            scope,
            inputs,
            "inventory",
            reason="legacy_missed_slot",
        )
    audit.record(
        db,
        actor_id=actor_id,
        action="queue.inventory",
        entity_type="queue",
        details={"reason": reason, "count": count, "cutoff": cutoff.isoformat()},
    )
    return count


def uuid5_slot(topic_id: UUID, slot: str) -> UUID:
    from uuid import uuid5

    return uuid5(topic_id, f"e040-held-slot:{slot}")


def open_epoch(
    db: Session,
    actor_id: UUID,
    epoch_id: UUID,
    reconciliation: str,
) -> None:
    _require_offline()
    gate = lock_control(db)
    current = db.get(QueueEpoch, epoch_id)
    if current is not None:
        if gate.mode == "open" and gate.epoch_id == current.id:
            return
        raise ValueError("This epoch was already used")
    if gate.mode != "closed":
        raise ValueError("The previous epoch must be closed")
    inventory_entry = db.scalar(
        select(AuditEvent)
        .where(
            AuditEvent.action == "queue.inventory",
        )
        .order_by(AuditEvent.occurred_at.desc())
        .limit(1)
    )
    last_epoch = db.scalar(select(func.max(QueueEpoch.opened_at)))
    if inventory_entry is None or (last_epoch and inventory_entry.occurred_at <= last_epoch):
        raise ValueError("Create a new inventory and reconcile external costs before opening")
    if db.scalar(select(BackgroundJob.id).where(BackgroundJob.state == "running").limit(1)):
        raise ValueError("Reconcile running jobs before opening a new epoch")
    now = queue.db_now(db)
    db.add(QueueEpoch(id=epoch_id, opened_at=now, actor_id=actor_id, reason=reconciliation))
    db.flush()
    gate.mode, gate.epoch_id, gate.maintenance_at = "open", epoch_id, None
    audit.record(
        db,
        actor_id=actor_id,
        action="queue.open",
        entity_type="queue",
        entity_id=epoch_id,
        details={"reconciliation": reconciliation, "inventory": str(inventory_entry.id)},
    )


def change_mode(db: Session, actor_id: UUID, mode: str, reason: str) -> None:
    gate = lock_control(db)
    if gate.mode == mode:
        return
    if mode == "draining" and gate.mode != "open":
        raise ValueError("Only an open queue can enter draining")
    if mode == "closed" and db.scalar(
        select(BackgroundJob.id)
        .where(
            BackgroundJob.state == "running",
            BackgroundJob.epoch_id == gate.epoch_id,
        )
        .limit(1)
    ):
        raise ValueError("Running operations remain. Drain and reconcile them before closing")
    gate.mode = mode
    audit.record(
        db,
        actor_id=actor_id,
        action=f"queue.{mode}",
        entity_type="queue",
        entity_id=gate.epoch_id,
        details={"reason": reason},
    )


def resolve_unknown(db: Session, actor_id: UUID, operation_id: UUID, evidence: str) -> None:
    """Release an obsolete operation or a financially reconciled task with no result."""
    _require_offline()
    identity = db.get(BackgroundJob, operation_id)
    if identity is None:
        raise ValueError("Operation not found")
    reconciled_task = identity.kind == "task_context"
    if not reconciled_task and jobs.inputs_current(db, identity):
        raise ValueError("An operation with current input requires explicit retry authorization")
    if reconciled_task:
        queue.lock_domain(db, identity)
    gate = lock_control(db)
    if gate.mode != "closed":
        raise ValueError("Close the queue before releasing an obsolete scope")
    scope = queue.lock_scope(db, identity.kind, identity.scope_key)
    job = queue.lock_job(db, identity.id)
    if (
        reconciled_task
        and job is not None
        and job.reason_code == "task_result_unrecoverable"
        and scope.blocked_operation_id != job.id
    ):
        return
    if job is None or job.state != "unknown" or scope.blocked_operation_id != job.id:
        raise ValueError("Operation has no current unknown block")
    if reconciled_task:
        attempts = db.execute(
            select(PaidAttempt, queue_store.attempt_not_sent())
            .join(PaidStep)
            .where(PaidStep.operation_id == job.id)
        ).all()
        disputed = [
            attempt
            for attempt, not_sent in attempts
            if not not_sent and (attempt.send_consumed_at is not None or attempt.state == "unknown")
        ]
        if (
            not disputed
            or any(attempt.reconcile_required for attempt, _ in attempts)
            or any(
                attempt.amount is None
                or attempt.currency != "RUB"
                or attempt.state == "possibly_sent"
                for attempt in disputed
            )
        ):
            raise ValueError("Reconcile all disputed task attempts before releasing the scope")
        job.reason_code = "task_result_unrecoverable"
    scope.blocked_operation_id = None
    job.revision += 1
    audit.record(
        db,
        actor_id=actor_id,
        action="queue.release_obsolete",
        entity_type="background_job",
        entity_id=job.id,
        details={
            "reason": evidence,
            **({"outcome": job.reason_code} if reconciled_task else {}),
        },
    )


def resolve_held(
    db: Session, actor_id: UUID, operation_id: UUID, decision: str, evidence: str
) -> None:
    _require_offline()
    # Gates remain externally disabled while resolving the inventoried set.
    identity = db.get(BackgroundJob, operation_id)
    if identity is None or identity.reason_code in ("legacy_missed_slot", "legacy_signal_absent"):
        raise ValueError("The inventoried observation is not an execution order")
    queue.lock_domain(db, identity)
    gate = lock_control(db)
    scope = queue.lock_scope(db, identity.kind, identity.scope_key)
    job = queue.lock_job(db, identity.id)
    if job is None or (
        job.state != "held"
        and not (
            decision == "unknown"
            and job.state in queue.QUEUE_ACTIVE
            and gate.mode in ("closed", "draining")
        )
    ):
        raise ValueError("Operation is not held or quarantinable")
    if (
        job.state == "running"
        and job.lease_until is not None
        and job.lease_until > queue.db_now(db)
    ):
        raise ValueError("Wait for the previous lease to expire before quarantine")
    if decision == "unknown":
        attempt_id = queue.unresolved_attempt(db, job.id)
        if attempt_id is not None and (attempt := db.get(PaidAttempt, attempt_id)) is not None:
            attempt.state, attempt.reason_code = "unknown", queue.PAYMENT_UNKNOWN
        queue.close_unknown(db, job, scope)
    elif decision == "failed":
        jobs._domain_draft(db, job, "failed", "operation_failed")
        queue.transition(job, "failed", queue.db_now(db), "operation_failed")
    elif decision == "done":
        if jobs._domain_outcome(db, job) != "done":
            raise ValueError("No committed result is available")
        queue.transition(job, "done", queue.db_now(db), None)
    else:
        if gate.mode != "open" or gate.epoch_id is None or scope.blocked_operation_id is not None:
            raise ValueError("An open reconciled epoch and a free scope are required")
        # Exact inputs must still match; only the operator supplies proof of no prior send.
        comparison = {
            k: v for k, v in job.inputs.items() if k not in ("legacy_status", "inventory_cutoff")
        }
        if not jobs.inputs_match(db, job, expected=jobs.digest(comparison)):
            raise ValueError("The historical inputs lack verifiable current provenance")
        now = queue.db_now(db)
        job.epoch_id, job.admission = gate.epoch_id, "legacy_reviewed"
        job.queued_at, job.available_at, job.dispatched_at = now, now, None
        jobs._domain_draft(db, job, "retry", "retry_scheduled")
        queue.transition(job, "queued", now, None)
    audit.record(
        db,
        actor_id=actor_id,
        action=f"queue.held.{decision}",
        entity_type="background_job",
        entity_id=job.id,
        details={"evidence": evidence},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("inventory", "open", "draining", "closed", "resolve-held", "release-obsolete"),
    )
    parser.add_argument("--actor", type=UUID, required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--epoch", type=UUID)
    parser.add_argument("--operation", type=UUID)
    parser.add_argument("--decision", choices=("unknown", "done", "failed", "queued"))
    args = parser.parse_args()
    evidence = args.evidence.strip()
    if not 1 <= len(evidence) <= 500:
        parser.error("Provide a 1–500 character evidence reference")
    with session_factory().begin() as db:
        actor = db.get(User, args.actor)
        if actor is None or not actor.is_active or "admin" not in actor.roles:
            parser.error("An active administrator must be identified")
        if args.action == "inventory":
            result = str(inventory(db, args.actor, evidence))
        elif args.action == "open":
            if args.epoch is None:
                parser.error("--epoch is required")
            open_epoch(db, args.actor, args.epoch, evidence)
            result = str(args.epoch)
        elif args.action == "resolve-held":
            if args.operation is None or args.decision is None:
                parser.error("--operation and --decision are required")
            resolve_held(db, args.actor, args.operation, args.decision, evidence)
            result = args.decision
        elif args.action == "release-obsolete":
            if args.operation is None:
                parser.error("--operation is required")
            resolve_unknown(db, args.actor, args.operation, evidence)
            result = "released"
        else:
            change_mode(db, args.actor, args.action, evidence)
            result = args.action
    print(result)


if __name__ == "__main__":
    main()
