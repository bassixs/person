"""Persistence and queue admission for managed document-analysis skills."""

from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit, jobs
from app import job_queue as queue
from app.ai import persona_profile as profile
from app.ai import skill_registry as registry
from app.ai.client import llm_configured
from app.ai.paid_steps import (
    PaidStepStopped,
    background_execution,
    complete_background,
    fence_background,
)
from app.ai.report_rules import provider_id
from app.config import model_for
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError, not_found
from app.models import (
    BackgroundJob,
    KnowledgeItem,
    PaidAttempt,
    PaidStep,
    SkillConfig,
    SkillRun,
    SkillVersion,
)
from app.rbac import Perm
from app.services import profiles

KIND = "skill_card"


def entry(slug: str) -> registry.CatalogEntry:
    for item in registry.CATALOG:
        if item.slug == slug:
            return item
    raise not_found("Навык")


def require_material_skill(slug: str) -> None:
    if entry(slug).input_kind != "materials":
        raise ApiError(409, "persona_context_required", "Запустите навык в его рабочем сценарии")


def require_run_access(p: Principal, slug: str) -> None:
    if slug == profile.SLUG:
        p.require(Perm.PERSONA_EDIT)
        return
    p.require(Perm.TOPIC_EDIT)
    p.require(Perm.KNOWLEDGE_READ)


def state(
    db: Session, slug: str, *, lock: bool = False
) -> tuple[SkillConfig, registry.RegistryState]:
    entry(slug)
    stmt = select(SkillConfig).where(SkillConfig.slug == slug)
    row = db.scalar(stmt.with_for_update() if lock else stmt.with_for_update(read=True))
    assert row is not None, "Built-in skill must be seeded by the migration"
    versions = db.scalars(
        select(SkillVersion).where(SkillVersion.slug == slug).order_by(SkillVersion.ordinal)
    )
    return row, registry.RegistryState(
        draft=registry.Draft.model_validate(row.draft) if row.draft else None,
        published=tuple(
            registry.Published(
                label=version.label,
                source_revision=version.source_revision,
                definition=registry.SkillDefinition.model_validate(version.definition),
            )
            for version in versions
        ),
        active=row.active,
        previous=row.previous,
    )


def update(
    db: Session,
    p: Principal,
    request: Request,
    slug: str,
    action: str,
    *,
    definition: registry.SkillDefinition | None = None,
    expected_revision: int = 0,
    label: str = "",
    expected_active: str = "",
) -> registry.RegistryState:
    p.require(Perm.TOPIC_EDIT if action == "draft_saved" else Perm.TOPIC_APPROVE)
    if (
        slug == profile.SLUG
        and definition is not None
        and (
            definition.input_schema.min_materials != 1 or definition.output_schema.required_sections
        )
    ):
        raise ApiError(
            422,
            "skill_input_invalid",
            "Для профиля предусмотрена одна легенда и фиксированные разделы",
        )
    row, before = state(db, slug, lock=True)
    try:
        if action == "draft_saved":
            assert definition is not None
            after = before.save_draft(definition, expected_revision=expected_revision)
        elif action == "published":
            after = before.publish(expected_revision=expected_revision)
        elif action == "activated":
            after = before.activate(label, expected_active=expected_active)
        elif action == "rolled_back":
            after = before.rollback(expected_active=expected_active)
        else:
            raise ValueError("Неизвестное действие")
    except ValueError as exc:
        raise ApiError(409, "skill_version_conflict", str(exc)) from exc
    if after != before:
        if len(after.published) != len(before.published):
            version = after.published[-1]
            db.add(
                SkillVersion(
                    slug=slug,
                    label=version.label,
                    ordinal=len(after.published),
                    source_revision=version.source_revision,
                    definition=version.definition.model_dump(mode="json"),
                    published_by_id=p.user.id,
                )
            )
            db.flush()
        row.draft = after.draft.model_dump(mode="json") if after.draft else None
        row.active, row.previous = after.active, after.previous
        audit.record(
            db,
            actor_id=p.user.id,
            action=f"skill.{action}",
            entity_type="ai_skill",
            request=request,
            details={
                "slug": slug,
                "active": after.active,
                "previous": after.previous,
                "published": after.published[-1].label,
                "draft_revision": after.draft.revision if after.draft else None,
            },
        )
        db.commit()
    return after


