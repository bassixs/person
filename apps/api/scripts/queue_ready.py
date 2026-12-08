"""Production queue smoke checks. Only the diagnostic message is published by this CLI."""

import argparse
import os
from functools import cache
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID, uuid4

from app.config import get_settings

PROBE = "jobs.service_probe"


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def runtime(mode: str, epoch: UUID | None) -> None:
    settings = get_settings()
    require(settings.app_env == "production", "Unexpected application environment")
    require(os.getenv("E040_LEGACY_TEST_INLINE") == "0", "Unexpected inline setting")
    require(settings.queue_execution_enabled == (mode == "open"), "External gate mismatch")
    require(settings.queue_runtime_epoch == epoch, "External epoch mismatch")


@cache
def application_migration_head() -> str:
    from alembic.script import ScriptDirectory

    directory = Path(__file__).resolve().parents[1] / "alembic"
    head = ScriptDirectory(str(directory)).get_current_head()
    if head is None:
        raise RuntimeError("The application has no Alembic migration head")
    return head


def gate(mode: str, epoch: UUID | None):
    from alembic.migration import MigrationContext
    from sqlalchemy import text

    from app.db import get_engine

    expected = application_migration_head()
    with get_engine().connect() as db:
        current = MigrationContext.configure(db).get_current_heads()
        if current != (expected,):
            found = ", ".join(sorted(current)) or "none"
            raise RuntimeError(f"Database migration mismatch: expected {expected}, found {found}")
        row = db.execute(
            text(
                "SELECT mode, epoch_id, maintenance_at, clock_timestamp() FROM queue_control "
                "WHERE id=1"
            )
        ).one_or_none()
    if row is None:
        raise RuntimeError("Database queue control is missing")
    require(row.mode == mode, "Database admission mode mismatch")
    if mode == "open":
        require(epoch is not None and row.epoch_id == epoch, "Database epoch mismatch")
    return row


def verify(mode: str, epoch: UUID | None) -> None:
    from redis import Redis

    from app.celery_app import app
    from app.jobs import LONG_QUEUE, SERVICE_QUEUE

    started = gate(mode, epoch)[3]
    broker = Redis.from_url(
        get_settings().redis_url, socket_connect_timeout=3, socket_timeout=3, decode_responses=True
    )
    require(broker.ping() is True, "Redis PING failed")
    for name, value in (
        ("appendonly", "yes"),
        ("appendfsync", "everysec"),
        ("maxmemory-policy", "noeviction"),
        ("maxmemory", str(128 * 1024**2)),
    ):
        require(broker.config_get(name) == {name: value}, f"Redis setting mismatch: {name}")
    nodes = {"long@long": LONG_QUEUE, "service@service": SERVICE_QUEUE}
    inspect = app.control.inspect(timeout=5)
    pings = inspect.ping() or {}
    bindings = inspect.active_queues() or {}
    require(pings == {n: {"ok": "pong"} for n in nodes}, "Worker ping or membership mismatch")
    require(set(bindings) == set(nodes), "Unexpected consumers")
    for node, queue in nodes.items():
        require([item["name"] for item in bindings[node]] == [queue], f"Wrong binding on {node}")
    for name, queue in (
        ("jobs.execute", LONG_QUEUE),
        ("jobs.maintenance", SERVICE_QUEUE),
        (PROBE, SERVICE_QUEUE),
    ):
        route = app.amqp.router.route({}, name)
        require(route["queue"].name == queue, f"Wrong route for {name}")

    nonce = str(uuid4())
    app.send_task(PROBE, args=[nonce], expires=45, retry=False)
    deadline = monotonic() + 65
    ticks = set()
    delivered = False
    while monotonic() < deadline:
        row = gate(mode, epoch)
        if row.maintenance_at and row.maintenance_at > started:
            ticks.add(row.maintenance_at)
        delivered |= broker.get(f"e040:probe:{nonce}") == "service@service"
        if delivered and len(ticks) >= 2:
            print(
                f"Redis, routes, both workers, service delivery and two beat ticks OK; gate={mode}"
            )
            return
        sleep(1)
    raise RuntimeError(f"Probe delivery={delivered}, distinct fresh maintenance ticks={len(ticks)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("runtime", "verify"))
    parser.add_argument("mode", choices=("closed", "open"))
    parser.add_argument("epoch", type=UUID, nargs="?")
    args = parser.parse_args()
    require((args.mode == "open") == bool(args.epoch), "Only open mode takes an epoch")
    runtime(args.mode, args.epoch)
    if args.check == "verify":
        verify(args.mode, args.epoch)
