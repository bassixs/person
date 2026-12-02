"""Read-only queue status and bounded broker/worker diagnostics."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from time import perf_counter
from typing import Any

from redis import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import job_queue
from app.config import get_settings
from app.db import session_factory
from app.models import BackgroundJob, QueueControl


def queue_status() -> dict[str, Any]:
    return {
        "name": "queue",
        "title": "Фоновые задачи",
        "status": "configured",
        "verified": False,
        "detail": {"backend": "Celery + Redis"},
        "how_to_connect": "Проверьте Redis, долгий и служебный worker и расписание.",
    }


def aggregates(db: Session) -> dict[str, Any]:
    gate = db.get(QueueControl, 1)
    now = job_queue.db_now(db)
    counts = {
        state: count
        for state, count in db.execute(
            select(BackgroundJob.state, func.count()).group_by(BackgroundJob.state)
        )
    }
    oldest = db.scalar(
        select(func.min(BackgroundJob.queued_at)).where(
            BackgroundJob.state.in_(job_queue.DUE),
        )
    )
    oldest_by_state = {
        state: max(0, int((now - queued_at).total_seconds()))
        for state, queued_at in db.execute(
            select(BackgroundJob.state, func.min(BackgroundJob.queued_at))
            .where(
                BackgroundJob.state.in_((*job_queue.DUE, "held", "unknown")),
                BackgroundJob.queued_at.is_not(None),
            )
            .group_by(BackgroundJob.state)
        )
    }
    stale = db.scalar(
        select(func.count())
        .select_from(BackgroundJob)
        .where(
            BackgroundJob.state == "running",
            BackgroundJob.lease_until <= now,
        )
    )
    return {
        "backend": "Celery + Redis",
        "mode": gate.mode if gate and job_queue.runtime_enabled(gate.epoch_id) else "closed",
        "counts": counts,
        "oldest_queued_seconds": max(0, int((now - oldest).total_seconds())) if oldest else None,
        "stale_running": stale or 0,
        "oldest_operation_seconds_by_state": oldest_by_state,
        "maintenance_at": gate.maintenance_at if gate else None,
    }


def _redis() -> bool:
    with Redis.from_url(get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1) as r:
        return bool(r.ping())


def _workers() -> list[str]:
    from app.celery_app import app

    replies = app.control.inspect(timeout=2).active_queues() or {}
    return [
        name.split("@", 1)[0]
        for name, queues in replies.items()
        if any(
            (name.startswith("long@") and q["name"] == "lichnosti-long")
            or (name.startswith("service@") and q["name"] == "lichnosti-service")
            for q in queues
        )
    ]


def _maintenance_age() -> int | None:
    with session_factory()() as db:
        gate = db.get(QueueControl, 1)
        if gate is not None and gate.maintenance_at is not None:
            return max(0, int((job_queue.db_now(db) - gate.maintenance_at).total_seconds()))
    return None


def queue_check() -> dict[str, Any]:
    started = perf_counter()
    pool = ThreadPoolExecutor(max_workers=3)

    # The deadline also bounds clients that cannot deliver a timely connection error.
    def probe(fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001 — never expose configuration or connection strings.
            return None

    redis = pool.submit(probe, _redis)
    workers = pool.submit(probe, _workers)
    maintenance = pool.submit(probe, _maintenance_age)

    def read(future):
        try:
            return future.result(timeout=max(0.0, 5.5 - (perf_counter() - started)))
        except TimeoutError:
            return None

    try:
        redis_ok, roles, age = read(redis), read(workers) or set(), read(maintenance)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    errors = []
    if not redis_ok:
        errors.append("Redis недоступен.")
    if "long" not in roles:
        errors.append("Долгий worker не ответил.")
    if "service" not in roles:
        errors.append("Служебный worker не ответил.")
    if age is None or age > 45:
        errors.append("Нет свежей отметки обслуживания.")
    return {
        **queue_status(),
        "ok": not errors,
        "verified": not errors,
        **({"error": " ".join(errors)} if errors else {}),
        "latency_ms": round(1000 * (perf_counter() - started)),
        "detail": {
            "backend": "Celery + Redis",
            "long_workers": sum(role == "long" for role in roles),
            "service_workers": sum(role == "service" for role in roles),
            "maintenance_age_seconds": age,
        },
    }
