"""Task intake, E-040 admission and durable internal context preparation."""

import json
from dataclasses import asdict
from hashlib import sha256
from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, jobs
from app import job_queue as queue
from app.ai import persona_analyst, topic_researcher
from app.ai import skill_registry as registry
from app.ai.paid_steps import PaidStepStopped, current_paid_step
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError, not_found
from app.models import AnalysisTask, AnalysisTaskMaterial, BackgroundJob, Topic, User, UserSession
from app.rbac import Perm, permissions_for
from app.services import skills, task_context, task_materials, task_perspectives, task_results

KIND = "task_context"


def visible(db: Session, p: Principal, task_id: UUID) -> AnalysisTask:
    task = db.get(AnalysisTask, task_id)
    if task is None or task.started_by_id != p.user.id:
        raise not_found("Задание")
    task_context.require_access(p)
    return task


def start(
    db: Session,
    p: Principal,
    *,
    intent_key: UUID,
    title: str,
    comment: str,
    publication: str,
    topic_id: UUID | None,
    attachments: tuple[task_materials.Attachment, ...],
    persona_ids: list[UUID] | None = None,
    prepare_result: bool = False,
) -> AnalysisTask:
    task_context.require_access(p)
    title = title.strip()
    if not title:
        raise ApiError(422, "material_title_required", "Укажите название задания")
    material_digest = jobs.digest(
        [
            comment.strip(),
            publication.strip(),
            [sha256(file.data).hexdigest() for file in attachments],
        ]
    )
    fingerprint_fields = [
        KIND,
        title,
        str(topic_id) if topic_id else None,
        material_digest,
        [file.filename for file in attachments],
    ]
    if persona_ids:
        fingerprint_fields.append([str(persona_id) for persona_id in persona_ids])
    if prepare_result:
        fingerprint_fields.append("prepare_result")
    fingerprint = jobs.digest(fingerprint_fields)
    intent = queue.Intent(p.user.id, intent_key, fingerprint)
    if previous := queue.lookup_intent(db, intent):
        operation = db.get(BackgroundJob, previous.operation_id)
        if operation is None or operation.kind != KIND:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        if persona_ids:
            task_perspectives.require_access(p)
        return visible(db, p, operation.domain_id)

    queue.require_admission(db)
    if topic_id is not None:
        task_context.require_approved_topic(db, topic_id)
    task_id = uuid4()
    prepared = task_materials.prepare(
        comment=comment,
        publication=publication,
        attachments=attachments,
    )

    def create_domain() -> UUID:
        inputs = task_materials.persist(db, prepared)
        snapshot = None
        readable = any(item.text.strip() for item in inputs)
        plan = (
            task_perspectives.prepare(db, p, persona_ids, readable=readable)
            if persona_ids
            else None
        )
        if plan and plan.skill:
            try:
                constraints = plan.skill.definition.input_schema
                perspective_preview = task_materials.preview_input(title, inputs, constraints)
                assert perspective_preview is not None
                constraints.validate_input(perspective_preview)
            except ValueError as exc:
                raise ApiError(422, "skill_input_invalid", str(exc)) from exc
        if readable:
            try:
                snapshot = skills.snapshot_for(db, topic_researcher.SKILL, None)
                constraints = snapshot.definition.input_schema
                preview = task_materials.preview_input(title, inputs, constraints)
                assert preview is not None
                constraints.validate_input(preview)
            except ValueError as exc:
                raise ApiError(422, "skill_input_invalid", str(exc)) from exc
            except ApiError as exc:
                if exc.code != "llm_not_configured":
                    raise
        output_plan = task_results.snapshot(db) if prepare_result and readable else None
        if output_plan is not None:
            try:
                task_results.preview_input(title, inputs, output_plan)
            except ValueError as exc:
                raise ApiError(422, "skill_input_invalid", str(exc)) from exc
        db.add(
            AnalysisTask(
                id=task_id,
                started_by_id=p.user.id,
                title=title,
                selected_topic_id=topic_id,
                input_digest=fingerprint,
                skill_snapshot=snapshot.model_dump(mode="json") if snapshot else None,
                perspective_plan=plan.model_dump(mode="json") if plan else None,
                result_plan={"skills": output_plan.model_dump(mode="json") if output_plan else None}
                if prepare_result
                else None,
            )
        )
        db.flush()
        db.add_all(
            AnalysisTaskMaterial(task_id=task_id, position=n, **asdict(item))
            for n, item in enumerate(inputs)
        )
        audit.record(
            db,
            actor_id=p.user.id,
            action="task.context_queued",
            entity_type="analysis_task",
            entity_id=task_id,
            details={"material_count": len(inputs)},
        )
        return task_id

    scope = f"{p.user.id}:{material_digest}"
    operation = jobs.admit(
        db,
        queue.JobSpec(
            KIND, task_id, f"{p.user.id}:{fingerprint}", scope, fingerprint, "manual", p.user.id
        ),
        intent,
        create_domain=create_domain,
    )
    jobs.commit(db)
    return visible(db, p, operation.domain_id)


