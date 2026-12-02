"""Мониторинг избранных тем (PROJECT_CONTEXT §10; D-24…D-28).

Конвейер: расписание → сбор из источников темы → устранение повторов → сравнение с утверждённым
досье (ИИ) → находки new / confirmation / conflict / new_question → очередь редактора и
уведомления. Мониторинг не меняет утверждённую версию: принятые находки попадают в черновик,
версию утверждает редактор. Критическое противоречие подтверждённому факту временно помечает
этот факт «спорным» (D-28) — тема остаётся активной.

Инварианты: выключен по умолчанию; недоступный источник — ошибка получения, а не «нет новостей»;
повтор того же содержимого не создаёт новых материалов и находок; бюджет на месяц.
"""

from __future__ import annotations

import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import UUID, uuid4

from fastapi import Request
from sqlalchemy import Numeric, String, cast, func, select
from sqlalchemy.orm import Session

from app import audit, jobs
from app import job_queue as queue
from app.ai import monitor_analyst as skill
from app.ai.client import SkillCall, llm_configured, run_skill
from app.config import model_for
from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError, not_found
from app.integrations.search import search_status
from app.knowledge.extract import Extracted, UnsupportedFormat, extract
from app.knowledge.fetch import FetchBlocked, FetchFailed, fetch
from app.models import (
    AiRun,
    BackgroundJob,
    KnowledgeItem,
    KnowledgeItemTopic,
    MonitorFinding,
    MonitorRun,
    Notification,
    PaidAttempt,
    PaidStep,
    QueueControl,
    QueueEpoch,
    Source,
    Topic,
    TopicClaimFlag,
    TopicMonitorSettings,
    TopicVersion,
    User,
    UserRole,
)
from app.queue_store import budget_terms, calendar_month
from app.services import knowledge as ksvc
from app.services import semantic
from app.services import topics as tsvc
from app.topic_dossier import Claim, ClaimSource, effective_status

log = logging.getLogger("lichnosti.monitoring")

INTERVALS = {"4h": timedelta(hours=4), "daily": timedelta(days=1), "weekly": timedelta(days=7)}
STUCK_AFTER = timedelta(minutes=30)


