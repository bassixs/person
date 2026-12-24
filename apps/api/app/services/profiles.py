"""Studio integration for the managed persona-profile skill."""

import json
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from typing import Literal
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, jobs
from app import job_queue as queue
from app.ai import persona_profile as profile
from app.ai import skill_registry as registry
from app.ai.client import llm_configured
from app.ai.report_rules import provider_id
from app.config import model_for
from app.deps import Principal
from app.errors import ApiError, not_found
from app.models import (
    AuditEvent,
    BackgroundJob,
    Persona,
    PersonaSourceMaterial,
    PersonaVersion,
    SkillRun,
    ValidationIssue,
    ValidationRun,
)
from app.passport import (
    ALL_FIELD_PATHS,
    FIELD_TYPES,
    TRAIT_KEYS,
    Passport,
    PassportField,
    Portrait,
    PortraitBlock,
    Trait,
    empty_passport,
    utf16_length,
)
from app.rbac import Perm
from app.schemas import ProfileProvenance
from app.services import personas

Mode = Literal["complete", "rebuild", "refine"]
EXTRA_PATHS = {"portrait", *(f"traits.{key}" for key in TRAIT_KEYS)}


def v2_adapter() -> ModuleType:
    name = "app.ai.persona_profile_v2"
    if find_spec(name) is None:
        raise ApiError(503, "profile_v2_unavailable", "Навык формирования v2 недоступен")
    return import_module(name)


def rules_version_for(mode: Mode | None) -> str:
    return str(v2_adapter().RULES_VERSION) if mode else profile.RULES_VERSION


def parse_result(run: SkillRun) -> profile.ProfileResult | None:
    if not run.result:
        return None
    model = v2_adapter().ProfileResultV2 if context(run).mode else profile.ProfileResult
    return model.model_validate_json(json.dumps(run.result))


class ProfileInput(BaseModel):
    persona_id: UUID
    version_id: UUID
    base_revision: int
    source_id: UUID
    source_hash: str
    sections: tuple[str, ...]
    baseline: dict[str, str]
    protected_paths: tuple[str, ...]
    editor_context: dict[str, str | list[str] | int]
    rules_version: str = Field(min_length=1)
    mode: Mode | None = None
    refinement: dict[str, object] | None = None


class Review(BaseModel):
    revision: int
    content_hash: str
    applied_paths: list[str]
    skipped_paths: dict[str, str]
    applied_version_id: UUID | None = None
    applied_revision: int | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if self.applied_version_id is None:
            data.pop("applied_version_id", None)
            data.pop("applied_revision", None)
        return data


def context(run: SkillRun) -> ProfileInput:
    return ProfileInput.model_validate(run.profile_input)


def visible_persona(db: Session, p: Principal, persona_id: UUID) -> Persona:
    p.require(Perm.PERSONA_READ_ALL)
    return personas.visible_persona(db, p, persona_id)


def visible_run(db: Session, p: Principal, persona_id: UUID, run_id: UUID) -> SkillRun:
    visible_persona(db, p, persona_id)
    row = db.get(SkillRun, run_id)
    if row is None or row.slug != profile.SLUG or context(row).persona_id != persona_id:
        raise not_found("Подготовка профиля")
    return row


