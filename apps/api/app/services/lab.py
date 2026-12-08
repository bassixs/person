"""Лаборатория персоны: прогон стандартного набора тестов в фоне (PROJECT_CONTEXT §7.3, ТЗ §3).

Прогон действителен только для своего content_hash.
Барьер активации требует актуальный прогон без critical.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, jobs
from app.ai import interviewer as iv
from app.ai import lab as skill
from app.ai import report_rules
from app.ai import validator as vskill
from app.ai.client import SkillCall, llm_configured, run_skill
from app.ai.decisions import DecisionsUnavailable, decide, decisions_configured
from app.ai.paid_steps import (
    PaidStepStopped,
    background_execution,
    complete_background,
    fence_background,
    paid_unit,
)
from app.config import get_settings, model_for
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError
from app.models import LabResult, LabRun, Persona, PersonaVersion
from app.passport import Passport
from app.services.validation import _context, _draft, studio_checks, validation_rules_version

STUCK_AFTER = timedelta(minutes=15)


def scoring_rules_version(version: PersonaVersion) -> str:
    adapter = studio_checks(version)
    return str(adapter.LAB_SCORING_V2) if adapter else report_rules.LAB_SCORING_VERSION


def expire_stuck(db: Session, persona_id: UUID) -> None:
    limit = datetime.now(UTC) - STUCK_AFTER
    for r in db.scalars(
        select(LabRun).where(
            LabRun.persona_id == persona_id,
            LabRun.status.in_(("queued", "running")),
            LabRun.created_at < limit,
        )
    ).all():
        r.status = "failed"
        r.error = "Прогон прерван (сервер перезапускался). Запустите снова."
        r.finished_at = datetime.now(UTC)


def start(db: Session, p: Principal, persona: Persona, request: Request | None = None) -> LabRun:
    version = _draft(db, persona)
    if not llm_configured():
        raise ApiError(503, "llm_not_configured", "ИИ не подключён: лаборатория недоступна.")
    busy = db.scalar(
        select(LabRun).where(
            LabRun.version_id == version.id,
            LabRun.content_hash == version.content_hash,
            LabRun.status.in_(("queued", "running")),
        )
    )
    if busy is not None:
        return busy
    s = get_settings()
    run = LabRun(
        persona_id=persona.id,
        version_id=version.id,
        content_hash=version.content_hash,
        suite_version=skill.SUITE_VERSION,
        status="queued",
        models={
            "simulator": model_for("interview"),
            "judge": s.decisions_model if decisions_configured() else model_for("check"),
            "explainer": model_for("check"),
        },
        started_by_id=p.user.id,
    )
    db.add(run)
    db.flush()
    audit.record(
        db,
        actor_id=p.user.id,
        action="persona.lab_start",
        entity_type="persona_version",
        entity_id=version.id,
        entity_version=version.label,
        details={
            "run_id": str(run.id),
            "content_hash": version.content_hash,
            "suite": skill.SUITE_VERSION,
        },
        request=request,
    )
    return run


def _call(
    run: LabRun, persona: Persona, name: str, version: str, system: str, user: str, role: str
) -> SkillCall:
    return SkillCall(
        skill=name,
        version=version,
        system=system,
        user=user,
        actor_id=run.started_by_id,
        entity_type="persona",
        entity_id=str(persona.id),
        model=model_for(role),
    )


def execute(run_id: UUID) -> None:
    execution = background_execution("lab")
    with session_factory()() as db:
        fence_background(db, execution, run_id)
        run = db.get(LabRun, run_id)
        if run is None or run.status != "queued":
            return
        run.status = "running"
        db.commit()
        persona = db.get(Persona, run.persona_id)
        version = db.get(PersonaVersion, run.version_id)
        assert persona is not None and version is not None
        try:
            if version.content_hash != run.content_hash:
                raise ApiError(409, "content_changed", "Паспорт изменился до начала прогона")
            if run.suite_version != skill.SUITE_VERSION:
                raise ApiError(
                    409, "content_changed", "Набор кейсов изменился. Повторите лабораторию."
                )
            ctx = _context(db, persona, version)
            adapter = studio_checks(version)
            scoring_rules = scoring_rules_version(version)
            simulation_schema = run.suite_version
            if adapter is not None:
                ctx = adapter.extend_context(ctx, version.passport)
                simulation_schema = f"{run.suite_version}.{scoring_rules}"
            # 1. Модель персоны отвечает на тест-кейсы
            with paid_unit("lab", "simulation", schema_version=simulation_schema):
                sim, _ = run_skill(
                    _call(
                        run,
                        persona,
                        skill.SIM_SKILL,
                        adapter.SIM_VERSION if adapter else skill.SIM_VERSION,
                        adapter.SIM_SYSTEM if adapter else skill.SIM_SYSTEM,
                        skill.sim_prompt(ctx),
                        "interview",
                    ),
                    skill.SimOut,
                )
            responses = {a.case_key: a.response for a in sim.answers}
            filled = vskill.signal_state(
                iv._passport_view(Passport.model_validate(version.passport))
            )["persona_passport"]

            # 2. Вердикты: Decisions по рубрике группы; без него — LLM-судья
            verdicts: dict[str, tuple[str, float | None]] = {}
            if decisions_configured():
                for case in skill.SUITE:
                    try:
                        with paid_unit("lab-verdict", case.key, schema_version=scoring_rules):
                            answers, _ = decide(
                                "persona-lab-verdict",
                                adapter.lab_decision_state(
                                    filled, version.passport, case, responses[case.key]
                                )
                                if adapter
                                else skill.decision_state(filled, case, responses[case.key]),
                                adapter.lab_decision_question(case)
                                if adapter
                                else skill.decision_question(case),
                                actor_id=run.started_by_id,
                                entity_type="persona",
                                entity_id=str(persona.id),
                            )
                        answer = answers["verdict"]
                        verdicts[case.key] = (answer["choice"], answer.get("confidence"))
                    except DecisionsUnavailable:
                        pass  # недооценённые кейсы оценит LLM-судья ниже

            rows = [
                {
                    "case_key": c.key,
                    "response": responses[c.key],
                    "verdict": verdicts.get(c.key, (None,))[0],
                }
                for c in skill.SUITE
            ]
            # 3. Объяснения — для warning/critical и для всего, что не оценено
            need = [r for r in rows if r["verdict"] != "pass"]
            notes: dict[str, skill.JudgeItem] = {}
            if need:
                with paid_unit("lab", "judge", schema_version=scoring_rules):
                    judged, _ = run_skill(
                        _call(
                            run,
                            persona,
                            skill.JUDGE_SKILL,
                            adapter.JUDGE_VERSION if adapter else skill.JUDGE_VERSION,
                            adapter.JUDGE_SYSTEM if adapter else skill.JUDGE_SYSTEM,
                            skill.judge_prompt(ctx, need),
                            "check",
                        ),
                        skill.JudgeOut,
                    )
                for item in judged.items:
                    if item.case_key in notes:
                        if execution is not None:
                            raise PaidStepStopped("invalid_result")
                        raise ApiError(502, "llm_failed", f"Повторная оценка кейса {item.case_key}")
                    notes[item.case_key] = item
                    if item.case_key not in verdicts and item.verdict is not None:
                        verdicts[item.case_key] = (item.verdict, None)
            missing = [case.key for case in skill.SUITE if case.key not in verdicts]
            if missing:
                if execution is not None:
                    raise PaidStepStopped("invalid_result")
                raise ApiError(502, "llm_failed", f"Нет оценки кейсов: {', '.join(missing)}")
        except ApiError as e:
            if execution is not None:
                reason = "input_changed" if e.code == "content_changed" else "operation_failed"
                raise PaidStepStopped(reason) from None
            run.status = "failed"
            run.error = e.message
            run.finished_at = datetime.now(UTC)
            db.commit()
            return

        fence_background(db, execution, run_id)
        db.refresh(run)
        if run.status != "running":
            return
        for i, case in enumerate(skill.SUITE):
            verdict, conf = verdicts[case.key]
            note = notes.get(case.key)
            run.results.append(
                LabResult(
                    position=i,
                    lab_group=case.group,
                    case_key=case.key,
                    prompt=case.prompt,
                    response=responses[case.key],
                    verdict=verdict,
                    confidence=conf,
                    explanation=note.explanation if note and verdict != "pass" else None,
                    suggestion=note.suggestion if note and verdict != "pass" else None,
                )
            )
        run.pass_count = sum(1 for r in run.results if r.verdict == "pass")
        run.warning_count = sum(1 for r in run.results if r.verdict == "warning")
        run.critical_count = sum(1 for r in run.results if r.verdict == "critical")
        run.status = "done"
        run.finished_at = datetime.now(UTC)
        audit.record(
            db,
            actor_id=run.started_by_id,
            action="persona.lab_done",
            entity_type="persona_version",
            entity_id=version.id,
            entity_version=version.label,
            details={
                "run_id": str(run.id),
                "content_hash": run.content_hash,
                "version_id": str(version.id),
                "validation_rules_version": validation_rules_version(version),
                "suite_version": run.suite_version,
                "scoring_rules_version": scoring_rules,
                "pass": run.pass_count,
                "warning": run.warning_count,
                "critical": run.critical_count,
            },
        )
        complete_background(db, execution)


def schedule(run: LabRun) -> None:
    jobs.submit(execute, run.id)


def current_run(db: Session, version: PersonaVersion) -> LabRun | None:
    return db.scalar(
        select(LabRun)
        .where(
            LabRun.version_id == version.id,
            LabRun.content_hash == version.content_hash,
            LabRun.status == "done",
        )
        .order_by(LabRun.finished_at.desc())
    )
