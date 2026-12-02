"""Подсказки пустого поля без изменения паспорта до выбора редактора."""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.ai import field_suggester as skill
from app.ai.client import SkillCall, run_skill
from app.ai.interviewer import FIELD_PATHS, LOCKED_PATHS, ProposalOut, context_block
from app.deps import Principal
from app.errors import ApiError
from app.models import ChangeProposal, Persona, PersonaSourceMaterial, PersonaVersion
from app.passport import Passport, content_hash, merge_editor_update, schema_document
from app.services import proposals


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def suggest(
    db: Session,
    p: Principal,
    persona: Persona,
    version_id: UUID,
    expected_revision: int,
    field_path: str,
    incoming: Passport,
    request: Request | None,
    *,
    generate: bool = True,
) -> tuple[list[ChangeProposal], str, str]:
    if field_path not in FIELD_PATHS or field_path in LOCKED_PATHS:
        raise ApiError(422, "field_locked", "Это поле заполняется вручную")
    version = db.get(PersonaVersion, version_id)
    if version is None or version.persona_id != persona.id:
        raise ApiError(404, "not_found", "Версия паспорта не найдена")
    if persona.status == "archived" or version.state != "draft":
        raise ApiError(409, "not_draft", "Подсказки доступны только в редактируемом черновике")
    if version.revision != expected_revision:
        raise ApiError(409, "revision_conflict", "Паспорт изменился — обновите страницу")
    previous = Passport.model_validate(version.passport)
    context, _ = merge_editor_update(previous, incoming)
    if proposals.get_path(previous, field_path) or proposals.get_path(context, field_path):
        raise ApiError(409, "field_not_empty", "Подсказки предназначены для пустого поля")
    context_hash = content_hash(context)
    existing = db.scalars(
        select(ChangeProposal)
        .where(
            ChangeProposal.version_id == version.id,
            ChangeProposal.field_path == field_path,
            ChangeProposal.origin == "field",
            ChangeProposal.status == "pending",
        )
        .order_by(ChangeProposal.created_at)
    ).all()
    cached = [pr for pr in existing if pr.generator.get("context_hash") == context_hash]
    if cached or not generate:
        return cached[:3], "", context_hash

    legend = db.scalar(
        select(PersonaSourceMaterial.content).where(
            PersonaSourceMaterial.persona_id == persona.id,
            PersonaSourceMaterial.kind == "original_legend",
        )
    )
    sources: dict[str, str] = {"original_legend": legend} if legend else {}
    for section, data in context.sections.items():
        if data.narrative.strip():
            sources[f"{section}.narrative"] = data.narrative
        for key, field in data.fields.items():
            path = f"{section}.{key}"
            if field.value and path not in LOCKED_PATHS:
                sources[path] = (
                    "\n".join(field.value) if isinstance(field.value, list) else field.value
                )
    if not sources:
        return (
            [],
            "Добавьте исходную легенду или сведения о персоне: "
            "одного имени недостаточно для подсказки.",
            context_hash,
        )

    section_key, key = field_path.split(".", 1)
    meta = next(
        f
        for sec in schema_document()["sections"]
        if sec["key"] == section_key
        for f in sec["fields"]
        if f["key"] == key
    )
    result, model = run_skill(
        SkillCall(
            skill=skill.SKILL,
            version=skill.VERSION,
            system=skill.SYSTEM,
            user=skill.prompt(
                context_block(persona.display_name, context, legend),
                field_path,
                meta["label"],
                meta["type"],
                sources,
            ),
            actor_id=p.user.id,
            entity_type="persona",
            entity_id=str(persona.id),
        ),
        skill.Suggestions,
    )
    # Модель могла отвечать, пока другой редактор уже сохранил или активировал паспорт.
    proposals._lock_draft(db, version, expected_revision)
    if version.state != "draft":
        raise ApiError(409, "not_draft", "Версия больше не является черновиком")
    created: list[ChangeProposal] = []
    seen: set[str] = set()
    for option in result.options:
        basis = [
            b
            for b in option.basis
            if b.path in sources
            and len(_norm(b.quote)) >= 3
            and _norm(b.quote) in _norm(sources[b.path])
        ]
        if len(basis) != len(option.basis):
            continue  # выдуманная ссылка/цитата не считается опорой
        try:
            value = proposals._validate_value(field_path, option.value, "hypothesis")
        except ApiError:
            continue
        marker = _norm("\n".join(value) if isinstance(value, list) else value)
        if marker in seen:
            continue
        seen.add(marker)
        generator: dict[str, Any] = {
            "skill": skill.SKILL,
            "version": skill.VERSION,
            "model": model,
            "context_hash": context_hash,
            "basis": [b.model_dump() for b in basis],
        }
        created.extend(
            proposals.create_from_ai(
                db,
                p,
                persona,
                version,
                [
                    ProposalOut(
                        field_path=field_path,
                        value=value,
                        certainty="hypothesis",
                        rationale=option.rationale,
                        related_paths=[b.path for b in basis if b.path in FIELD_PATHS],
                    )
                ],
                origin="field",
                session_id=None,
                generator=generator,
            )
        )
    audit.record(
        db,
        actor_id=p.user.id,
        action="persona.field_suggestions",
        entity_type="persona_version",
        entity_id=version.id,
        entity_version=version.label,
        details={"field_path": field_path, "options": len(created), "model": model},
        request=request,
    )
    message = (
        ""
        if created
        else result.message
        if not result.options
        else "Не нашлось вариантов с проверяемой опорой на легенду и паспорт. "
        "Уточните сведения вручную."
    )
    return (
        created,
        message or ("Недостаточно данных для обоснованного варианта." if not created else ""),
        context_hash,
    )