def history(db: Session, p: Principal, persona_id: UUID, limit: int, offset: int) -> list[SkillRun]:
    visible_persona(db, p, persona_id)
    return list(
        db.scalars(
            select(SkillRun)
            .where(
                SkillRun.slug == profile.SLUG,
                SkillRun.profile_input["persona_id"].as_string() == str(persona_id),
            )
            .order_by(SkillRun.created_at.desc(), SkillRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def _fingerprint(snapshot: registry.RunSnapshot, data: ProfileInput) -> str:
    return jobs.digest(
        [
            snapshot.model_dump(mode="json"),
            data.model_dump(mode="json", exclude_none=True),
            provider_id(),
        ]
    )


def _path_value(passport: Passport, path: str) -> PassportField | Trait | str:
    if path == "portrait":
        return passport.portrait.text if passport.portrait else ""
    section, key = path.split(".", 1)
    if section == "traits":
        return (passport.traits or {}).get(key, Trait())
    item = passport.sections[section]
    return item.narrative if key == "narrative" else item.fields[key]


def _path_digest(passport: Passport, path: str) -> str:
    value = _path_value(passport, path)
    return jobs.digest(value if isinstance(value, str) else value.model_dump(mode="json"))


PROFILE_CHANGE_ACTIONS = ("persona.edit", "persona.proposal_accept", "persona.profile_apply")


def _version_lineage(db: Session, version: PersonaVersion) -> list[str]:
    versions = [str(version.id)]
    parent = version.based_on_version_id
    while parent is not None and str(parent) not in versions:
        if (
            db.scalar(
                select(AuditEvent.id)
                .where(
                    AuditEvent.entity_id == versions[-1],
                    AuditEvent.entity_type == "persona_version",
                    AuditEvent.action == "persona.profile_rebuild",
                )
                .limit(1)
            )
            is not None
        ):
            break
        ancestor = db.get(PersonaVersion, parent)
        if ancestor is None or ancestor.persona_id != version.persona_id:
            break
        versions.append(str(ancestor.id))
        parent = ancestor.based_on_version_id
    return versions


def provenance_for(
    db: Session, p: Principal, version: PersonaVersion, passport: Passport
) -> dict[str, ProfileProvenance] | None:
    if not p.has(Perm.PERSONA_READ_ALL):
        return None
    versions = _version_lineage(db, version)
    by_version: dict[str, list[AuditEvent]] = {item: [] for item in versions}
    for event in db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.entity_type == "persona_version",
            AuditEvent.entity_id.in_(versions),
            AuditEvent.action.in_(PROFILE_CHANGE_ACTIONS),
        )
        .order_by(
            AuditEvent.details["revision"].as_integer().desc().nulls_last(),
            AuditEvent.occurred_at.desc(),
            AuditEvent.id.desc(),
        )
    ):
        if event.entity_id is not None:
            by_version[event.entity_id].append(event)

    # The latest change wins, even if a later manual edit restores the old value.
    seen: set[str] = set()
    candidates: dict[str, tuple[ProfileProvenance, str]] = {}
    for events in by_version.values():
        for event in events:
            details = event.details
            changed = details.get("changed", [])
            if event.action == "persona.proposal_accept":
                changed = [details.get("field_path")]
            for path in changed:
                if path in seen or path not in ALL_FIELD_PATHS:
                    continue
                seen.add(path)
                evidence = details.get("provenance", {}).get(path)
                if event.action != "persona.profile_apply" or not evidence:
                    continue
                if evidence.get("accepted_value_hash") != _path_digest(passport, path):
                    continue
                candidates[path] = (
                    ProfileProvenance.model_validate(evidence),
                    evidence["source_hash"],
                )
    if not candidates:
        return None
    source_hashes = {
        source.id: profile.source_hash(source.content)
        for source in db.scalars(
            select(PersonaSourceMaterial).where(
                PersonaSourceMaterial.persona_id == version.persona_id,
                PersonaSourceMaterial.kind == "original_legend",
                PersonaSourceMaterial.id.in_({dto.source_id for dto, _ in candidates.values()}),
            )
        )
    }
    return {
        path: dto
        for path, (dto, source_hash) in candidates.items()
        if source_hashes.get(dto.source_id) == source_hash
    } or None


def _protected(
    db: Session, version: PersonaVersion, passport: Passport, paths: set[str]
) -> set[str]:
    versions = _version_lineage(db, version)
    changed_manually: set[str] = set()
    profile_paths: set[str] = set()
    for action, details in db.execute(
        select(AuditEvent.action, AuditEvent.details).where(
            AuditEvent.entity_type == "persona_version",
            AuditEvent.entity_id.in_(versions),
            AuditEvent.action.in_(PROFILE_CHANGE_ACTIONS),
        )
    ):
        if action == "persona.edit":
            changed_manually.update(details.get("changed", []))
        elif action == "persona.proposal_accept" and details.get("field_path"):
            changed_manually.add(details["field_path"])
        elif action == "persona.profile_apply":
            profile_paths.update(details.get("changed", []))
    for path in paths:
        value = _path_value(passport, path)
        if isinstance(value, str):
            if value and path not in profile_paths:
                changed_manually.add(path)
        elif value.value is not None and (value.source_kind == "editor" or value.editor_approved):
            # Applied managed values are eligible for another explicitly reviewed generation.
            if value.source_kind == "editor" or path not in profile_paths:
                changed_manually.add(path)
    return paths & changed_manually


def _editor_context(passport: Passport, paths: set[str]) -> dict[str, str | list[str] | int]:
    result: dict[str, str | list[str] | int] = {}
    remaining = 8000
    for path in sorted(paths | {"legend.full_name"}):
        value = _path_value(passport, path)
        raw = value if isinstance(value, str) else value.value
        if not raw or remaining <= 0:
            continue
        if isinstance(raw, int):
            result[path] = raw
        elif isinstance(raw, str):
            clipped_text = raw[: min(650, remaining)]
            result[path] = clipped_text
            remaining -= len(clipped_text)
        else:
            tags = []
            for item in raw[:10]:
                if remaining <= 0:
                    break
                clipped = item[: min(100, remaining)]
                tags.append(clipped)
                remaining -= len(clipped)
            result[path] = tags
    return result


def _target(
    db: Session, persona: Persona, version_id: UUID, expected_revision: int
) -> PersonaVersion:
    version = jobs.persona_draft(db, persona)
    if persona.status == "archived" or version.id != version_id:
        raise ApiError(409, "profile_draft_changed", "Выбранный черновик больше недоступен")
    if version.revision != expected_revision:
        raise ApiError(
            409,
            "revision_conflict",
            "Черновик изменился",
            {
                "current_revision": version.revision,
            },
        )
    return version


def _refinement(
    db: Session, version: PersonaVersion, passport: Passport, report_id: UUID
) -> dict[str, object]:
    report = db.get(ValidationRun, report_id)
    if (
        report is None
        or report.persona_id != version.persona_id
        or report.version_id != version.id
        or report.status != "done"
        or report.content_hash != version.content_hash
    ):
        raise ApiError(409, "run_outdated", "Нужна актуальная проверка этого черновика.")
    issues = db.scalars(
        select(ValidationIssue)
        .where(ValidationIssue.run_id == report.id, ValidationIssue.severity != "info")
        .order_by(ValidationIssue.position)
    ).all()
    if not issues:
        raise ApiError(409, "no_findings", "В проверке нет замечаний для доработки.")
    values: dict[str, object] = {}
    for path in sorted(
        profile.section_paths(tuple(FIELD_TYPES)) | EXTRA_PATHS | {"legend.full_name"}
    ):
        item = _path_value(passport, path)
        if isinstance(item, str):
            if item:
                values[path] = item
        elif item.value is not None:
            values[path] = item.model_dump(mode="json", exclude={"dependencies"})
    return {
        "report_id": str(report_id),
        "current_passport": values,
        "issues": [
            dict(
                kind=i.kind,
                severity=i.severity,
                title=i.title,
                explanation=i.explanation,
                suggestion=i.suggestion,
                paths=i.field_paths,
            )
            for i in issues
        ],
    }


def start(
    db: Session,
    p: Principal,
    request: Request,
    persona_id: UUID,
    version_id: UUID,
    expected_revision: int,
    sections: list[str] | None,
    skill_draft_revision: int | None,
    mode: Mode | None = None,
    validation_id: UUID | None = None,
) -> SkillRun:
    from app.services import skills

    p.require(Perm.PERSONA_EDIT)
    persona = visible_persona(db, p, persona_id)
    if (mode == "refine") != (validation_id is not None) or (
        mode == "refine" and skill_draft_revision is not None
    ):
        raise ApiError(
            422, "invalid_refinement", "Для доработки нужны отчёт и опубликованный навык."
        )
    if mode is not None and sections is not None and set(sections) != set(FIELD_TYPES):
        raise ApiError(422, "profile_sections_invalid", "Для режима v2 нужны все разделы")
    chosen = set(FIELD_TYPES if sections is None else sections)
    if (
        not chosen
        or not chosen <= FIELD_TYPES.keys()
        or (sections is not None and len(chosen) != len(sections))
    ):
        raise ApiError(422, "profile_sections_invalid", "Выберите уникальные разделы паспорта")
    selected = tuple(section for section in FIELD_TYPES if section in chosen)
    intent = jobs.request_intent(
        request,
        p,
        {
            "version_id": str(version_id),
            "expected_revision": expected_revision,
            "sections": selected,
            "skill_draft_revision": skill_draft_revision,
            **({"mode": mode} if mode else {}),
            **({"validation_id": str(validation_id)} if validation_id else {}),
        },
        required=True,
    )
    assert intent is not None
    existing = queue.lookup_intent(db, intent)
    if existing is not None:
        job = db.get(BackgroundJob, existing.operation_id) if existing.operation_id else None
        if job is None or job.kind != skills.KIND:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        return visible_run(db, p, persona_id, job.domain_id)

    version = _target(db, persona, version_id, expected_revision)
    legend = db.scalar(
        select(PersonaSourceMaterial)
        .where(
            PersonaSourceMaterial.persona_id == persona_id,
            PersonaSourceMaterial.kind == "original_legend",
        )
        .order_by(PersonaSourceMaterial.created_at, PersonaSourceMaterial.id)
        .limit(1)
    )
    if legend is None:
        raise ApiError(
            409, "original_legend_required", "Для подготовки профиля нужна исходная легенда"
        )
    snapshot = skills.snapshot_for(db, profile.SLUG, skill_draft_revision)
    try:
        profile.validate_source(snapshot.definition, source_id=legend.id, source=legend.content)
    except ValueError as exc:
        raise ApiError(422, "skill_input_invalid", "Легенда превышает ограничения навыка") from exc

    passport = Passport.model_validate(version.passport)
    paths = profile.section_paths(selected) | (EXTRA_PATHS if mode else set())
    protected = (
        _protected(
            db,
            version,
            passport,
            profile.section_paths(tuple(FIELD_TYPES)) | (EXTRA_PATHS if mode else set()),
        )
        if mode not in ("rebuild", "refine")
        else set()
    )
    data = ProfileInput(
        persona_id=persona.id,
        version_id=version.id,
        base_revision=version.revision,
        source_id=legend.id,
        source_hash=profile.source_hash(legend.content),
        sections=selected,
        baseline={path: _path_digest(passport, path) for path in sorted(paths)},
        protected_paths=tuple(sorted(paths & protected)),
        editor_context=_editor_context(passport, protected)
        if mode not in ("rebuild", "refine")
        else {},
        refinement=_refinement(db, version, passport, validation_id) if validation_id else None,
        rules_version=rules_version_for(mode),
        mode=mode,
    )
    fingerprint, run_id = _fingerprint(snapshot, data), uuid4()

    def create_domain() -> UUID:
        db.add(
            SkillRun(
                id=run_id,
                slug=profile.SLUG,
                title=persona.display_name,
                material_ids=[],
                snapshot=snapshot.model_dump(mode="json"),
                profile_input=data.model_dump(mode="json", exclude_none=True),
                input_digest=fingerprint,
                started_by_id=p.user.id,
            )
        )
        audit.record(
            db,
            actor_id=p.user.id,
            action="skill.run_started",
            entity_type="skill_run",
            entity_id=run_id,
            request=request,
            details={
                "slug": profile.SLUG,
                "persona_id": str(persona_id),
                "version": snapshot.version,
                "sections": selected,
            },
        )
        db.flush()
        return run_id

    scope = f"{profile.SLUG}:{persona_id}"
    job = jobs.admit(
        db,
        queue.JobSpec(
            skills.KIND,
            run_id,
            f"{p.user.id}:{fingerprint}",
            scope,
            fingerprint,
            "manual",
            p.user.id,
            {"slug": profile.SLUG, "persona_id": str(persona_id)},
        ),
        intent,
        create_domain=create_domain,
    )
    result = visible_run(db, p, persona_id, job.domain_id)
    jobs.commit(db)
    return result


def lock_inputs(db: Session, run: SkillRun) -> None:
    data = context(run)
    db.execute(select(Persona.id).where(Persona.id == data.persona_id).with_for_update())
    db.execute(
        select(PersonaVersion.id).where(PersonaVersion.id == data.version_id).with_for_update()
    )


def checked_input(db: Session, run: SkillRun) -> tuple[registry.RunSnapshot, ProfileInput, str]:
    data = context(run)
    snapshot = registry.RunSnapshot.model_validate(run.snapshot)
    persona = db.get(Persona, data.persona_id, populate_existing=True)
    version = db.get(PersonaVersion, data.version_id, populate_existing=True)
    legend = db.get(PersonaSourceMaterial, data.source_id)
    if (
        persona is None
        or persona.status == "archived"
        or version is None
        or version.persona_id != persona.id
        or version.state != "draft"
        or legend is None
        or legend.persona_id != persona.id
        or legend.kind != "original_legend"
        or profile.source_hash(legend.content) != data.source_hash
        or (
            data.mode == "refine"
            and (not data.refinement or version.revision != data.base_revision)
        )
        or data.rules_version != rules_version_for(data.mode)
        or not llm_configured()
        or snapshot.model != model_for(profile.ROLE)
        or _fingerprint(snapshot, data) != run.input_digest
    ):
        raise ApiError(
            409, "content_changed", "Исходная легенда, черновик или настройки изменились"
        )
    return snapshot, data, legend.content


def _candidates(section: str, part: profile.Section) -> dict[str, profile.Evidence | str]:
    candidates: dict[str, profile.Evidence | str] = {
        f"{section}.{field}": value for field, value in part.fields.items()
    }
    if narrative := (part.narrative_hypothesis or "").strip():
        candidates[f"{section}.narrative"] = narrative
    return candidates


def apply(
    db: Session,
    p: Principal,
    request: Request,
    persona_id: UUID,
    run_id: UUID,
    expected_revision: int,
    sections: list[str] | None,
    selected_paths: list[str] | None = None,
) -> Review:
    p.require(Perm.PERSONA_EDIT)
    persona = visible_persona(db, p, persona_id)
    jobs.lock_persona(db, persona)
    run = visible_run(db, p, persona_id, run_id)
    if run.profile_review is not None:
        raise ApiError(409, "profile_already_applied", "Решение по этому запуску уже сохранено")
    data = context(run)
    snapshot = registry.RunSnapshot.model_validate(run.snapshot)
    if run.status != "done" or not run.result or snapshot.draft_revision is not None:
        raise ApiError(409, "profile_not_applicable", "Дождитесь результата опубликованного навыка")
    version = _target(db, persona, data.version_id, expected_revision)
    refine = data.mode == "refine"
    if refine and (version.revision != data.base_revision or not selected_paths):
        raise ApiError(
            409, "refine_selection_required", "Выберите изменения для исходной ревизии черновика."
        )
    if data.mode is not None and sections is not None:
        raise ApiError(422, "profile_paths_invalid", "Для режима v2 передайте paths")
    if data.mode is None and selected_paths is not None:
        raise ApiError(422, "profile_paths_invalid", "Выбор путей доступен для режима v2")
    selected = data.sections if sections is None else tuple(sections)
    if (
        not selected
        or len(set(selected)) != len(selected)
        or not set(selected) <= set(data.sections)
    ):
        raise ApiError(422, "profile_sections_invalid", "Выберите разделы из результата запуска")
    result = parse_result(run)
    assert result is not None
    legend = db.get(PersonaSourceMaterial, data.source_id)
    if (
        legend is None
        or legend.persona_id != persona.id
        or legend.kind != "original_legend"
        or profile.source_hash(legend.content) != data.source_hash
        or result.source_id != data.source_id
        or result.source_hash != data.source_hash
        or result.rules_version != data.rules_version
    ):
        raise ApiError(409, "profile_source_changed", "Основание результата не подтверждено")
    confirmed_paths = v2_adapter().verified_source_paths if data.mode else None
    verified = (
        confirmed_paths(result, source_id=legend.id, source=legend.content)
        if confirmed_paths
        else {
            path
            for section, part in result.sections.items()
            for path, suggestion in _candidates(section, part).items()
            if isinstance(suggestion, profile.Evidence)
            and suggestion.kind == "source"
            and profile._qualify_source(
                suggestion,
                profile._CLAUSE_END.split(legend.content.casefold()),
                legend.content,
            ).kind
            == "source"
        }
    )
    previous = Passport.model_validate(version.passport)
    passport = previous.model_copy(deep=True)
    rebuild = data.mode == "rebuild"
    # An explicit review establishes fictional details, never a new documentary source.
    # Preserve the acceptance contract of previews generated under older rules.
    authored = data.mode is not None and data.rules_version == "4"
    if rebuild:
        passport = empty_passport()
        passport.sections["legend"].fields["full_name"] = previous.sections["legend"].fields[
            "full_name"
        ]
    paths = profile.section_paths(selected) | (EXTRA_PATHS if data.mode else set())
    chosen = set(selected_paths) if selected_paths is not None else paths
    if (
        not chosen
        or not chosen <= paths
        or (selected_paths is not None and len(chosen) != len(selected_paths))
    ):
        raise ApiError(422, "profile_paths_invalid", "Выберите уникальные пути из результата")
    protected = (
        _protected(db, version, previous, paths) | set(data.protected_paths)
        if not (rebuild or refine)
        else set()
    )
    applied, skipped = [], {}
    provenance: dict[str, dict[str, str]] = {}
    portrait_provenance: list[dict[str, object]] = []
    for section in selected:
        for path, suggestion in _candidates(section, result.sections[section]).items():
            if path not in chosen:
                continue
            if path in protected:
                skipped[path] = "manual"
                continue
            if not rebuild and _path_digest(previous, path) != data.baseline[path]:
                skipped[path] = "changed"
                continue
            field = path.split(".", 1)[1]
            if isinstance(suggestion, str):
                narrative = suggestion if authored else "Гипотеза ИИ: " + suggestion
                if passport.sections[section].narrative == narrative:
                    continue
                passport.sections[section].narrative = narrative
            else:
                if suggestion.kind == "source" and path not in verified:
                    skipped[path] = "unverified_source"
                    continue
                if suggestion.kind == "unknown":
                    skipped[path] = "unknown"
                    continue
                existing = passport.sections[section].fields[field]
                if (
                    refine
                    and existing.source_kind == "original_legend"
                    and existing.value is not None
                ):
                    skipped[path] = "source"
                    continue
                if (
                    existing.source_kind == "original_legend"
                    and existing.value is not None
                    and suggestion.kind != "source"
                ):
                    skipped[path] = "source"
                    continue
                proposed = PassportField(
                    value=suggestion.value,
                    certainty="defined"
                    if authored or suggestion.kind == "source"
                    else "hypothesis",
                    source_kind="original_legend"
                    if suggestion.kind == "source"
                    else "ai_suggestion",
                    editor_approved=True,
                )
                if existing == proposed:
                    continue
                passport.sections[section].fields[field] = proposed
                if suggestion.kind == "source" and suggestion.quote:
                    provenance[path] = {
                        "run_id": str(run_id),
                        "source_id": str(data.source_id),
                        "source_hash": data.source_hash,
                        "quote": suggestion.quote,
                        "accepted_value_hash": _path_digest(passport, path),
                    }
            applied.append(path)

    if data.mode is not None:
        if passport.schema_version == 1:
            passport.schema_version = 2
            passport.portrait = Portrait()
            passport.traits = {key: Trait() for key in TRAIT_KEYS}

        assert passport.traits is not None and passport.portrait is not None
        actual = set()
        for path in verified & profile.section_paths(selected):
            section, key = path.split(".", 1)
            evidence = result.sections[section].fields.get(key)
            saved_field = passport.sections[section].fields.get(key)
            if (
                evidence is not None
                and saved_field is not None
                and saved_field.value == evidence.value
                and saved_field.certainty == "defined"
            ):
                actual.add(path)
        # Re-evaluate dependencies against values this operation actually retained or applied.
        retained = actual | set(applied)
        for path in protected:
            value = _path_value(passport, path)
            retained_value = value if isinstance(value, str) else value.value
            if retained_value is not None and retained_value != "":
                retained.add(path)
        adapter = v2_adapter()
        extended = adapter.ProfileResultV2.model_validate(result)
        extras = extended.model_dump()
        for key in TRAIT_KEYS:
            path = f"traits.{key}"
            if path not in chosen:
                continue
            if path in protected or (
                not rebuild and _path_digest(previous, path) != data.baseline[path]
            ):
                skipped[path] = "manual" if path in protected else "changed"
                continue
            item = extras["traits"][key]
            if item["value"] is None:
                skipped[path] = "unknown"
                continue
            proposed_trait = Trait(
                value=item["value"],
                rationale=item["rationale"],
                certainty="defined" if authored else "hypothesis",
                editor_approved=True,
                source_kind="ai_suggestion",
                dependencies=[dep for dep in item["paths"] if dep in retained and dep != path],
            )
            if passport.traits[key] != proposed_trait:
                passport.traits[key] = proposed_trait
                applied.append(path)
        if "portrait" in chosen:
            if "portrait" in protected or (
                not rebuild and _path_digest(previous, "portrait") != data.baseline["portrait"]
            ):
                skipped["portrait"] = "manual" if "portrait" in protected else "changed"
            else:
                fragments = extended.portrait_fragments
                text_parts: list[str] = []
                blocks: list[PortraitBlock] = []
                end = 0
                for fragment in fragments:
                    text = fragment.text
                    if not text:
                        continue
                    if text_parts:
                        text_parts.append("\n")
                        end += 1
                    start, end = end, end + utf16_length(text)
                    trusted = fragment.kind == "source" and adapter.source_fragment_is_verified(
                        fragment,
                        source_id=legend.id,
                        source=legend.content,
                        result=result,
                        confirmed_paths=actual,
                    )
                    text_parts.append(text)
                    if trusted:
                        portrait_provenance.append(
                            {
                                "start": start,
                                "end": end,
                                "paths": fragment.paths,
                                "run_id": str(run_id),
                                "source_id": str(data.source_id),
                                "source_hash": data.source_hash,
                                "quote": text,
                            }
                        )
                    blocks.append(
                        PortraitBlock(
                            start=start,
                            end=end,
                            kind="source" if trusted else "hypothesis",
                            paths=[
                                path
                                for path in fragment.paths
                                if path != "portrait" and path in retained
                            ],
                        )
                    )
                portrait = Portrait(text="".join(text_parts), blocks=blocks)
                if portrait != passport.portrait:
                    passport.portrait = portrait
                    applied.append("portrait")
        passport = Passport.model_validate(passport.model_dump(mode="json"))
        if refine and not applied:
            raise ApiError(409, "no_profile_changes", "В выбранных полях нет применимых изменений.")
        if rebuild or refine:
            version = personas.replace_profile_draft(
                db, p, persona, version, passport, request, refine=refine
            )
    write_paths = sorted(
        set(applied)
        | ({"schema_version"} if previous.schema_version != passport.schema_version else set())
    )
    personas.save_draft_content(
        db,
        p,
        persona,
        version,
        passport,
        write_paths,
        request=request,
        audit_action="persona.profile_apply",
        audit_details={
            "profile_run_id": str(run_id),
            "provenance": provenance,
            **({"portrait_provenance": portrait_provenance} if "portrait" in applied else {}),
        },
    )
    review = Review(
        revision=version.revision,
        content_hash=version.content_hash,
        applied_paths=sorted(applied),
        skipped_paths=skipped,
        applied_version_id=version.id if data.mode else None,
        applied_revision=version.revision if data.mode else None,
    )
    run.profile_review = review.model_dump(mode="json")
    audit.record(
        db,
        actor_id=p.user.id,
        action="skill.profile_reviewed",
        entity_type="skill_run",
        entity_id=run.id,
        request=request,
        details=run.profile_review,
    )
    jobs.commit(db)
    return review
