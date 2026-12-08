"""Барьер активации версии паспорта (D-13, D-14, PROJECT_CONTEXT §7.4).

Активация разрешена только если:
1. версия в состоянии draft и это актуальный черновик персоны;
2. заполнены обязательные данные (имя);
3. существует актуальный прогон ПОЛНОЙ проверки согласованности для текущего content_hash
   без critical-находок;
4. существует актуальный прогон лаборатории (6 групп) для текущего content_hash без critical.

Пункт 3 — финальная проверка (ValidationRun kind=final, модель LLM_MODEL_FINAL, E-028) именно для
текущего content_hash: любая правка после неё делает её неактуальной. «Светофор» Decisions на барьер
не влияет — это только подсказка. Пункт 4 — актуальный прогон лаборатории (LabRun) без critical.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import lab as lab_skill
from app.ai import report_rules
from app.config import model_for
from app.models import AuditEvent, LabRun, Persona, PersonaVersion, ValidationRun
from app.passport import Passport


@dataclass
class Blocker:
    code: str
    message: str


def _confirmed(
    db: Session, version: PersonaVersion, run: ValidationRun | LabRun, action: str, **rules: str
) -> bool:
    events = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.action == action,
            AuditEvent.entity_type == "persona_version",
            AuditEvent.entity_id == str(version.id),
            AuditEvent.details["run_id"].astext == str(run.id),
        )
        .limit(2)
    ).all()
    if len(events) != 1 or events[0].entity_version != version.label:
        return False
    from app.services.validation import validation_rules_version

    expected = {
        "version_id": str(version.id),
        "content_hash": version.content_hash,
        "validation_rules_version": validation_rules_version(version),
        **rules,
    }
    return all(events[0].details.get(key) == value for key, value in expected.items())


def activation_blockers(db: Session, persona: Persona, version: PersonaVersion) -> list[Blocker]:
    from app.services.lab import scoring_rules_version

    if persona.status == "archived":
        return [Blocker("persona_archived", "Личность в архиве: сначала верните её из архива")]
    blockers: list[Blocker] = []
    if version.state != "draft":
        blockers.append(Blocker("not_draft", "Активировать можно только черновик"))
    passport = Passport.model_validate(version.passport)
    name = passport.sections["legend"].fields["full_name"]
    if name.certainty == "unknown":
        blockers.append(Blocker("missing_required", "Не заполнено обязательное поле «Имя»"))
    final = db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.version_id == version.id,
            ValidationRun.kind == "final",
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )
    required_model = model_for("final")
    provider = report_rules.provider_id()
    if not required_model:
        blockers.append(
            Blocker(
                "validation_missing", "Финальная модель не настроена. Обратитесь к администратору."
            )
        )
    elif final is None or final.content_hash != version.content_hash or final.status != "done":
        blockers.append(
            Blocker(
                "validation_missing",
                "Нет завершённой проверки для текущего содержимого. Выполните финальную проверку.",
            )
        )
    elif final.critical_count:
        blockers.append(
            Blocker(
                "validation_critical",
                f"Финальная проверка нашла критические противоречия: {final.critical_count}. "
                "Исправьте их и запустите проверку снова",
            )
        )
    elif (
        final.model != required_model
        or not provider
        or not _confirmed(
            db,
            version,
            final,
            "persona.validation_done",
            kind="final",
            provider_id=provider,
            requested_model=required_model,
            actual_model=required_model,
        )
    ):
        blockers.append(
            Blocker(
                "validation_missing",
                "Нет актуального подтверждения модели и правил. Повторите финальную проверку.",
            )
        )
    lab = db.scalar(
        select(LabRun)
        .where(
            LabRun.version_id == version.id,
        )
        .order_by(LabRun.created_at.desc(), LabRun.id.desc())
        .limit(1)
    )
    if lab is None or lab.content_hash != version.content_hash or lab.status != "done":
        blockers.append(
            Blocker(
                "lab_missing",
                "Нет завершённой лаборатории для текущего содержимого. Выполните лабораторию.",
            )
        )
    elif lab.critical_count:
        blockers.append(
            Blocker(
                "lab_critical",
                f"Лаборатория нашла критические проблемы: {lab.critical_count}. "
                "Поправьте паспорт и прогоните лабораторию снова",
            )
        )
    elif lab.suite_version != lab_skill.SUITE_VERSION or not _confirmed(
        db,
        version,
        lab,
        "persona.lab_done",
        suite_version=lab_skill.SUITE_VERSION,
        scoring_rules_version=scoring_rules_version(version),
    ):
        blockers.append(
            Blocker(
                "lab_missing",
                "Нет актуального подтверждения кейсов и правил оценки. Повторите лабораторию.",
            )
        )
    return blockers
