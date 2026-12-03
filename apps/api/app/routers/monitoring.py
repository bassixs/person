"""Мониторинг (/monitoring, /topics/{id}/monitoring) и уведомления (/notifications)."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import jobs
from app.ai.client import llm_configured
from app.config import get_settings
from app.deps import DB, CurrentUser
from app.errors import not_found
from app.models import (
    BackgroundJob,
    MonitorFinding,
    MonitorRun,
    Notification,
    Source,
    Topic,
    TopicMonitorSettings,
)
from app.rbac import Perm
from app.schemas import OperationView, UserRef
from app.services import monitoring as svc
from app.services import topics as tsvc

router = APIRouter(tags=["monitoring"])


class SettingsOut(BaseModel):
    budget_limits_enabled: bool
    topic_id: UUID
    enabled: bool
    frequency: str
    source_ids: list[UUID]
    keywords: str
    web_search: bool
    max_items_per_run: int
    monthly_budget_rub: float
    month_spent_rub: float
    month_spend_uncertain: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    web_search_state: str
    llm_configured: bool


class SettingsIn(BaseModel):
    enabled: bool | None = None
    frequency: Literal["4h", "daily", "weekly"] | None = None
    source_ids: list[UUID] | None = Field(default=None, max_length=50)
    keywords: str | None = Field(default=None, max_length=1000)
    web_search: bool | None = None
    max_items_per_run: int | None = Field(default=None, ge=1, le=100)
    monthly_budget_rub: float | None = Field(default=None, ge=0, le=100_000)


class RunOut(BaseModel):
    operation: OperationView | None = None
    id: UUID
    topic_id: UUID
    trigger: str
    status: str
    sources_total: int
    sources_ok: int
    sources_failed: int
    items_new: int
    items_duplicate: int
    findings_new: int
    findings_duplicate: int
    web_search: str
    model: str | None
    cost_rub: float | None
    log: list[dict[str, Any]]
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class FindingOut(BaseModel):
    id: UUID
    run_id: UUID
    topic_id: UUID
    topic_title: str
    kind: str
    circuit: str
    severity: str
    text: str
    rationale: str
    claim_id: UUID | None
    claim_text: str | None
    knowledge_item_id: UUID | None
    material_title: str | None
    material_url: str | None
    quote: str | None
    quote_found: bool
    auto_flagged: bool
    status: str
    decision_text: str | None
    decision_note: str | None
    decided_by: UserRef | None
    decided_at: datetime | None
    created_at: datetime


class DecisionIn(BaseModel):
    text: str | None = Field(default=None, min_length=3, max_length=2000)
    note: str | None = Field(default=None, max_length=2000)


class OverviewTopic(BaseModel):
    topic_id: UUID
    title: str
    status: str
    frequency: str
    next_run_at: datetime | None
    last_run: RunOut | None
    pending_findings: int
    month_spent_rub: float
    month_spend_uncertain: bool
    monthly_budget_rub: float


class OverviewOut(BaseModel):
    budget_limits_enabled: bool
    llm_configured: bool
    search: dict[str, Any]
    topics: list[OverviewTopic]
    pending_findings: int


class NotificationOut(BaseModel):
    id: UUID
    kind: str
    severity: str
    title: str
    body: str
    link: str | None
    read_at: datetime | None
    created_at: datetime


def _settings_out(db: DB, topic_id: UUID) -> SettingsOut:
    st = svc.settings_of(db, topic_id)
    usage = svc.budget_usage(db, topic_id)
    return SettingsOut(
        budget_limits_enabled=get_settings().monitor_budget_limits_enabled,
        topic_id=topic_id,
        enabled=st.enabled,
        frequency=st.frequency,
        source_ids=[UUID(x) for x in st.source_ids],
        keywords=st.keywords,
        web_search=st.web_search,
        max_items_per_run=st.max_items_per_run,
        monthly_budget_rub=st.monthly_budget_rub,
        month_spent_rub=round(float(usage.confirmed_rub), 2),
        month_spend_uncertain=usage.uncertain,
        next_run_at=st.next_run_at,
        last_run_at=st.last_run_at,
        web_search_state=svc.web_search_state(st),
        llm_configured=llm_configured(),
    )


def _run_out(
    r: MonitorRun, p: CurrentUser, *, operations: dict[UUID, BackgroundJob] | None = None
) -> RunOut:
    return RunOut.model_validate(
        {
            **RunOut.model_validate(r, from_attributes=True).model_dump(),
            **jobs.project_run(r, p, operations=operations),
        }
    )


def _finding_out(db: DB, f: MonitorFinding) -> FindingOut:
    from app.models import KnowledgeItem

    t = db.get(Topic, f.topic_id)
    item = db.get(KnowledgeItem, f.knowledge_item_id) if f.knowledge_item_id else None
    u = f.decided_by
    return FindingOut(
        id=f.id,
        run_id=f.run_id,
        topic_id=f.topic_id,
        topic_title=t.title if t else "",
        kind=f.kind,
        circuit=f.circuit,
        severity=f.severity,
        text=f.text,
        rationale=f.rationale,
        claim_id=f.claim_id,
        claim_text=f.claim_text,
        knowledge_item_id=f.knowledge_item_id,
        material_title=item.title if item else None,
        material_url=(item.final_url or item.url) if item else None,
        quote=f.quote,
        quote_found=f.quote_found,
        auto_flagged=f.auto_flagged,
        status=f.status,
        decision_text=f.decision_text,
        decision_note=f.decision_note,
        decided_by=UserRef(id=u.id, display_name=u.display_name) if u else None,
        decided_at=f.decided_at,
        created_at=f.created_at,
    )


def _topic(db: DB, p: CurrentUser, topic_id: UUID) -> Topic:
    p.require(Perm.MONITOR_READ)
    p.require(Perm.TOPIC_READ_ALL)
    return tsvc.visible_topic(db, p, topic_id)


# ---------- настройки и прогоны темы ----------


@router.get("/topics/{topic_id}/monitoring", response_model=SettingsOut)
def get_settings_(topic_id: UUID, db: DB, p: CurrentUser) -> SettingsOut:
    topic = _topic(db, p, topic_id)
    return _settings_out(db, topic.id)


@router.put("/topics/{topic_id}/monitoring", response_model=SettingsOut)
def put_settings(
    topic_id: UUID, body: SettingsIn, request: Request, db: DB, p: CurrentUser
) -> SettingsOut:
    topic = _topic(db, p, topic_id)
    p.require(Perm.MONITOR_MANAGE)
    svc.update_settings(db, p, topic, body.model_dump(exclude_unset=True), request)
    db.commit()
    return _settings_out(db, topic.id)


@router.post("/topics/{topic_id}/monitoring/run", response_model=RunOut, status_code=202)
def run_now(
    topic_id: UUID,
    request: Request,
    db: DB,
    p: CurrentUser,
    _intent_key: UUID | None = Header(None, alias="Idempotency-Key"),
) -> RunOut:
    topic = _topic(db, p, topic_id)
    p.require(Perm.MONITOR_MANAGE)
    run = jobs.start(db, p, request, "monitor", topic)
    assert isinstance(run, MonitorRun)
    return _run_out(run, p)


@router.get("/topics/{topic_id}/monitoring/runs", response_model=list[RunOut])
def topic_runs(topic_id: UUID, db: DB, p: CurrentUser) -> list[RunOut]:
    topic = _topic(db, p, topic_id)
    rows = db.scalars(
        select(MonitorRun)
        .where(MonitorRun.topic_id == topic.id)
        .order_by(MonitorRun.created_at.desc())
        .limit(30)
    ).all()
    return [_run_out(r, p) for r in rows]


@router.get("/monitoring/runs/{run_id}", response_model=RunOut)
def get_run(run_id: UUID, db: DB, p: CurrentUser) -> RunOut:
    p.require(Perm.MONITOR_READ)
    r = db.get(MonitorRun, run_id)
    if r is None:
        raise not_found("Прогон мониторинга")
    return _run_out(r, p)


# ---------- очередь находок ----------


@router.get("/monitoring/findings", response_model=list[FindingOut])
def findings(
    db: DB,
    p: CurrentUser,
    topic_id: UUID | None = None,
    status: Literal["pending", "accepted", "rejected", "stale"] | None = "pending",
    limit: int = Query(default=100, ge=1, le=500),
) -> list[FindingOut]:
    p.require(Perm.MONITOR_READ)
    stmt = select(MonitorFinding)
    if topic_id:
        stmt = stmt.where(MonitorFinding.topic_id == topic_id)
    if status:
        stmt = stmt.where(MonitorFinding.status == status)
    sev = {"critical": 0, "important": 1, "normal": 2}
    rows = db.scalars(stmt.order_by(MonitorFinding.created_at.desc()).limit(limit)).all()
    rows = sorted(rows, key=lambda f: (sev.get(f.severity, 3), -f.created_at.timestamp()))
    return [_finding_out(db, f) for f in rows]


@router.post("/monitoring/findings/{finding_id}/accept", response_model=FindingOut)
def accept(
    finding_id: UUID, body: DecisionIn, request: Request, db: DB, p: CurrentUser
) -> FindingOut:
    p.require(Perm.MONITOR_MANAGE)
    p.require(Perm.TOPIC_EDIT)
    f = svc.get_finding(db, finding_id)
    svc.decide(db, p, f, True, body.text, body.note, request)
    db.commit()
    db.refresh(f)
    return _finding_out(db, f)


@router.post("/monitoring/findings/{finding_id}/reject", response_model=FindingOut)
def reject(
    finding_id: UUID, body: DecisionIn, request: Request, db: DB, p: CurrentUser
) -> FindingOut:
    p.require(Perm.MONITOR_MANAGE)
    f = svc.get_finding(db, finding_id)
    svc.decide(db, p, f, False, None, body.note, request)
    db.commit()
    db.refresh(f)
    return _finding_out(db, f)


@router.get("/monitoring/overview", response_model=OverviewOut)
def overview(db: DB, p: CurrentUser) -> OverviewOut:
    p.require(Perm.MONITOR_READ)
    rows = db.execute(
        select(TopicMonitorSettings, Topic)
        .join(Topic, TopicMonitorSettings.topic_id == Topic.id)
        .where(TopicMonitorSettings.enabled.is_(True))
    ).all()
    ids = [topic.id for _, topic in rows]
    last_runs = {
        run.topic_id: run
        for run in db.scalars(
            select(MonitorRun)
            .where(MonitorRun.topic_id.in_(ids))
            .distinct(MonitorRun.topic_id)
            .order_by(MonitorRun.topic_id, MonitorRun.created_at.desc(), MonitorRun.id.desc())
        )
    }
    operations = jobs.latest_operations(db, "monitor", [run.id for run in last_runs.values()])
    pending_by_topic = {
        topic_id: count
        for topic_id, count in db.execute(
            select(MonitorFinding.topic_id, func.count())
            .where(MonitorFinding.topic_id.in_(ids), MonitorFinding.status == "pending")
            .group_by(MonitorFinding.topic_id)
        )
    }
    budgets = svc.budget_usages(db, ids)
    out = []
    for st, t in rows:
        last = last_runs.get(t.id)
        pending = pending_by_topic.get(t.id, 0)
        usage = budgets[t.id]
        out.append(
            OverviewTopic(
                topic_id=t.id,
                title=t.title,
                status=t.status,
                frequency=st.frequency,
                next_run_at=st.next_run_at,
                last_run=_run_out(last, p, operations=operations) if last else None,
                pending_findings=pending or 0,
                month_spent_rub=round(float(usage.confirmed_rub), 2),
                month_spend_uncertain=usage.uncertain,
                monthly_budget_rub=st.monthly_budget_rub,
            )
        )
    total_pending = db.scalar(select(func.count()).where(MonitorFinding.status == "pending"))
    return OverviewOut(
        budget_limits_enabled=get_settings().monitor_budget_limits_enabled,
        llm_configured=llm_configured(),
        search=svc.search_provider_state(),
        topics=out,
        pending_findings=total_pending or 0,
    )


@router.get("/monitoring/sources-health")
def sources_health(db: DB, p: CurrentUser) -> list[dict]:
    """Источники, используемые мониторингом, с последней ошибкой (индикатор §10.5)."""
    p.require(Perm.MONITOR_READ)
    ids: set[str] = set()
    for st in db.scalars(
        select(TopicMonitorSettings).where(TopicMonitorSettings.enabled.is_(True))
    ):
        ids |= set(st.source_ids)
    if not ids:
        return []
    return [
        {
            "id": str(s.id),
            "name": s.name,
            "status": s.status,
            "last_checked_at": s.last_checked_at,
            "last_ok_at": s.last_ok_at,
            "last_error": s.last_error,
        }
        for s in db.scalars(select(Source).where(Source.id.in_([UUID(x) for x in ids])))
    ]


# ---------- уведомления ----------


@router.get("/notifications", response_model=list[NotificationOut])
def my_notifications(
    db: DB, p: CurrentUser, unread: bool = False, limit: int = Query(default=50, ge=1, le=200)
) -> list[NotificationOut]:
    stmt = select(Notification).where(Notification.user_id == p.user.id)
    if unread:
        stmt = stmt.where(Notification.read_at.is_(None))
    rows = db.scalars(stmt.order_by(Notification.created_at.desc()).limit(limit)).all()
    return [NotificationOut.model_validate(n, from_attributes=True) for n in rows]


@router.get("/notifications/unread-count")
def unread_count(db: DB, p: CurrentUser) -> dict:
    n = db.scalar(
        select(func.count()).where(
            Notification.user_id == p.user.id, Notification.read_at.is_(None)
        )
    )
    return {"count": n or 0}


@router.post("/notifications/{notification_id}/read", response_model=NotificationOut)
def read_one(notification_id: UUID, db: DB, p: CurrentUser) -> NotificationOut:
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != p.user.id:
        raise not_found("Уведомление")
    if n.read_at is None:
        n.read_at = datetime.now(UTC)
        db.commit()
    return NotificationOut.model_validate(n, from_attributes=True)


@router.post("/notifications/read-all")
def read_all(db: DB, p: CurrentUser) -> dict:
    rows = db.scalars(
        select(Notification).where(
            Notification.user_id == p.user.id, Notification.read_at.is_(None)
        )
    ).all()
    now = datetime.now(UTC)
    for n in rows:
        n.read_at = now
    db.commit()
    return {"read": len(rows)}