def materials(db: Session, task_id: UUID, *, include_text: bool = True):
    stmt = (
        select(AnalysisTaskMaterial)
        .where(AnalysisTaskMaterial.task_id == task_id)
        .order_by(AnalysisTaskMaterial.position)
    )
    if not include_text:
        from sqlalchemy.orm import defer

        stmt = stmt.options(defer(AnalysisTaskMaterial.text))
    return list(db.scalars(stmt))


def _worker_principal(db: Session, actor_id: UUID | None) -> Principal:
    actor = db.get(User, actor_id, populate_existing=True) if actor_id else None
    if actor is None or not actor.is_active:
        raise PaidStepStopped("input_changed")
    principal = Principal(actor, cast(UserSession, None), actor.roles, permissions_for(actor.roles))
    try:
        task_context.require_access(principal)
    except ApiError:
        raise PaidStepStopped("input_changed") from None
    return principal


def execute(task_id: UUID) -> None:
    execution = queue.current_execution.get()
    assert execution is not None
    with session_factory()() as db:
        operation = jobs.fence(db, execution)
        task = db.get(AnalysisTask, task_id)
        if operation.domain_id != task_id or task is None or task.status != "queued":
            return
        principal = _worker_principal(db, task.started_by_id)
        plan = (
            task_perspectives.Plan.model_validate(task.perspective_plan)
            if task.perspective_plan
            else None
        )
        if plan:
            _require_current_passports(db, principal, plan)
        selected = task.selected_topic_id
        if selected is not None:
            task_context.require_approved_topic(db, selected)
        saved = materials(db, task_id)
        inputs = tuple(
            task_materials.TaskMaterial(
                item.id,
                cast(task_materials.MaterialRole, item.role),
                item.title,
                item.text,
                item.sha256,
                item.extraction_status,
            )
            for item in saved
        )
        snapshot = (
            registry.RunSnapshot.model_validate(task.skill_snapshot)
            if task.skill_snapshot
            else None
        )
        result_requested = task.result_plan is not None
        raw_result_plan = task.result_plan["skills"] if task.result_plan else None
        output_plan = task_results.Plan.model_validate(raw_result_plan) if raw_result_plan else None
        constraints = snapshot.definition.input_schema if snapshot else None
        preview = task_materials.preview_input(task.title, inputs, constraints)
        actor_id = task.started_by_id
        task.status = "running"
        db.commit()

    checkpoint = task.result
    if checkpoint is None:
        analysis = (
            registry.run_snapshot(snapshot, preview, run_id=task_id)
            if snapshot is not None and preview is not None
            else None
        )
        # Search terms originate in the task materials, never in model-invented findings.
        primary = [item.text for item in inputs if item.role != "supplement" and item.text]
        content = "\n".join(text[:4000] for text in primary or [item.text for item in inputs])
        with session_factory()() as db:
            p = _worker_principal(db, actor_id)
            context = task_context.build(
                db,
                p,
                content=content,
                today=queue.db_now(db).date(),
                selected_topic=selected,
                # Use lexical retrieval for the extended pipeline, without an extra embedding step.
                use_semantic=plan is None and not result_requested,
            )
        checkpoint = {
            "analysis_status": "done"
            if analysis is not None
            else ("model_unavailable" if preview is not None else "no_readable_material"),
            "analysis": analysis.model_dump(mode="json") if analysis is not None else None,
            "context": context.model_dump(mode="json"),
        }
        if plan or result_requested:
            with session_factory()() as db:
                jobs.fence(db, execution)
                row = db.get(AnalysisTask, task_id)
                assert row is not None
                row.result = checkpoint
                db.commit()

    context = task_context.ContextSnapshot.model_validate(checkpoint["context"])
    perspective_result = None
    perspective_status = "not_requested"
    if plan:
        if preview is None:
            perspective_status = "no_readable_material"
        elif context.status == "topic_selection_required":
            perspective_status = "topic_selection_required"
        elif plan.skill is None:
            perspective_status = "model_unavailable"
        else:
            with session_factory()() as db:
                p = _worker_principal(db, actor_id)
                lenses = _require_current_passports(db, p, plan)
                task_context.require_current_snapshot(db, p, context)
            selected_input = task_materials.preview_input(
                task.title, inputs, plan.skill.definition.input_schema
            )
            assert selected_input is not None
            evidence = task_perspectives.evidence_for(selected_input, context)
            perspective_result = persona_analyst.compare(
                plan.skill,
                task_id,
                lenses,
                evidence,
                jobs.digest(
                    {
                        "context": checkpoint["context"],
                        "evidence": [[ref.model_dump(mode="json"), text] for ref, text in evidence],
                    }
                ),
            )
            perspective_status = "done"

    if result_requested:
        assert actor_id is not None
        _require_output_inputs(actor_id, context, plan)
        analysis = (
            registry.RunResult.model_validate_json(json.dumps(checkpoint["analysis"]))
            if checkpoint["analysis"] is not None
            else None
        )
        try:
            output_status, output = task_results.build(
                output_plan,
                task_id,
                actor_id,
                task_results.preview_input(task.title, inputs, output_plan),
                context,
                analysis,
                perspective_result,
                {item.id: len(item.text) for item in inputs},
                topic_selected_explicitly=selected is not None,
            )
        except queue.LeaseLost:
            # The paid fence can reject stale inputs as well as a lost lease.
            _require_output_inputs(actor_id, context, plan)
            raise
        checkpoint["output_status"] = output_status
        checkpoint["output"] = output.model_dump(mode="json")

    with session_factory()() as db:
        jobs.fence(db, execution)
        task = db.get(AnalysisTask, task_id)
        assert task is not None
        current = _worker_principal(db, actor_id)
        # Recheck sources after network work; a role change cannot commit restricted citations.
        if context.knowledge and not current.has(Perm.KNOWLEDGE_READ):
            raise PaidStepStopped("input_changed")
        if context.topic:
            active_version = db.scalar(
                select(Topic.active_version_id)
                .where(
                    Topic.id == context.topic.topic_id,
                    Topic.status.not_in(("archived", "suspended")),
                )
                .with_for_update(read=True, of=Topic)
            )
            if active_version != context.topic.version_id:
                raise PaidStepStopped("input_changed")
        if plan:
            _require_current_passports(db, current, plan, lock=True)
        if plan or result_requested:
            task_context.require_current_snapshot(db, current, context, lock=True)
        if plan:
            checkpoint["perspective_status"] = perspective_status
            checkpoint["perspectives"] = (
                perspective_result.model_dump(mode="json") if perspective_result else None
            )
        task.result = checkpoint
        task.status, task.finished_at = "done", queue.db_now(db)
        audit.record(
            db,
            actor_id=actor_id,
            action="task.context_prepared",
            entity_type="analysis_task",
            entity_id=task_id,
            details={
                "status": context.status,
                **({"output_status": checkpoint["output_status"]} if result_requested else {}),
            },
        )
        queue.finish(db, operation.id, execution.token, "done")
        db.commit()


