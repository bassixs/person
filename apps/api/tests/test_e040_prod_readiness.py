"""The operations smoke must fail independently of HTTP readiness and never dispatch domain work."""

from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from redis import Redis

from app.celery_app import app as celery_app
from app.celery_app import service_probe
from app.jobs import LONG_QUEUE, SERVICE_QUEUE
from scripts import queue_ready as check


def test_check_closed_and_restore_mismatch(monkeypatch):
    settings = check.get_settings()
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setenv("E040_LEGACY_TEST_INLINE", "0")
    check.runtime("closed", None)
    assert check.gate("closed", None).mode == "closed"
    epoch = uuid4()
    with pytest.raises(RuntimeError, match="Database admission mode"):
        check.gate("open", epoch)
    monkeypatch.setattr(settings, "queue_execution_enabled", True)
    monkeypatch.setattr(settings, "queue_runtime_epoch", uuid4())
    with pytest.raises(RuntimeError, match="External epoch"):
        check.runtime("open", epoch)


def test_service_probe_only_acknowledges_the_uuid(monkeypatch):
    redis = Mock()
    monkeypatch.setattr(Redis, "from_url", redis)
    nonce = str(uuid4())
    service_probe.push_request(hostname="service@service")
    try:
        with pytest.raises(ValueError):
            service_probe.run("invalid")
        redis.assert_not_called()
        service_probe.run(nonce)
    finally:
        service_probe.pop_request()
    redis.return_value.set.assert_called_once_with(
        f"e040:probe:{nonce}", "service@service", nx=True, ex=90
    )


@pytest.mark.parametrize(
    "fault", ["none", "redis", "missing_worker", "wrong_queue", "no_ack", "old_tick"]
)
def test_transport_probe_requires_all_evidence(monkeypatch, fault):
    broker = Mock()
    monkeypatch.setattr(Redis, "from_url", lambda *a, **kw: broker)
    broker.ping.return_value = fault != "redis"
    config = {
        "appendonly": "yes",
        "appendfsync": "everysec",
        "maxmemory-policy": "noeviction",
        "maxmemory": str(128 * 1024**2),
    }
    broker.config_get.side_effect = lambda name: {name: config[name]}
    deliveries = []

    def send(task, *, args, expires, retry):
        assert task == "jobs.service_probe" and len(args) == 1 and expires == 45 and retry is False
        deliveries.append(UUID(args[0]))

    def receipt(key):
        assert key == f"e040:probe:{deliveries[0]}"
        return None if fault == "no_ack" else "service@service"

    broker.get.side_effect = receipt
    monkeypatch.setattr(celery_app, "send_task", send)
    inspector = Mock()
    monkeypatch.setattr(celery_app.control, "inspect", lambda **kw: inspector)
    nodes = {"long@long": LONG_QUEUE, "service@service": SERVICE_QUEUE}
    inspector.ping.return_value = {n: {"ok": "pong"} for n in nodes}
    if fault == "missing_worker":
        del inspector.ping.return_value["service@service"]
    if fault == "wrong_queue":
        nodes["service@service"] = LONG_QUEUE
    inspector.active_queues.return_value = {n: [{"name": q}] for n, q in nodes.items()}
    start = datetime.now(UTC)
    seconds = count()
    monkeypatch.setattr(check, "monotonic", lambda: next(seconds) * 10)
    monkeypatch.setattr(check, "sleep", lambda _: None)

    class Tick:
        maintenance_at = start

        def __getitem__(self, index):
            assert index == 3
            return start

    tick = Tick()

    def gate(mode, epoch):
        if fault != "old_tick":
            tick.maintenance_at += timedelta(seconds=1)
        return tick

    monkeypatch.setattr(check, "gate", gate)
    if fault == "none":
        check.verify("closed", None)
    else:
        with pytest.raises(RuntimeError):
            check.verify("closed", None)
    assert len(deliveries) == int(fault in {"none", "old_tick", "no_ack"})
