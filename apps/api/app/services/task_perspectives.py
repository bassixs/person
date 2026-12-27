"""Bind task-local persona selections to approved versions and factual evidence."""

from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import persona_analyst
from app.ai.skill_registry import PreviewInput, RunSnapshot
from app.deps import Principal
from app.errors import ApiError, not_found
from app.models import Persona, PersonaVersion
from app.passport import Passport, content_hash
from app.rbac import Perm
from app.services import skills, task_context

MAX_PERSONAS = 3


class PassportReference(BaseModel):
    persona_id: UUID
    version_id: UUID
    content_hash: str
    label: str
    name: str


class Plan(BaseModel):
    passports: list[PassportReference]
    skill: RunSnapshot | None


def require_access(p: Principal) -> None:
    if not (p.has(Perm.PERSONA_READ_ACTIVE) or p.has(Perm.PERSONA_READ_ALL)):
        p.require(Perm.PERSONA_READ_ACTIVE)


def _lens(passport: Passport) -> dict[str, Any]:
    """The approval boundary is the active version. Keep editorial metadata out of the model."""
    fields: dict[str, Any] = {}
    for section, content in passport.sections.items():
        for key, field in content.fields.items():
            path = f"{section}.{key}"
            if path in {
                "legend.full_name",
                "limits.provenance_notes",
                "limits.editor_restrictions",
            }:
                continue
            if field.value is not None:
                fields[path] = {"value": field.value, "certainty": field.certainty}
        if content.narrative:
            fields[f"{section}.narrative"] = {"value": content.narrative}
    if passport.portrait and passport.portrait.text:
        fields["portrait"] = {"value": passport.portrait.text}
    for key, trait in (passport.traits or {}).items():
        if trait.value is not None:
            fields[f"traits.{key}"] = {
                "value": trait.value,
                "certainty": trait.certainty,
                "rationale": trait.rationale,
            }
    lens: dict[str, Any] = {"characteristics": fields}
    restrictions = passport.sections["limits"].fields["editor_restrictions"].value
    if restrictions:
        lens["editor_restrictions"] = restrictions
    return lens


def read_passports(
    db: Session, ids: list[UUID], *, lock: bool = False
) -> tuple[list[PassportReference], list[dict[str, Any]]]:
    stmt = (
        select(Persona.id, PersonaVersion)
        .join(PersonaVersion, Persona.active_version_id == PersonaVersion.id)
        .where(
            Persona.id.in_(ids),
            Persona.status.not_in(("archived", "suspended")),
            PersonaVersion.persona_id == Persona.id,
            PersonaVersion.state == "active",
            PersonaVersion.approved_at.is_not(None),
        )
        .order_by(Persona.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(read=True, of=Persona)
    versions = dict(db.execute(stmt).tuples().all())
    if set(versions) != set(ids):
        raise not_found("Утверждённая аналитическая перспектива")
    references, lenses = [], []
    for index, persona_id in enumerate(ids, 1):
        version = versions[persona_id]
        passport = Passport.model_validate(version.passport)
        if content_hash(passport) != version.content_hash:
            raise ApiError(
                409, "persona_passport_changed", "Содержимое паспорта не соответствует версии"
            )
        name = passport.sections["legend"].fields["full_name"].value or "Аналитическая перспектива"
        references.append(
            PassportReference(
                persona_id=persona_id,
                version_id=version.id,
                content_hash=version.content_hash,
                label=version.label,
                name=str(name),
            )
        )
        lenses.append({"ref": f"P{index}", "persona_id": str(persona_id), **_lens(passport)})
    return references, lenses


def prepare(db: Session, p: Principal, ids: list[UUID], *, readable: bool) -> Plan:
    require_access(p)
    if len(ids) > MAX_PERSONAS or len(ids) != len(set(ids)):
        raise ApiError(422, "invalid_persona_selection", "Выберите до трёх разных перспектив")
    passports, _ = read_passports(db, ids, lock=True)
    snapshot = None
    if readable:
        try:
            snapshot = skills.snapshot_for(db, persona_analyst.SLUG, None)
        except ApiError as exc:
            if exc.code != "llm_not_configured":
                raise
    return Plan(passports=passports, skill=snapshot)


def evidence_for(
    preview: PreviewInput, context: task_context.ContextSnapshot
) -> list[tuple[persona_analyst.EvidenceRef, str]]:
    """Emit bounded source text and stable aliases; persona data never enters this list."""
    evidence: list[tuple[persona_analyst.EvidenceRef, str]] = []

    def add(kind: persona_analyst.EvidenceKind, text: str, object_id: str | None = None) -> None:
        evidence.append(
            (
                persona_analyst.EvidenceRef(
                    ref=f"E{len(evidence) + 1}",
                    kind=kind,
                    object_id=object_id,
                ),
                text,
            )
        )

    for material in preview.materials:
        add("material", f"{material.title}\n{material.text[:5000]}", str(material.id))
    for claim in context.confirmed[:8]:
        add("confirmed", claim.text[:1500], str(claim.claim_id))
    for claim in context.hypotheses[:4]:
        add("hypothesis", claim.text[:1500], str(claim.claim_id))
    for claim in context.contradictions[:4]:
        add("contradiction", claim.text[:1500], str(claim.claim_id))
    for item in context.knowledge[:5]:
        add("knowledge", f"{item.title}\n{item.excerpt[:1200]}", str(item.item_id))
    for index, text in enumerate(context.unknown[:4]):
        add("unknown", text[:1500], str(index))
    return evidence