def _norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    s = re.sub(r"[«»\"„“”'`]", "", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------- настройки ----------


def settings_of(db: Session, topic_id: UUID) -> TopicMonitorSettings:
    s = db.get(TopicMonitorSettings, topic_id)
    return (
        s
        if s is not None
        else TopicMonitorSettings(
            topic_id=topic_id,
            enabled=False,
            frequency="daily",
            source_ids=[],
            keywords="",
            web_search=True,
            max_items_per_run=20,
            monthly_budget_rub=300.0,
        )
    )


def lock_configuration(db: Session, topic: Topic) -> None:
    # Topic -> settings -> dependent rows everywhere, including maintenance and recovery.
    jobs.lock_topic(db, topic)
    db.execute(
        select(TopicMonitorSettings.topic_id)
        .where(TopicMonitorSettings.topic_id == topic.id)
        .with_for_update()
    )
    st = db.get(TopicMonitorSettings, topic.id)
    if st is not None:
        db.refresh(st)


def update_settings(
    db: Session, p: Principal, topic: Topic, data: dict[str, Any], request: Request | None
) -> TopicMonitorSettings:
    lock_configuration(db, topic)
    st = db.get(TopicMonitorSettings, topic.id)
    if st is None:
        st = settings_of(db, topic.id)
        db.add(st)
    was_enabled = st.enabled
    if "source_ids" in data and data["source_ids"] is not None:
        ids = list(dict.fromkeys(data["source_ids"]))
        found = {s.id for s in db.scalars(select(Source).where(Source.id.in_(ids))).all()}
        missing = [str(i) for i in ids if i not in found]
        if missing:
            raise ApiError(422, "source_not_found", "Источник не найден в реестре", missing)
        data["source_ids"] = [str(i) for i in ids]
    for k, v in data.items():
        if v is not None:
            setattr(st, k, v)
    if st.enabled:
        if topic.active_version_id is None:
            raise ApiError(
                409,
                "no_active_version",
                "Мониторинг сравнивает новости с утверждённым досье — сначала утвердите тему",
            )
        if topic.status in ("archived", "suspended"):
            raise ApiError(409, "topic_unavailable", "Тема в архиве или приостановлена")
        if not st.source_ids:
            raise ApiError(422, "no_sources", "Выберите хотя бы один источник из реестра")
        if not was_enabled or st.next_run_at is None:
            st.next_run_at = datetime.now(UTC)  # первый прогон — при ближайшей проверке расписания
    else:
        st.next_run_at = None
    st.updated_by_id = p.user.id
    st.updated_at = datetime.now(UTC)
    audit.record(
        db,
        actor_id=p.user.id,
        action="topic.monitoring_update",
        entity_type="topic",
        entity_id=topic.id,
        details={
            "enabled": st.enabled,
            "frequency": st.frequency,
            "sources": len(st.source_ids),
            "budget": st.monthly_budget_rub,
        },
        request=request,
    )
    return st


@dataclass(frozen=True)
class BudgetUsage:
    confirmed_rub: Decimal
    uncertain: bool
    reserved_rub: Decimal = Decimal(0)

    def block_reason(self, limit: float) -> str | None:
        if self.uncertain:
            return "Невозможно подтвердить доступный бюджет мониторинга: есть несверенный расход."
        if self.confirmed_rub + self.reserved_rub >= Decimal(str(limit)):
            return (
                f"Месячный бюджет мониторинга исчерпан: {self.confirmed_rub:.2f} из {limit:.2f} ₽"
            )
        return None


def budget_usage(
    db: Session,
    topic_id: UUID,
    *,
    now: datetime | None = None,
    own_reservation: UUID | None = None,
) -> BudgetUsage:
    return budget_usages(db, [topic_id], now=now, own_reservation=own_reservation)[topic_id]


def budget_usages(
    db: Session,
    topic_ids: list[UUID],
    *,
    now: datetime | None = None,
    own_reservation: UUID | None = None,
) -> dict[UUID, BudgetUsage]:
    if not topic_ids:
        return {}
    now = now or queue.db_now(db)
    start, end = calendar_month(now)
    accounted = (
        select(BackgroundJob.id)
        .where(
            BackgroundJob.kind == "monitor",
            BackgroundJob.scope_key == cast(MonitorRun.topic_id, String),
            BackgroundJob.domain_id == MonitorRun.id,
            BackgroundJob.admission != "inventory",
        )
        .exists()
    )
    legacy = {
        topic_id: amount
        for topic_id, amount in db.execute(
            select(MonitorRun.topic_id, func.sum(cast(MonitorRun.cost_rub, Numeric)))
            .where(
                MonitorRun.topic_id.in_(topic_ids),
                MonitorRun.created_at >= start,
                MonitorRun.created_at < end,
                ~accounted,
            )
            .group_by(MonitorRun.topic_id)
        )
    }
    period, pending, known, reserved, uncertain, hold = budget_terms(now)
    ledger = (
        select(
            BackgroundJob.scope_key,
            func.sum(PaidAttempt.amount).filter(period, known, ~reserved),
            func.sum(PaidAttempt.budget_upper_rub).filter(reserved),
            func.count().filter(uncertain),
        )
        .select_from(PaidAttempt)
        .join(PaidStep)
        .join(BackgroundJob)
        .where(
            BackgroundJob.kind == "monitor",
            BackgroundJob.scope_key.in_([str(topic_id) for topic_id in topic_ids]),
            period | pending | hold,
        )
        .group_by(BackgroundJob.scope_key)
    )
    if own_reservation is not None:
        # Only the unconsumed candidate itself is exempt; prior steps of this run count.
        ledger = ledger.where(PaidAttempt.id != own_reservation)
    usages = {
        topic_id: BudgetUsage(legacy.get(topic_id) or Decimal(0), False) for topic_id in topic_ids
    }
    for scope, paid, exposure, unresolved in db.execute(ledger):
        topic_id = UUID(scope)
        usages[topic_id] = BudgetUsage(
            usages[topic_id].confirmed_rub + (paid or Decimal(0)),
            unresolved > 0,
            exposure or Decimal(0),
        )
    return usages


def month_spend(db: Session, topic_id: UUID) -> float:
    """The existing numeric API field exposes the confirmed ruble subtotal."""
    return float(budget_usage(db, topic_id).confirmed_rub)


def paid_send_denial(
    db: Session,
    job: BackgroundJob,
    *,
    now: datetime | None = None,
    own_reservation: UUID | None = None,
    upper: Decimal,
) -> str | None:
    # The caller locks the topic/settings, run and scope before reading the budget.
    run = db.get(MonitorRun, job.domain_id)
    if run is None or str(run.topic_id) != job.scope_key:
        return "operation_changed"
    settings = db.get(TopicMonitorSettings, run.topic_id, populate_existing=True)
    if settings is None:
        return "ai_budget_not_configured"
    usage = budget_usage(db, run.topic_id, now=now, own_reservation=own_reservation)
    if usage.uncertain:
        return "ai_budget_uncertain"
    limit = Decimal(str(settings.monthly_budget_rub))
    if usage.confirmed_rub + usage.reserved_rub + upper > limit:
        return "ai_budget_exhausted"
    return None


def web_search_state(st: TopicMonitorSettings) -> str:
    """Провайдер веб-поиска владельцем не выбран и адаптера нет: даже при заданных переменных —
    честно «недоступен», без выдуманных результатов (§10.3)."""
    if not st.web_search:
        return "off"
    return "unavailable"


def search_provider_state() -> dict[str, Any]:
    return search_status()


# ---------- запуск ----------


def expire_stuck(db: Session, topic_id: UUID | None = None) -> None:
    limit = datetime.now(UTC) - STUCK_AFTER
    stmt = select(MonitorRun).where(
        MonitorRun.status.in_(("queued", "running")), MonitorRun.created_at < limit
    )
    if topic_id is not None:
        stmt = stmt.where(MonitorRun.topic_id == topic_id)
    for r in db.scalars(stmt).all():
        r.status = "failed"
        r.error = "Прогон прерван (сервер перезапускался)"
        r.finished_at = datetime.now(UTC)


def create_run(
    db: Session,
    topic: Topic,
    trigger: str,
    actor_id: UUID | None,
    *,
    budget: BudgetUsage | None = None,
) -> MonitorRun:
    # Ручной запуск и планировщик не могут одновременно создать два прогона темы.
    lock_configuration(db, topic)
    st = settings_of(db, topic.id)
    busy = db.scalar(
        select(MonitorRun).where(
            MonitorRun.topic_id == topic.id, MonitorRun.status.in_(("queued", "running"))
        )
    )
    if busy is not None:
        return busy
    run = MonitorRun(
        topic_id=topic.id,
        trigger=trigger,
        status="queued",
        version_id=topic.active_version_id,
        web_search=web_search_state(st),
        started_by_id=actor_id,
    )
    budget_error = (budget or budget_usage(db, topic.id)).block_reason(st.monthly_budget_rub)
    if budget_error is not None:
        run.status = "skipped"
        run.error = budget_error
        run.finished_at = datetime.now(UTC)
    db.add(run)
    db.flush()
    return run


def manual_guard(db: Session, topic: Topic) -> TopicMonitorSettings:
    lock_configuration(db, topic)
    if topic.status in ("archived", "suspended"):
        raise ApiError(409, "topic_unavailable", "Тема в архиве или приостановлена")
    if topic.active_version_id is None:
        raise ApiError(
            409,
            "no_active_version",
            "Сначала утвердите тему: мониторинг сравнивает с утверждённым досье",
        )
    st = settings_of(db, topic.id)
    if not st.source_ids:
        raise ApiError(422, "no_sources", "Выберите хотя бы один источник из реестра")
    return st


def start_manual(
    db: Session,
    p: Principal,
    topic: Topic,
    request: Request | None,
    *,
    budget: BudgetUsage | None = None,
) -> MonitorRun:
    manual_guard(db, topic)
    run = create_run(db, topic, "manual", p.user.id, budget=budget)
    audit.record(
        db,
        actor_id=p.user.id,
        action="topic.monitoring_run",
        entity_type="topic",
        entity_id=topic.id,
        details={"run_id": str(run.id), "status": run.status},
        request=request,
    )
    return run


def schedule(run: MonitorRun) -> None:
    if run.status == "queued":
        jobs.submit(execute, run.id)


def tick() -> int:
    """Read due IDs, then recheck each slot in Topic -> settings order."""
    legacy = jobs.legacy_test_inline()
    with session_factory()() as db:
        if not legacy and not queue.accepting(db):
            return 0
        now = queue.db_now(db)
        due = list(
            db.scalars(
                select(TopicMonitorSettings.topic_id)
                .where(
                    TopicMonitorSettings.enabled.is_(True),
                    TopicMonitorSettings.next_run_at <= now,
                )
                .order_by(TopicMonitorSettings.topic_id)
                .limit(100)
            )
        )
    started = 0
    for topic_id in due:
        with session_factory()() as db:
            topic = db.scalar(
                select(Topic)
                .where(Topic.id == topic_id)
                .with_for_update(skip_locked=True, of=Topic)
            )
            if topic is None:
                continue
            lock_configuration(db, topic)
            st = settings_of(db, topic.id)
            due_at = st.next_run_at
            if not st.enabled or due_at is None or due_at > now:
                continue
            st.next_run_at = now + INTERVALS[st.frequency]
            if topic.active_version_id is None or topic.status in ("archived", "suspended"):
                db.commit()
                continue
            if legacy:
                run = create_run(db, topic, "schedule", None)
                db.commit()
                schedule(run)
                started += run.status == "done" or run.status == "partial" or run.status == "queued"
                continue
            gate = db.get(QueueControl, 1)
            epoch = db.get(QueueEpoch, gate.epoch_id) if gate and gate.epoch_id else None
            if not queue.accepting(db):
                db.rollback()
                continue
            if epoch is None or due_at < epoch.opened_at:
                db.commit()
                continue
            try:
                with db.begin_nested():
                    queue.control(db)
                    queue.assert_scope_available(db, "monitor", str(topic.id))
                    busy = db.scalar(
                        select(MonitorRun)
                        .where(
                            MonitorRun.topic_id == topic_id,
                            MonitorRun.status.in_(("queued", "running")),
                        )
                        .limit(1)
                    )
                    if busy and jobs.latest_operation(db, "monitor", busy.id) is None:
                        raise ApiError(409, "operation_held", "Исторический прогон удержан")
                    budget = budget_usage(db, topic_id) if busy is None else None
                    if budget is not None and budget.block_reason(st.monthly_budget_rub):
                        create_run(db, topic, "schedule", None, budget=budget)
                    else:
                        inputs = jobs.monitor_inputs(db, topic)
                        key = str(topic.id)
                        jobs.admit(
                            db,
                            queue.JobSpec(
                                "monitor",
                                uuid4(),
                                key,
                                key,
                                jobs.digest(inputs),
                                "schedule",
                                inputs=inputs,
                                scheduled_for=due_at,
                            ),
                            create_domain=lambda topic=topic, budget=budget: create_run(
                                db, topic, "schedule", None, budget=budget
                            ).id,
                        )
                        started += 1
            except ApiError as exc:
                if exc.code not in (
                    "operation_held",
                    "payment_confirmation_required",
                    "queue_paused",
                ):
                    raise
            jobs.commit(db, deliver=False)
    return started


# ---------- сбор ----------


def _parse_feed(body: bytes) -> list[dict[str, str]] | None:
    """RSS/Atom → записи. None, если это не лента."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    tag = root.tag.split("}")[-1].lower()
    if tag not in ("rss", "feed", "rdf"):
        return None
    out = []
    for el in root.iter():
        name = el.tag.split("}")[-1].lower()
        if name not in ("item", "entry"):
            continue
        get = {c.tag.split("}")[-1].lower(): c for c in el}

        def txt(*names: str, get: dict[str, ET.Element] = get) -> str:
            # Пустой элемент без детей в ElementTree «ложный» — сравниваем с None явно.
            for n in names:
                node = get.get(n)
                if node is not None:
                    return node.text or ""
            return ""

        title = txt("title").strip()
        link = txt("link").strip()
        if not link and get.get("link") is not None:
            link = get["link"].attrib.get("href", "").strip()
        desc = re.sub(r"<[^>]+>", " ", txt("description", "summary", "content"))
        pub = ""
        for k in ("pubdate", "published", "updated", "date"):
            if get.get(k) is not None:
                pub = (get[k].text or "").strip()
                break
        if title or desc:
            out.append({"title": title, "link": link, "text": desc.strip(), "published": pub})
    return out


def _new_item(
    db: Session,
    run: MonitorRun,
    topic: Topic,
    source: Source,
    *,
    title: str,
    ex: Extracted,
    sha: str,
    url: str | None,
    raw: bytes | None,
) -> tuple[KnowledgeItem, bool]:
    existing = ksvc._duplicate(db, sha)
    if existing is not None:
        if db.get(KnowledgeItemTopic, (existing.id, topic.id)) is None:
            db.add(KnowledgeItemTopic(item_id=existing.id, topic_id=topic.id))
            db.flush()
        return existing, False
    file_id = None
    if raw is not None:
        from app.knowledge import storage

        file_id = storage.put(db, raw, ex.mime).id
    item = KnowledgeItem(
        title=(title or url or "Материал мониторинга").strip()[:500],
        kind="url" if url else "text",
        format=ex.kind,
        mime=ex.mime,
        sha256=sha,
        file_id=file_id,
        size_bytes=len(raw) if raw is not None else None,
        url=url,
        final_url=url,
        source_id=source.id,
        text=ex.text,
        text_chars=len(ex.text),
        extraction_status=ex.status,
        extraction_note=ex.note,
        pages_total=ex.pages_total,
        pages_with_text=ex.pages_with_text,
        layer="topic",
        created_by_id=run.started_by_id,
    )
    item.topic_links = [KnowledgeItemTopic(topic_id=topic.id)]
    if jobs.legacy_test_inline():
        semantic.mark_pending(item)
    db.add(item)
    db.flush()
    return item, True


def _collect_source(
    db: Session,
    run: MonitorRun,
    topic: Topic,
    source: Source,
    limit: int,
    analyzed_ids: set[UUID],
) -> tuple[list[KnowledgeItem], int, dict[str, Any]]:
    entry: dict[str, Any] = {"source_id": str(source.id), "name": source.name}
    if not source.url:
        entry.update(ok=False, error="У источника нет ссылки")
        return [], 0, entry
    execution = queue.current_execution.get()
    if execution is not None:
        db.commit()  # Release read locks before HTTP.
    try:
        res = fetch(source.url)
    except (FetchBlocked, FetchFailed) as e:
        if execution is not None:
            jobs.fence(db, execution)
        ksvc._log_fetch(db, None, source, "monitor", ok=False, error=str(e))
        entry.update(ok=False, error=str(e), retryable=isinstance(e, FetchFailed))
        return [], 0, entry
    if execution is not None:
        jobs.fence(db, execution)
    new: list[KnowledgeItem] = []
    dup = 0
    added = 0
    feed = _parse_feed(res.body) if res.body.lstrip()[:1] == b"<" else None
    if feed is not None:
        # Lock candidate hashes in the same order across topics, then keep feed order.
        candidates = []
        for rec in feed:
            link = urljoin(res.final_url, rec["link"]) if rec["link"] else None
            if link and urlsplit(link).scheme.lower() not in ("http", "https"):
                link = None
            text = "\n".join(x for x in (rec["title"], rec["text"]) if x)
            sha = hashlib.sha256(((link or "") + "\n" + text).encode("utf-8")).hexdigest()
            candidates.append((rec["title"], link, text, sha))
        ksvc.lock_content(db, {sha for _, _, _, sha in candidates})
        # Старые записи в начале ленты не должны скрывать новые за лимитом.
        for title, link, text, sha in candidates:
            if len(new) >= limit:
                break
            ex = Extracted("txt", "text/plain", text[:200_000], "ok", "Запись ленты (RSS/Atom)")
            it, created = _new_item(
                db,
                run,
                topic,
                source,
                title=title,
                ex=ex,
                sha=sha,
                url=link,
                raw=None,
            )
            if not created:
                dup += 1
            added += int(created)
            if it.id not in analyzed_ids and all(x.id != it.id for x in new):
                new.append(it)
    else:
        sha = hashlib.sha256(res.body).hexdigest()
        try:
            ex = extract(res.body, res.final_url.rsplit("/", 1)[-1] or "page", res.content_type)
        except UnsupportedFormat as e:
            ksvc._log_fetch(
                db,
                None,
                source,
                "monitor",
                ok=False,
                status=res.status,
                final_url=res.final_url,
                error=str(e),
            )
            entry.update(ok=False, error=str(e))
            return [], 0, entry
        it, created = _new_item(
            db,
            run,
            topic,
            source,
            title=ex.title or source.name,
            ex=ex,
            sha=sha,
            url=res.final_url,
            raw=res.body,
        )
        if not created:
            dup += 1
        added += int(created)
        if it.id not in analyzed_ids:
            new.append(it)
    ksvc._log_fetch(
        db,
        None,
        source,
        "monitor",
        ok=True,
        status=res.status,
        final_url=res.final_url,
        size=len(res.body),
        duration_ms=res.duration_ms,
        item_id=new[0].id if new else None,
    )
    entry.update(
        ok=True,
        http_status=res.status,
        items_new=added,
        items_duplicate=dup,
        item_ids=[str(it.id) for it in new],
        feed=feed is not None,
    )
    return new, dup, entry


# ---------- анализ ----------


def _fingerprint(topic_id: UUID, kind: str, claim_id: UUID | None, text: str) -> str:
    key = f"{topic_id}|{kind}|{claim_id or ''}|{_norm(text)}"
    return hashlib.sha256(key.encode()).hexdigest()


def _analyze(
    db: Session, run: MonitorRun, topic: Topic, active: TopicVersion, items: list[KnowledgeItem]
) -> tuple[list[MonitorFinding], int]:
    d = tsvc.dossier_of(active)
    flags = tsvc.current_flags(db, topic.id)
    claim_refs = {f"C{n}": c for n, c in enumerate(d.claims, start=1)}
    claims = [
        {
            "ref": ref,
            "text": c.text,
            "status": effective_status(
                c, date.today(), flags[c.id].flag if c.id in flags else None
            ),
        }
        for ref, c in claim_refs.items()
    ]
    share = max(skill.MATERIALS_BUDGET // max(len(items), 1), 1)
    mat_refs = {f"M{n}": it for n, it in enumerate(items, start=1)}
    mats = [
        {"ref": ref, "title": it.title, "url": it.url, "text": (it.text or "")[:share]}
        for ref, it in mat_refs.items()
    ]
    keywords = settings_of(db, topic.id).keywords
    if queue.current_execution.get() is not None:
        db.commit()  # The paid adapter owns the SQL/HTTP boundary.
    result, model = run_skill(
        SkillCall(
            skill=skill.SKILL,
            version=skill.VERSION,
            system=skill.SYSTEM,
            user=skill.prompt(
                {
                    "title": topic.title,
                    "geography": topic.geography,
                    "summary": d.summary,
                    "keywords": keywords,
                },
                claims,
                d.residents_questions,
                mats,
            ),
            actor_id=run.started_by_id,
            entity_type="monitor_run",
            entity_id=str(run.id),
            model=model_for("check"),
        ),
        skill.AnalysisOut,
    )
    run.model = model
    existing = set(
        db.scalars(
            select(MonitorFinding.fingerprint).where(MonitorFinding.topic_id == topic.id)
        ).all()
    )
    out: list[MonitorFinding] = []
    dup = 0
    for f in result.findings:
        claim = claim_refs.get((f.claim or "").strip().upper())
        if f.kind in ("confirmation", "conflict") and claim is None:
            continue  # без привязки к утверждению такая находка бессмысленна
        item = mat_refs.get((f.material or "").strip().upper())
        quote = f.quote.strip()
        found = bool(item and quote and _norm(quote) in _norm(item.text or ""))
        fp = _fingerprint(topic.id, f.kind, claim.id if claim else None, f.text)
        if fp in existing:
            dup += 1
            continue
        existing.add(fp)
        severity = f.severity
        if severity == "critical" and (f.kind != "conflict" or not found):
            severity = "important"  # «критично» — только противоречие с найденной цитатой
        out.append(
            MonitorFinding(
                run_id=run.id,
                topic_id=topic.id,
                kind=f.kind,
                circuit=f.circuit,
                severity=severity,
                text=f.text,
                rationale=f.rationale,
                claim_id=claim.id if claim else None,
                claim_text=claim.text if claim else None,
                knowledge_item_id=item.id if item else None,
                quote=quote or None,
                quote_found=found,
                fingerprint=fp,
            )
        )
    return out, dup


def _auto_flag(db: Session, topic: Topic, active: TopicVersion, f: MonitorFinding) -> bool:
    """Критическое противоречие подтверждённому факту → временная пометка «спорно» (D-28)."""
    if f.claim_id is None or topic.active_version_id != active.id:
        return False
    claim = next((c for c in tsvc.dossier_of(active).claims if c.id == f.claim_id), None)
    if claim is None or claim.status != "verified":
        return False
    if f.claim_id in tsvc.current_flags(db, topic.id):
        return False
    db.add(
        TopicClaimFlag(
            topic_id=topic.id,
            version_id=active.id,
            claim_id=f.claim_id,
            flag="disputed",
            reason=f"Мониторинг: {f.text}"[:2000],
            origin="monitoring",
            created_by_id=None,
        )
    )
    db.flush()
    topic.status = tsvc._rest_status(db, topic)
    audit.record(
        db,
        actor_id=None,
        action="topic.claim_flag",
        entity_type="topic_version",
        entity_id=active.id,
        entity_version=active.label,
        details={
            "claim_id": str(f.claim_id),
            "flag": "disputed",
            "origin": "monitoring",
            "reason": f.text[:300],
        },
    )
    return True


# ---------- уведомления ----------


def editors(db: Session) -> list[User]:
    return list(
        db.scalars(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .where(UserRole.role_code == "editor", User.is_active.is_(True))
        )
        .unique()
        .all()
    )


def notify(db: Session, users: list[User], **kw: Any) -> None:
    for u in users:
        db.add(Notification(user_id=u.id, **kw))


# ---------- выполнение прогона ----------


def _analyzed_items(db: Session, run: MonitorRun) -> set[UUID]:
    """Дедупликация анализа — по теме и версии досье, а не по всей базе знаний.

    Прогон без успешного ответа ИИ не считается обработкой материалов: следующий запуск
    повторит анализ. Список входных материалов сохраняется в журнале источника.
    """
    logs = db.scalars(
        select(MonitorRun.log).where(
            MonitorRun.topic_id == run.topic_id,
            MonitorRun.version_id == run.version_id,
            MonitorRun.status.in_(("done", "partial")),
            MonitorRun.model.is_not(None),
        )
    )
    return {
        UUID(item_id)
        for entries in logs
        for entry in entries
        for item_id in entry.get("item_ids", [])
    }


def execute(run_id: UUID) -> None:
    if queue.current_execution.get() is not None:
        _execute(run_id)
        return
    if not jobs.legacy_test_inline():
        return
    try:
        _execute(run_id)
    except Exception:  # noqa: BLE001 — фиксируем неожиданный сбой, не оставляем вечный running
        log.exception("Сбой мониторинга %s", run_id)
        with session_factory()() as db:
            run = db.scalar(select(MonitorRun).where(MonitorRun.id == run_id).with_for_update())
            if run is None or run.status not in ("queued", "running"):
                return
            run.status = "failed"
            run.error = (
                "Прогон завершился с ошибкой. Повторите запуск; подробности в журнале сервера."
            )
            run.finished_at = datetime.now(UTC)
            notify(
                db,
                editors(db),
                kind="monitor_error",
                severity="important",
                title="Ошибка мониторинга",
                body=run.error,
                link=f"/context/topics/{run.topic_id}?tab=monitoring",
                entity_type="monitor_run",
                entity_id=str(run.id),
            )
            db.commit()


def _execute(run_id: UUID) -> None:
    execution = queue.current_execution.get()
    with session_factory()() as db:
        identity = db.get(MonitorRun, run_id)
        if identity is None:
            return
        parent = db.get(Topic, identity.topic_id)
        assert parent is not None
        lock_configuration(db, parent)
        run = db.scalar(
            select(MonitorRun)
            .where(MonitorRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None or run.status != "queued":
            return
        if execution is not None:
            jobs.fence(db, execution)
        run.status = "running"
        db.commit()
        topic = db.get(Topic, run.topic_id)
        assert topic is not None
        st = settings_of(db, topic.id)
        active = db.get(TopicVersion, run.version_id) if run.version_id else None
        if topic.status in ("archived", "suspended") or active is None:
            run.status = "skipped"
            run.error = "Тема недоступна для мониторинга"
            run.finished_at = datetime.now(UTC)
            db.commit()
            return
        analyzed_ids = _analyzed_items(db, run)
        entries: list[dict[str, Any]] = list(run.log) if execution is not None else []
        previous_ids = list(
            dict.fromkeys(UUID(key) for entry in entries for key in entry.get("item_ids", []))
        )
        known = (
            {
                item.id: item
                for item in db.scalars(
                    select(KnowledgeItem).where(KnowledgeItem.id.in_(previous_ids))
                )
            }
            if previous_ids
            else {}
        )
        new_items = [known[key] for key in previous_ids if key in known and key not in analyzed_ids]
        analyzed_ids.update(item.id for item in new_items)
        collected = {entry.get("source_id") for entry in entries if entry.get("ok")}
        entries = [entry for entry in entries if entry.get("ok")]
        ids = [UUID(x) for x in st.source_ids]
        by_id = {s.id: s for s in db.scalars(select(Source).where(Source.id.in_(ids))).all()}
        sources = [by_id[i] for i in ids if i in by_id]
        run.sources_total = len(sources)
        for src in sources:
            if str(src.id) in collected:
                continue
            if src.status != "active":
                entries.append(
                    {
                        "source_id": str(src.id),
                        "name": src.name,
                        "ok": False,
                        "error": "Источник отключён в реестре",
                    }
                )
                continue
            items, dup, entry = _collect_source(
                db, run, topic, src, st.max_items_per_run - len(new_items), analyzed_ids
            )
            new_items += items
            analyzed_ids.update(it.id for it in items)
            run.items_duplicate += dup
            run.items_new += entry.get("items_new", 0)
            entries.append(entry)
            if execution is not None:
                for it in items:
                    jobs.record_index(db, it, run.started_by_id)
                run.log = list(entries)
                jobs.commit(db)
            if len(new_items) >= st.max_items_per_run:
                break
        run.sources_ok = sum(1 for e in entries if e.get("ok"))
        run.sources_failed = sum(1 for e in entries if not e.get("ok"))
        if run.web_search == "unavailable":
            entries.append(
                {
                    "name": "Веб-поиск",
                    "ok": False,
                    "error": "Дополнительный поиск недоступен: провайдер не подключён",
                }
            )
        analysis_error = None
        findings: list[MonitorFinding] = []
        # Материалы и трасса получения переживают сбой ИИ или перезапуск API.
        if execution is not None:
            jobs.fence(db, execution)
        run.log = entries
        db.commit()
        if execution is None:
            for it in new_items:
                semantic.schedule_index(it)
        elif execution.attempt < execution.max_attempts and any(
            e.get("retryable") for e in entries
        ):
            from app.ai.paid_steps import PaidStepStopped

            raise PaidStepStopped("retry_scheduled", retryable=True)
        if new_items and active is not None:
            if not llm_configured():
                analysis_error = "ИИ не подключён: материалы собраны, но не сравнены с досье"
            else:
                try:
                    findings, fdup = _analyze(db, run, topic, active, new_items)
                    run.findings_duplicate = fdup
                except ApiError as e:
                    analysis_error = f"Анализ не удался: {e.message}"
        lock_configuration(db, topic)
        if execution is not None:
            jobs.fence(db, execution)
        for f in findings:
            db.add(f)
        db.flush()
        flagged = 0
        if active is not None:
            for f in findings:
                if (
                    f.severity == "critical"
                    and f.kind == "conflict"
                    and _auto_flag(db, topic, active, f)
                ):
                    f.auto_flagged = True
                    flagged += 1
        run.findings_new = len(findings)
        run.log = entries
        cost = db.scalar(
            select(func.sum(AiRun.cost_rub)).where(
                AiRun.entity_type == "monitor_run", AiRun.entity_id == str(run.id)
            )
        )
        run.cost_rub = round(float(cost), 4) if cost is not None else None
        if not sources or run.sources_ok == 0:
            run.status = "failed"
            run.error = (
                "Ни один источник не ответил — это ошибка получения, а не отсутствие новостей"
            )
        elif run.sources_failed or analysis_error:
            run.status = "partial"
            run.error = analysis_error
        else:
            run.status = "done"
        run.finished_at = datetime.now(UTC)
        st_row = db.get(TopicMonitorSettings, topic.id)
        if st_row is not None:
            st_row.last_run_at = run.finished_at
        # Уведомления: критичное — сразу каждому редактору; остальное — сводкой за прогон.
        eds = editors(db)
        link = f"/context/topics/{topic.id}?tab=monitoring"
        for f in findings:
            if f.severity == "critical":
                notify(
                    db,
                    eds,
                    kind="monitor_conflict",
                    severity="critical",
                    title=f"Противоречие в теме «{topic.title}»",
                    body=f.text
                    + (" Утверждение временно помечено «спорно»." if f.auto_flagged else ""),
                    link=link,
                    entity_type="monitor_finding",
                    entity_id=str(f.id),
                )
        if findings or run.sources_failed or new_items:
            kinds = {
                k: sum(1 for f in findings if f.kind == k)
                for k in ("new", "conflict", "new_question", "confirmation")
            }
            body = (
                f"Новых материалов: {run.items_new}. Находок: {len(findings)} "
                f"(новое {kinds['new']}, противоречия {kinds['conflict']}, "
                f"вопросы {kinds['new_question']}, "
                f"подтверждения {kinds['confirmation']})."
            )
            if run.sources_failed:
                body += f" Ошибки источников: {run.sources_failed}."
            if analysis_error:
                body += f" {analysis_error}."
            notify(
                db,
                eds,
                kind="monitor_digest",
                severity="important" if any(f.severity != "normal" for f in findings) else "normal",
                title=f"Мониторинг: «{topic.title}»",
                body=body,
                link=link,
                entity_type="monitor_run",
                entity_id=str(run.id),
            )
        audit.record(
            db,
            actor_id=run.started_by_id,
            action="topic.monitoring_done",
            entity_type="topic",
            entity_id=topic.id,
            details={
                "run_id": str(run.id),
                "status": run.status,
                "items": len(new_items),
                "findings": len(findings),
                "flagged": flagged,
            },
        )
        if execution is not None:
            queue.finish(
                db,
                execution.id,
                execution.token,
                "failed" if run.status == "failed" else "done",
                "operation_failed" if run.status == "failed" else None,
            )
        db.commit()


# ---------- решения по находкам ----------


def decide(
    db: Session,
    p: Principal,
    finding: MonitorFinding,
    accept: bool,
    text: str | None,
    note: str | None,
    request: Request | None,
) -> MonitorFinding:
    if finding.status != "pending":
        raise ApiError(409, "already_decided", "По этой находке уже принято решение")
    topic = db.scalar(select(Topic).where(Topic.id == finding.topic_id).with_for_update(of=Topic))
    assert topic is not None
    now = datetime.now(UTC)
    if accept:
        if topic.status in ("archived", "suspended"):
            raise ApiError(409, "topic_unavailable", "Тема в архиве или приостановлена")
        draft = tsvc.current_draft(db, topic.id)
        if draft is None:
            if topic.active_version_id is None:
                raise ApiError(409, "no_version", "У темы нет версии для изменений")
            draft = tsvc.new_draft_from_active(db, p, topic, request)
        tsvc.lock_draft(db, draft)
        final_text = (text or finding.text).strip()[:2000]
        if len(final_text) < 3:
            raise ApiError(422, "invalid_text", "Текст находки должен содержать хотя бы 3 символа")
        d = tsvc.dossier_of(draft)
        if finding.kind in ("confirmation", "conflict"):
            current = next((c for c in d.claims if c.id == finding.claim_id), None)
            if current is None or current.text != finding.claim_text:
                raise ApiError(
                    409,
                    "finding_stale",
                    "Утверждение уже изменилось. Отклоните находку и запустите мониторинг заново.",
                )
        item = (
            db.get(KnowledgeItem, finding.knowledge_item_id) if finding.knowledge_item_id else None
        )
        src = (
            ClaimSource(
                title=item.title,
                url=item.final_url or item.url,
                quote=finding.quote[:4000] if finding.quote and finding.quote_found else None,
                knowledge_item_id=item.id,
            )
            if item is not None
            else None
        )
        if finding.kind == "new":
            d = d.model_copy(
                update={
                    "claims": [
                        *d.claims,
                        Claim(
                            text=final_text,
                            status="unverified",
                            origin="monitoring",
                            sources=[src] if src else [],
                            note="Из мониторинга. Проверьте перед подтверждением.",
                        ),
                    ]
                }
            )
        elif finding.kind == "confirmation":
            claims = []
            for c in d.claims:
                if c.id == finding.claim_id and src is not None:
                    c = c.model_copy(update={"sources": [*c.sources, src]})
                claims.append(c)
            d = d.model_copy(update={"claims": claims})
        elif finding.kind == "conflict":
            claims = []
            for c in d.claims:
                if c.id == finding.claim_id:
                    c = c.model_copy(
                        update={
                            "status": "disputed",
                            "note": (c.note + f"\nМониторинг: {final_text}").strip()[:2000],
                            "sources": [*c.sources, src] if src else c.sources,
                        }
                    )
                claims.append(c)
            d = d.model_copy(update={"claims": claims, "conflicts": [*d.conflicts, final_text]})
        else:  # new_question
            if not any(_norm(q) == _norm(final_text) for q in d.residents_questions):
                d = d.model_copy(
                    update={"residents_questions": [*d.residents_questions, final_text]}
                )
        tsvc.save_dossier(db, p, topic, draft, d, now=now)
        finding.status = "accepted"
        finding.applied_version_id = draft.id
        finding.decision_text = final_text if text else None
    else:
        finding.status = "rejected"
    finding.decision_note = (note or "").strip()[:2000] or None
    finding.decided_by_id = p.user.id
    finding.decided_at = now
    audit.record(
        db,
        actor_id=p.user.id,
        action="monitor.finding_accept" if accept else "monitor.finding_reject",
        entity_type="topic",
        entity_id=topic.id,
        details={"finding_id": str(finding.id), "kind": finding.kind, "note": note},
        request=request,
    )
    return finding


def get_finding(db: Session, finding_id: UUID) -> MonitorFinding:
    topic_id = db.scalar(select(MonitorFinding.topic_id).where(MonitorFinding.id == finding_id))
    if topic_id is not None:
        topic = db.get(Topic, topic_id)
        if topic is not None:
            lock_configuration(db, topic)
    f = db.scalar(
        select(MonitorFinding)
        .where(MonitorFinding.id == finding_id)
        .with_for_update(of=MonitorFinding)
    )
    if f is None:
        raise not_found("Находка")
    return f