def _load_data(
    db: Session, title: str, ids: list[UUID], *, lock: bool = False
) -> registry.PreviewInput:
    if len(set(ids)) != len(ids):
        raise ApiError(422, "skill_input_invalid", "Материалы не должны повторяться")
    stmt = (
        select(KnowledgeItem)
        .where(KnowledgeItem.id.in_(ids))
        .order_by(KnowledgeItem.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(read=True, of=KnowledgeItem)
    rows = {item.id: item for item in db.scalars(stmt)}
    if any(item_id not in rows or rows[item_id].archived_at is not None for item_id in ids):
        raise not_found("Материал")
    try:
        return registry.PreviewInput(
            title=title,
            materials=tuple(
                registry.Material(
                    id=item_id,
                    title=rows[item_id].title,
                    text=rows[item_id].text,
                )
                for item_id in ids
            ),
        )
    except ValueError:
        raise ApiError(
            422, "skill_input_invalid", "Проверьте размер и извлечённый текст материалов"
        ) from None


def _fingerprint(snapshot: registry.RunSnapshot, data: registry.PreviewInput) -> str:
    return jobs.digest(
        [snapshot.model_dump(mode="json"), data.model_dump(mode="json"), provider_id()]
    )


def snapshot_for(db: Session, slug: str, expected_revision: int | None) -> registry.RunSnapshot:
    model = model_for(entry(slug).model_role)
    if not llm_configured() or not model or not model.strip() or len(model) > 128:
        raise ApiError(503, "llm_not_configured", "Модель навыка не настроена")
    _, current = state(db, slug)
    if expected_revision is not None:
        if current.draft is None or current.draft.revision != expected_revision:
            raise ApiError(409, "skill_version_conflict", "Черновик уже изменён")
        snapshot = registry.RunSnapshot.from_draft(current.draft, model)
    else:
        version = next(version for version in current.published if version.label == current.active)
        snapshot = registry.RunSnapshot.from_version(version, model)
    return snapshot


def start(
    db: Session,
    p: Principal,
    request: Request,
    slug: str,
    title: str,
    material_ids: list[UUID],
    *,
    expected_revision: int | None,
) -> SkillRun:
    require_material_skill(slug)
    require_run_access(p, slug)
    material_keys = [str(item) for item in material_ids]
    payload = {
        "title": title,
        "material_ids": material_keys,
        "expected_revision": expected_revision,
    }
    intent = jobs.request_intent(request, p, payload, required=True)
    assert intent is not None
    existing = queue.lookup_intent(db, intent)
    if existing is not None:
        job = db.get(BackgroundJob, existing.operation_id) if existing.operation_id else None
        if job is None or job.kind != KIND:
            raise ApiError(409, "idempotency_conflict", "Ключ связан с другой операцией")
        return visible_run(db, p, slug, job.domain_id)
    snapshot = snapshot_for(db, slug, expected_revision)
    data = _load_data(db, title, material_ids, lock=True)
    try:
        snapshot.definition.input_schema.validate_input(data)
    except ValueError as exc:
        raise ApiError(422, "skill_input_invalid", str(exc)) from exc
    fingerprint = _fingerprint(snapshot, data)
    scope = f"{slug}:{jobs.digest(sorted(material_keys))}"
    run_id = uuid4()

    def create_domain() -> UUID:
        db.add(
            SkillRun(
                id=run_id,
                slug=slug,
                title=title,
                material_ids=material_keys,
                snapshot=snapshot.model_dump(mode="json"),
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
                "slug": slug,
                "version": snapshot.version,
                "draft_revision": expected_revision,
            },
        )
        db.flush()
        return run_id

    job = jobs.admit(
        db,
        queue.JobSpec(
            KIND,
            run_id,
            f"{p.user.id}:{fingerprint}",
            scope,
            fingerprint,
            "manual",
            p.user.id,
            {"slug": slug},
        ),
        intent,
        create_domain=create_domain,
    )
    run = visible_run(db, p, slug, job.domain_id)
    jobs.commit(db)
    return run


def visible_run(db: Session, p: Principal, slug: str, run_id: UUID) -> SkillRun:
    p.require(Perm.TOPIC_READ_ALL)
    p.require(Perm.KNOWLEDGE_READ)
    require_material_skill(slug)
    run = db.get(SkillRun, run_id)
    if run is None or run.slug != slug or run.started_by_id != p.user.id:
        raise not_found("Запуск навыка")
    return run


def run_spend(
    db: Session, run_ids: list[UUID], *, operation_kind: str = KIND
) -> dict[UUID, tuple[Decimal, bool]]:
    """Read each actual attempt once. Reused artifacts have no new attempt."""
    spend = dict.fromkeys(run_ids, (Decimal(0), False))
    if not spend:
        return spend
    known_rub = PaidAttempt.amount.is_not(None) & (PaidAttempt.currency == "RUB")
    not_sent = (
        (PaidAttempt.state == "confirmed_error")
        & (PaidAttempt.evidence["error_code"].as_string() == "connection_not_established")
        & PaidAttempt.evidence["safe_to_retry"].as_boolean().is_(True)
    )
    unresolved = PaidAttempt.reconcile_required | (
        PaidAttempt.send_consumed_at.is_not(None) & ~known_rub & ~func.coalesce(not_sent, False)
    )
    rows = db.execute(
        select(
            BackgroundJob.domain_id,
            func.sum(PaidAttempt.amount).filter(known_rub),
            func.count().filter(unresolved),
        )
        .select_from(BackgroundJob)
        .join(PaidStep, PaidStep.operation_id == BackgroundJob.id)
        .join(PaidAttempt, PaidAttempt.step_id == PaidStep.id)
        .where(BackgroundJob.kind == operation_kind, BackgroundJob.domain_id.in_(run_ids))
        .group_by(BackgroundJob.domain_id)
    )
    for run_id, amount, count in rows:
        spend[run_id] = (amount or Decimal(0), count > 0)
    return spend


def history(db: Session, p: Principal, slug: str, *, limit: int, offset: int) -> list[SkillRun]:
    p.require(Perm.TOPIC_READ_ALL)
    p.require(Perm.KNOWLEDGE_READ)
    require_material_skill(slug)
    return list(
        db.scalars(
            select(SkillRun)
            .where(SkillRun.slug == slug, SkillRun.started_by_id == p.user.id)
            .order_by(SkillRun.created_at.desc(), SkillRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def _checked_input(
    db: Session, run: SkillRun
) -> tuple[registry.RunSnapshot, registry.PreviewInput]:
    snapshot = registry.RunSnapshot.model_validate(run.snapshot)
    data = _load_data(db, run.title, [UUID(item) for item in run.material_ids])
    if (
        not llm_configured()
        or snapshot.model != model_for(entry(run.slug).model_role)
        or _fingerprint(snapshot, data) != run.input_digest
    ):
        raise ApiError(409, "content_changed", "Материалы или настройки изменились")
    return snapshot, data


def inputs_match(db: Session, job: BackgroundJob, *, expected: str) -> bool:
    run = db.get(SkillRun, job.domain_id)
    # The commit fence may be checking this session's pending domain status.
    if run is None or run.input_digest != expected or run.slug != job.inputs.get("slug"):
        return False
    try:
        if run.slug == profile.SLUG:
            profiles.checked_input(db, run)
        else:
            _checked_input(db, run)
    except ApiError:
        return False
    return True


def lock_inputs(db: Session, job: BackgroundJob) -> None:
    run = db.get(SkillRun, job.domain_id)
    if run is not None and run.slug == profile.SLUG:
        profiles.lock_inputs(db, run)
    elif run is not None:
        db.execute(
            select(KnowledgeItem.id)
            .where(KnowledgeItem.id.in_([UUID(item) for item in run.material_ids]))
            .order_by(KnowledgeItem.id)
            .with_for_update(read=True, of=KnowledgeItem)
        )


def execute(run_id: UUID) -> None:
    execution = background_execution(KIND)
    assert execution is not None
    with session_factory()() as db:
        fence_background(db, execution, run_id)
        run = db.get(SkillRun, run_id)
        if run is None or run.status != "queued":
            return
        try:
            if run.slug == profile.SLUG:
                snapshot, profile_input, source = profiles.checked_input(db, run)
                material_input = None
            else:
                snapshot, material_input = _checked_input(db, run)
        except ApiError:
            raise PaidStepStopped("input_changed") from None
        run.status = "running"
        db.commit()
    result: profile.ProfileResult | registry.RunResult
    if material_input is None:
        options = {
            "run_id": run_id,
            "source_id": profile_input.source_id,
            "source": source,
            "sections": profile_input.sections,
        }
        if profile_input.mode is None:
            result = profile.run(
                snapshot,
                run_id=run_id,
                source_id=profile_input.source_id,
                source=source,
                sections=profile_input.sections,
                editor_context={
                    key: value
                    for key, value in profile_input.editor_context.items()
                    if not isinstance(value, int)
                },
            )
        else:
            result = profiles.v2_adapter().run(
                snapshot,
                **options,
                mode=profile_input.mode,
                protected_paths=profile_input.protected_paths,
                editor_context=profile_input.editor_context,
                **(
                    {"refinement": profile_input.refinement}
                    if profile_input.mode == "refine"
                    else {}
                ),
            )
    else:
        result = registry.run_snapshot(snapshot, material_input, run_id=run_id)
    with session_factory()() as db:
        fence_background(db, execution, run_id)
        run = db.get(SkillRun, run_id)
        assert run is not None
        if run.status != "running":
            return
        run.result = result.model_dump(mode="json")
        run.model = result.model
        run.status = "done"
        run.finished_at = queue.db_now(db)
        audit.record(
            db,
            actor_id=run.started_by_id,
            action="skill.run_done",
            entity_type="skill_run",
            entity_id=run.id,
            details={
                "version": snapshot.version,
                "model": result.model,
                "definition_digest": snapshot.definition.digest(),
            },
        )
        complete_background(db, execution)