def _require_output_inputs(
    actor_id: UUID, context: task_context.ContextSnapshot, plan: task_perspectives.Plan | None
) -> None:
    with session_factory()() as db:
        p = _worker_principal(db, actor_id)
        if plan:
            _require_current_passports(db, p, plan)
        task_context.require_current_snapshot(db, p, context)


def _require_current_passports(
    db: Session, p: Principal, plan: task_perspectives.Plan, *, lock: bool = False
) -> list[dict]:
    try:
        task_perspectives.require_access(p)
        current, lenses = task_perspectives.read_passports(
            db, [ref.persona_id for ref in plan.passports], lock=lock
        )
    except ApiError:
        raise PaidStepStopped("input_changed") from None
    if current != plan.passports:
        raise PaidStepStopped("input_changed")
    return lenses


def perspective_inputs_current(db: Session, task: AnalysisTask) -> bool:
    paid = current_paid_step()
    if paid is None or paid.stage not in {"task-perspectives", "task-result"}:
        return True
    if task.result is None or (
        paid.stage == "task-result"
        and not task.result_plan
        or paid.stage == "task-perspectives"
        and not task.perspective_plan
    ):
        return False
    try:
        p = _worker_principal(db, task.started_by_id)
        if task.perspective_plan:
            _require_current_passports(
                db, p, task_perspectives.Plan.model_validate(task.perspective_plan)
            )
        task_context.require_current_snapshot(
            db, p, task_context.ContextSnapshot.model_validate(task.result["context"])
        )
    except PaidStepStopped:
        return False
    return True
