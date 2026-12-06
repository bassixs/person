"""Management and internally scoped runs of document-analysis skills."""

import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app import jobs
from app.ai import persona_analyst, task_editor
from app.ai import persona_profile as profile
from app.ai import skill_registry as registry
from app.deps import DB, CurrentUser
from app.models import SkillRun
from app.passport import FIELD_TYPES
from app.rbac import Perm
from app.schemas import OperationView
from app.services import skills

router = APIRouter(prefix="/skills", tags=["skills"])
IntentKey = Annotated[UUID, Header(alias="Idempotency-Key")]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftIn(Body):
    expected_revision: int = Field(ge=0, strict=True)
    definition: registry.SkillDefinition


class PublishIn(Body):
    expected_revision: int = Field(ge=1, strict=True)


class SwitchIn(Body):
    expected_active: str = Field(min_length=1, max_length=16)


class ActivateIn(SwitchIn):
    version: str = Field(min_length=1, max_length=16)


class RunIn(Body):
    title: str = Field(min_length=1, max_length=500, pattern=r"\S")
    material_ids: list[UUID] = Field(min_length=1, max_length=20)


class PreviewIn(RunIn):
    expected_revision: int = Field(ge=1, strict=True)


class DefinitionOut(BaseModel):
    definition: registry.SkillDefinition
    definition_digest: str
    input_json_schema: dict[str, Any]
    output_json_schema: dict[str, Any]


class VersionOut(DefinitionOut):
    label: str
    source_revision: int | None


class DraftOut(DefinitionOut):
    revision: int


class SkillOut(BaseModel):
    skill: registry.CatalogEntry
    draft: DraftOut | None
    published: list[VersionOut]
    active: str
    previous: str | None


class RunOut(BaseModel):
    id: UUID
    slug: str
    title: str
    material_ids: list[UUID]
    status: str
    version: str
    draft_revision: int | None
    definition_digest: str
    input_digest: str
    requested_model: str
    model: str | None
    result: registry.RunResult | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None
    operation: OperationView | None
    confirmed_cost_rub: str
    cost_uncertain: bool


def _definition(slug: str, value: registry.SkillDefinition) -> DefinitionOut:
    if slug == profile.SLUG:
        input_schema = {
            "type": "object",
            "required": ["original_legend", "sections"],
            "properties": {
                "original_legend": {
                    "type": "string",
                    "maxLength": min(
                        value.input_schema.max_material_chars, value.input_schema.max_total_chars
                    ),
                },
                "sections": {
                    "type": "array",
                    "uniqueItems": True,
                    "minItems": 1,
                    "maxItems": 9,
                    "items": {"enum": list(FIELD_TYPES)},
                },
            },
        }
        output_schema = profile.ModelProfile.model_json_schema(mode="validation")
    elif slug == persona_analyst.SLUG:
        input_schema = {
            "type": "object",
            "required": ["event_evidence", "analytical_lenses"],
            "properties": {
                "event_evidence": {"type": "array"},
                "analytical_lenses": {"type": "array", "minItems": 1, "maxItems": 3},
            },
        }
        output_schema = persona_analyst.Response.model_json_schema(mode="validation")
    elif slug in {task_editor.EDITOR, task_editor.CHECKER}:
        is_editor = slug == task_editor.EDITOR
        records = "confirmed_records" if is_editor else "records_to_verify"
        properties: dict[str, Any] = {
            "original_excerpts": {
                "type": "object",
                "maxProperties": value.input_schema.max_materials,
                "additionalProperties": {"type": "string", "maxLength": 900},
            },
            records: {"type": "object", "maxProperties": 8},
        }
        if not is_editor:
            properties["context_caveats"] = {"type": "array", "items": {"type": "string"}}
            properties["truncated_excerpts"] = {"type": "array", "items": {"type": "string"}}
        input_schema = {"type": "object", "required": list(properties), "properties": properties}
        schema = task_editor.Selection if is_editor else task_editor.Review
        output_schema = schema.model_json_schema(mode="validation")
    else:
        input_schema = value.input_schema.json_schema()
        output_schema = value.output_schema.json_schema()
    return DefinitionOut(
        definition=value,
        definition_digest=value.digest(),
        input_json_schema=input_schema,
        output_json_schema=output_schema,
    )


def _out(slug: str, state: registry.RegistryState) -> SkillOut:
    return SkillOut(
        skill=skills.entry(slug),
        draft=DraftOut(
            revision=state.draft.revision, **_definition(slug, state.draft.definition).model_dump()
        )
        if state.draft
        else None,
        published=[
            VersionOut(
                label=version.label,
                source_revision=version.source_revision,
                **_definition(slug, version.definition).model_dump(),
            )
            for version in state.published
        ],
        active=state.active,
        previous=state.previous,
    )


