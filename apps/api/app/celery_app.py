"""E-040 Celery transport. The service worker never executes provider jobs."""

from uuid import UUID

from celery import Celery
from celery.signals import worker_process_init
from redis import Redis

from app import jobs
from app.config import get_settings
from app.db import get_engine

settings = get_settings()
app = Celery("lichnosti", broker=settings.redis_url)
app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    task_default_queue=jobs.LONG_QUEUE,
    task_routes={
        "jobs.execute": {"queue": jobs.LONG_QUEUE},
        "jobs.maintenance": {"queue": jobs.SERVICE_QUEUE},
        "jobs.service_probe": {"queue": jobs.SERVICE_QUEUE},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=1,
    broker_connection_retry_on_startup=True,
    broker_connection_timeout=2,
    broker_transport_options={
        "visibility_timeout": 1800,
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
        "retry_on_timeout": False,
    },
    enable_utc=True,
    timezone="UTC",
    beat_schedule={
        "queue-maintenance": {
            "task": "jobs.maintenance",
            "schedule": 15,
            "options": {"queue": jobs.SERVICE_QUEUE, "expires": 30},
        }
    },
)


@app.task(name="jobs.execute", soft_time_limit=1500, time_limit=1560)
def execute(operation_id: str) -> None:
    try:
        identifier = UUID(operation_id)
    except (TypeError, ValueError, AttributeError):
        return
    jobs.execute_job(identifier)


@app.task(name="jobs.maintenance", soft_time_limit=35, time_limit=45)
def maintenance() -> dict[str, int]:
    return jobs.maintenance()


@app.task(bind=True, name="jobs.service_probe", soft_time_limit=5, time_limit=10)
def service_probe(self, nonce: str) -> None:
    """Acknowledge this diagnostic challenge only. No database or provider access."""
    key = f"e040:probe:{UUID(nonce)}"
    broker = Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    broker.set(key, self.request.hostname, nx=True, ex=90)


@worker_process_init.connect
def reset_connections(**kwargs):
    get_engine().dispose(close=False)
