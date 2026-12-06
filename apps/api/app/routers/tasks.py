"""Shared HTTP entry point for task material intake and internal context."""

import json
from datetime import datetime
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, Header, UploadFile
from pydantic import BaseModel

from app import jobs
from app.ai import persona_analyst
from app.ai.paid_steps import PaidStepStopped
from app.ai.skill_registry import RunResult
from app.deps import DB, CurrentUser
from app.errors import ApiError
from app.knowledge.storage import MAX_FILE_BYTES
from app.schemas import OperationView
from app.services import (
    analysis_tasks,
    skills,
    task_context,
    task_materials,
    task_perspectives,
    task_results,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])
_intake_slots = BoundedSemaphore(2)


class TaskAccepted(BaseModel):
    id: UUID


class MaterialView(BaseModel):
    id: UUID
    role: str
    title: str
    sha256: str
    extraction_status: str
    extraction_note: str
    has_file: bool


class TaskView(BaseModel):
    id: UUID
    title: str
    created_at: datetime
    finished_at: datetime | None
    materials: list[MaterialView]
    operation: OperationView
    analysis_status: str | None = None
    analysis: RunResult | None = None
    context: task_context.ContextSnapshot | None = None
    context_freshness: Literal["current", "stale"] | None = None
    passports: list[task_perspectives.PassportReference] = []
    perspective_status: str | None = None
    perspectives: persona_analyst.Result | None = None
    output_status: task_results.OutputStatus | None = None
    output: task_results.Output | None = None
    confirmed_cost_rub: str = "0"
    cost_uncertain: bool = False


@router.post("", response_model=TaskAccepted, status_code=202)
def create(
    db: DB,
    p: CurrentUser,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
    title: Annotated[str, Form(min_length=1, max_length=500)],
    comment: Annotated[str, Form(max_length=40000)] = "",
    publication: Annotated[str, Form(max_length=40000)] = "",
    topic_id: Annotated[UUID | None, Form()] = None,
    persona_ids: Annotated[list[UUID] | None, Form()] = None,
    attachments: Annotated[list[UploadFile] | None, File()] = None,
    prepare_result: Annotated[bool, Form()] = False,
) -> TaskAccepted:
    task_context.require_access(p)
    files = attachments or []
    if len(files) > task_materials.MAX_ATTACHMENTS:
        raise ApiError(422, "too_many_attachments", "Допускается до пяти вложений")
    if not _intake_slots.acquire(blocking=False):
        raise ApiError(503, "ingestion_busy", "Слишком много одновременных загрузок")
    try:
        remaining = MAX_FILE_BYTES
        inputs = []
        for uploaded in files:
            data = uploaded.file.read(remaining + 1)
            remaining -= len(data)
            if remaining < 0:
                raise ApiError(413, "file_too_large", "Общий размер вложений превышает 20 МБ")
            inputs.append(task_materials.Attachment(uploaded.filename or "Вложение", data))
        task = analysis_tasks.start(
            db,
            p,
            intent_key=key,
            title=title,
            comment=comment,
            publication=publication,
            topic_id=topic_id,
            attachments=tuple(inputs),
            persona_ids=persona_ids,
            prepare_result=prepare_result,
        )
        return TaskAccepted(id=task.id)
    finally:
        _intake_slots.release()


@router.get("/{task_id}", response_model=TaskView)
def read(task_id: UUID, db: DB, p: CurrentUser) -> TaskView:
    task = analysis_tasks.visible(db, p, task_id)
    operation = jobs.operation_fields(
        db,
        p,
        jobs.latest_operation(db, analysis_tasks.KIND, task_id),
    )
    assert operation is not None
    result = dict(task.result or {}) if task.status == "done" else {}
    if result.get("analysis") is not None:
        result["analysis"] = RunResult.model_validate_json(json.dumps(result["analysis"]))
    amount, uncertain = skills.run_spend(db, [task_id], operation_kind=analysis_tasks.KIND)[task_id]
    view = TaskView.model_validate(
        {
            "id": task.id,
            "title": task.title,
            "created_at": task.created_at,
            "finished_at": task.finished_at,
            "operation": operation,
            "confirmed_cost_rub": format(amount, "f"),
            "cost_uncertain": uncertain,
            "materials": [
                {
                    "id": entry.id,
                    "role": entry.role,
                    "title": entry.title,
                    "sha256": entry.sha256,
                    "extraction_status": entry.extraction_status,
                    "extraction_note": entry.extraction_note,
                    "has_file": entry.file_id is not None,
                }
                for entry in analysis_tasks.materials(db, task_id, include_text=False)
            ],
            **result,
        }
    )
    if view.context is not None:
        try:
            task_context.require_current_snapshot(db, p, view.context)
        except PaidStepStopped:
            view.context_freshness = "stale"
            view.context = task_context.visible_snapshot(db, p, view.context)
            view.context.confirmed = []
            if view.context.status == "ready":
                view.context.status = "insufficient_evidence"
            if view.output is not None:
                view.output = None
                view.output_status = "context_no_longer_current"
            if view.perspectives is not None:
                view.perspectives = None
                view.perspective_status = "context_no_longer_current"
        else:
            view.context_freshness = "current"
    if task.perspective_plan:
        plan = task_perspectives.Plan.model_validate(task.perspective_plan)
        try:
            task_perspectives.require_access(p)
            active, _ = task_perspectives.read_passports(
                db, [ref.persona_id for ref in plan.passports]
            )
        except ApiError:
            active = []
        if active == plan.passports:
            view.passports = plan.passports
        else:
            view.perspectives = None
            view.perspective_status = "passports_no_longer_current"
            if view.output is not None:
                view.output = None
                view.output_status = "context_no_longer_current"
    return view