def _run_out(run: SkillRun, p: CurrentUser, spend: tuple[Decimal, bool]) -> RunOut:
    snapshot = registry.RunSnapshot.model_validate(run.snapshot)
    data = {
        "id": run.id,
        "slug": run.slug,
        "title": run.title,
        "material_ids": run.material_ids,
        "status": run.status,
        "version": snapshot.version,
        "draft_revision": snapshot.draft_revision,
        "definition_digest": snapshot.definition.digest(),
        "input_digest": run.input_digest,
        "requested_model": snapshot.model,
        "model": run.model,
        "result": registry.RunResult.model_validate_json(json.dumps(run.result))
        if run.result
        else None,
        "error": run.error,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
        "operation": None,
        "confirmed_cost_rub": format(spend[0], "f"),
        "cost_uncertain": spend[1],
    }
    return RunOut.model_validate({**data, **jobs.project_run(run, p)})


@router.get("", response_model=list[registry.CatalogEntry])
def catalog(
    p: CurrentUser,
    input_kind: Literal[
        "materials", "persona_profile", "task_perspectives", "task_result", "all"
    ] = "materials",
) -> tuple[registry.CatalogEntry, ...]:
    p.require(Perm.TOPIC_READ_ALL)
    return tuple(
        entry for entry in registry.CATALOG if input_kind == "all" or entry.input_kind == input_kind
    )


@router.get("/{slug}", response_model=SkillOut)
def detail(slug: str, db: DB, p: CurrentUser) -> SkillOut:
    p.require(Perm.TOPIC_READ_ALL)
    return _out(slug, skills.state(db, slug)[1])


@router.put("/{slug}/draft", response_model=SkillOut)
def save_draft(slug: str, body: DraftIn, request: Request, db: DB, p: CurrentUser) -> SkillOut:
    return _out(
        slug,
        skills.update(
            db,
            p,
            request,
            slug,
            "draft_saved",
            definition=body.definition,
            expected_revision=body.expected_revision,
        ),
    )


@router.post("/{slug}/versions", response_model=SkillOut)
def publish(slug: str, body: PublishIn, request: Request, db: DB, p: CurrentUser) -> SkillOut:
    return _out(
        slug,
        skills.update(
            db,
            p,
            request,
            slug,
            "published",
            expected_revision=body.expected_revision,
        ),
    )


@router.post("/{slug}/activate", response_model=SkillOut)
def activate(slug: str, body: ActivateIn, request: Request, db: DB, p: CurrentUser) -> SkillOut:
    return _out(
        slug,
        skills.update(
            db,
            p,
            request,
            slug,
            "activated",
            label=body.version,
            expected_active=body.expected_active,
        ),
    )


@router.post("/{slug}/rollback", response_model=SkillOut)
def rollback(slug: str, body: SwitchIn, request: Request, db: DB, p: CurrentUser) -> SkillOut:
    return _out(
        slug,
        skills.update(
            db,
            p,
            request,
            slug,
            "rolled_back",
            expected_active=body.expected_active,
        ),
    )


@router.post("/{slug}/draft/runs", response_model=RunOut, status_code=202)
def preview(
    slug: str, body: PreviewIn, request: Request, db: DB, p: CurrentUser, _key: IntentKey
) -> RunOut:
    run = skills.start(
        db,
        p,
        request,
        slug,
        body.title,
        body.material_ids,
        expected_revision=body.expected_revision,
    )
    return _run_out(run, p, skills.run_spend(db, [run.id])[run.id])


@router.post("/{slug}/runs", response_model=RunOut, status_code=202)
def run_active(
    slug: str, body: RunIn, request: Request, db: DB, p: CurrentUser, _key: IntentKey
) -> RunOut:
    run = skills.start(db, p, request, slug, body.title, body.material_ids, expected_revision=None)
    return _run_out(run, p, skills.run_spend(db, [run.id])[run.id])


@router.get("/{slug}/runs", response_model=list[RunOut])
def history(
    slug: str,
    db: DB,
    p: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RunOut]:
    runs = skills.history(db, p, slug, limit=limit, offset=offset)
    spend = skills.run_spend(db, [run.id for run in runs])
    return [_run_out(run, p, spend[run.id]) for run in runs]


@router.get("/{slug}/runs/{run_id}", response_model=RunOut)
def get_run(slug: str, run_id: UUID, db: DB, p: CurrentUser) -> RunOut:
    run = skills.visible_run(db, p, slug, run_id)
    return _run_out(run, p, skills.run_spend(db, [run.id])[run.id])
