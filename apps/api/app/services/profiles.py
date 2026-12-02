"""Studio integration for the managed persona-profile skill."""

import json
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, Field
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
)
from app.passport import FIELD_TYPES, Passport, PassportField
from app.rbac import Perm
from app.services import personas


class ProfileInput(BaseModel):
    persona_id: UUID
    version_id: UUID
    base_revision: int
    source_id: UUID
    source_hash: str
    sections: tuple[str, ...]
    baseline: dict[str, str]
    protected_paths: tuple[str, ...]
    editor_context: dict[str, str | list[str]]
    rules_version: str = Field(min_length=1)


class Review(BaseModel):
    revision: int
    content_hash: str
    applied_paths: list[str]
    skipped_paths: dict[str, str]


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
        [snapshot.model_dump(mode="json"), data.model_dump(mode="json"), provider_id()]
    )


def _path_value(passport: Passport, path: str) -> PassportField | str:
    section, key = path.split(".", 1)
    item = passport.sections[section]
    return item.narrative if key == "narrative" else item.fields[key]


def _path_digest(passport: Passport, path: str) -> str:
    value = _path_value(passport, path)
    return jobs.digest(value if isinstance(value, str) else value.model_dump(mode="json"))


def _protected(
    db: Session, version: PersonaVersion, passport: Passport, paths: set[str]
) -> set[str]:
    versions = {str(version.id)}
    parent = version.based_on_version_id
    while parent is not None and str(parent) not in versions:
        versions.add(str(parent))
        ancestor = db.get(PersonaVersion, parent)
        parent = ancestor.based_on_version_id if ancestor else None
    changed_manually: set[str] = set()
    profile_paths: set[str] = set()
    for action, details in db.execute(
        select(AuditEvent.action, AuditEvent.details).where(
            AuditEvent.entity_type == "persona_version",
            AuditEvent.entity_id.in_(versions),
            AuditEvent.action.in_(
                ("persona.edit", "persona.proposal_accept", "persona.profile_apply")
            ),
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


def _editor_context(passport: Passport, paths: set[str]) -> dict[str, str | list[str]]:
    result: dict[str, str | list[str]] = {}
    remaining = 8000
    for path in sorted(paths | {"legend.full_name"}):
        value = _path_value(passport, path)
        raw = value if isinstance(value, str) else value.value
        if not raw or remaining <= 0:
            continue
        if isinstance(raw, str):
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


def start(
    db: Session,
    p: Principal,
    request: Request,
    persona_id: UUID,
    version_id: UUID,
    expected_revision: int,
    sections: list[str] | None,
    skill_draft_revision: int | None,
) -> SkillRun:
    from app.services import skills

    p.require(Perm.PERSONA_EDIT)
    persona = visible_persona(db, p, persona_id)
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
    paths = profile.section_paths(selected)
    protected = _protected(db, version, passport, profile.section_paths(tuple(FIELD_TYPES)))
    data = ProfileInput(
        persona_id=persona.id,
        version_id=version.id,
        base_revision=version.revision,
        source_id=legend.id,
        source_hash=profile.source_hash(legend.content),
        sections=selected,
        baseline={path: _path_digest(passport, path) for path in sorted(paths)},
        protected_paths=tuple(sorted(paths & protected)),
        editor_context=_editor_context(passport, protected),
        rules_version=profile.RULES_VERSION,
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
                profile_input=data.model_dump(mode="json"),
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
        or data.rules_version != profile.RULES_VERSION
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
    selected = data.sections if sections is None else tuple(sections)
    if (
        not selected
        or len(set(selected)) != len(selected)
        or not set(selected) <= set(data.sections)
    ):
        raise ApiError(422, "profile_sections_invalid", "Выберите разделы из результата запуска")
    result = profile.ProfileResult.model_validate_json(json.dumps(run.result))
    passport = Passport.model_validate(version.passport)
    paths = profile.section_paths(selected)
    protected = _protected(db, version, passport, paths) | set(data.protected_paths)
    applied, skipped = [], {}
    for section in selected:
        for path, suggestion in _candidates(section, result.sections[section]).items():
            if path not in paths or path in protected:
                skipped[path] = "manual"
                continue
            if _path_digest(passport, path) != data.baseline[path]:
                skipped[path] = "changed"
                continue
            field = path.split(".", 1)[1]
            if isinstance(suggestion, str):
                narrative = "Гипотеза ИИ: " + suggestion
                if passport.sections[section].narrative == narrative:
                    continue
                passport.sections[section].narrative = narrative
            else:
                if suggestion.kind == "unknown":
                    skipped[path] = "unknown"
                    continue
                existing = passport.sections[section].fields[field]
                if (
                    existing.source_kind == "original_legend"
                    and existing.value is not None
                    and suggestion.kind != "source"
                ):
                    skipped[path] = "source"
                    continue
                proposed = PassportField(
                    value=suggestion.value,
                    certainty="defined" if suggestion.kind == "source" else "hypothesis",
                    source_kind="original_legend"
                    if suggestion.kind == "source"
                    else "ai_suggestion",
                    editor_approved=True,
                )
                if existing == proposed:
                    continue
                passport.sections[section].fields[field] = proposed
            applied.append(path)

    personas.save_draft_content(
        db,
        p,
        persona,
        version,
        passport,
        sorted(applied),
        request=request,
        audit_action="persona.profile_apply",
        audit_details={"profile_run_id": str(run_id)},
    )
    review = Review(
        revision=version.revision,
        content_hash=version.content_hash,
        applied_paths=sorted(applied),
        skipped_paths=skipped,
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
    if applied:
        jobs.record_signal(db, version, p.user.id)
    jobs.commit(db)
    return review
