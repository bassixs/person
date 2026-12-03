"""RC1 monitoring-budget regressions against PostgreSQL and a counted provider."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from app import job_queue as queue
from app import jobs, queue_store
from app.config import get_settings
from app.db import session_factory
from app.models import (
    BackgroundJob,
    MonitorRun,
    PaidAttempt,
    PaidReceipt,
    QueueControl,
    TopicMonitorSettings,
)
from app.services import monitoring
from tests.test_e040_analytics import replies
from tests.test_e040_analytics import runtime as runtime
from tests.test_monitoring import RSS, _active_topic, _enable
from tests.test_monitoring import net as shared_net

pytestmark = pytest.mark.usefixtures("runtime")
net = shared_net


def _start(api, topic_id):
    return api.c.post(
        f"/api/v1/topics/{topic_id}/monitoring/run",
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
    )


def _result(response):
    assert response.status_code == 202, response.text
    return response.json()


def _fresh(net, number=2):
    net(RSS.replace(b"example.org/n/", f"example.org/synthetic-{number}/".encode()))


def _provider(monkeypatch, *costs, before_confirm=None):
    received = []

    def send(request):
        assert request.method == "POST" and request.url.host == "synthetic.invalid"
        request_id = UUID(request.headers["x-client-request-id"])
        received.append(request_id)
        cost = costs[len(received) - 1]
        if cost == "lost":
            raise httpx.ReadTimeout("synthetic response lost after receiving POST")
        data = json.loads(replies("monitor", request).content)
        data["usage"] = {} if cost is None else {"cost_rub": cost}
        return httpx.Response(200, json=data)

    def transport(*, retries):
        assert retries == 0
        if before_confirm is not None:
            before_confirm()
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return received


def test_success_without_price_blocks_a_new_manual_run(client_for, net, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    _enable(api, topic["id"], source)
    net()
    received = _provider(monkeypatch, None, None)
    first = _result(_start(api, topic["id"]))
    jobs.execute_job(UUID(first["operation"]["id"]))
    assert len(received) == 1
    with session_factory()() as db:
        attempt = db.scalar(select(PaidAttempt).where(PaidAttempt.client_request_id == received[0]))
        assert attempt.state == "confirmed_result" and attempt.amount is None

    _fresh(net)
    second = _result(_start(api, topic["id"]))
    if second["operation"] is not None:
        jobs.execute_job(UUID(second["operation"]["id"]))
    assert len(received) == 1, f"Provider received {len(received)} distinct POSTs"
    assert second["status"] == "skipped" and second["operation"] is None
    assert len(set(received)) == 1


def _execute(response):
    data = _result(response)
    operation_id = UUID(data["operation"]["id"])
    jobs.execute_job(operation_id)
    return operation_id


def _set_due(topic_id):
    with session_factory().begin() as db:
        st = db.get(TopicMonitorSettings, topic_id)
        st.next_run_at = queue.db_now(db) - timedelta(milliseconds=1)


def _attempt(db, request_id):
    attempt = db.scalar(select(PaidAttempt).where(PaidAttempt.client_request_id == request_id))
    assert attempt is not None
    return attempt


def _late_cost(attempt_id, cost):
    return queue_store.record_receipt(
        attempt_id,
        "financial_only",
        {"amount": cost, "currency": "RUB", "cost_kind": "manual_invoice"},
    )


@pytest.mark.parametrize("cost", [0, 0.25])
def test_zero_and_positive_cost_allow_next_run(client_for, net, monkeypatch, cost):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=1)
    net()
    received = _provider(monkeypatch, cost, cost)
    first = _execute(_start(api, topic_id))
    with session_factory()() as db:
        attempt = _attempt(db, received[0])
        assert attempt.amount == Decimal(str(cost))
        usage = monitoring.budget_usage(db, topic_id)
        assert not usage.uncertain and usage.confirmed_rub == Decimal(str(cost))
        assert db.get(MonitorRun, db.get(BackgroundJob, first).domain_id).cost_rub == cost
    _fresh(net)
    second = _execute(_start(api, topic_id))
    with session_factory()() as db:
        assert db.get(BackgroundJob, second).state == "done"
        assert monitoring.budget_usage(db, topic_id).confirmed_rub == 2 * Decimal(str(cost))
    assert len(received) == len(set(received)) == 2


def test_unknown_blocks_schedule_and_late_price_only_admits_new_orders(
    client_for, net, monkeypatch
):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=1)
    net()
    received = _provider(monkeypatch, None, 0.25)
    first = _execute(_start(api, topic_id))
    _fresh(net)
    _set_due(topic_id)
    assert jobs.maintenance()["scheduled"] == 0
    with session_factory()() as db:
        assert monitoring.budget_usage(db, topic_id).uncertain
        attempt_id = _attempt(db, received[0]).id
        skipped = db.scalar(
            select(MonitorRun).where(
                MonitorRun.topic_id == topic_id, MonitorRun.trigger == "schedule"
            )
        )
        assert skipped.status == "skipped" and "несверенный расход" in skipped.error
        skipped_id = skipped.id
    assert len(received) == 1

    assert _late_cost(attempt_id, 0.5) == "recorded"
    assert _late_cost(attempt_id, 0.5) == "already_recorded"
    jobs.execute_job(first)
    assert jobs.maintenance()["scheduled"] == 0
    with session_factory()() as db:
        assert db.get(MonitorRun, skipped_id).status == "skipped"
        assert db.get(BackgroundJob, first).state == "done"
        assert (
            len(
                list(
                    db.scalars(
                        select(BackgroundJob).where(BackgroundJob.scope_key == str(topic_id))
                    )
                )
            )
            == 1
        )
        assert monitoring.budget_usage(db, topic_id) == monitoring.BudgetUsage(
            Decimal("0.5"), False
        )
    assert len(received) == 1
    _execute(_start(api, topic_id))
    assert len(received) == len(set(received)) == 2


def test_lost_response_and_late_receipt_do_not_reopen_job_after_restart(
    client_for, net, monkeypatch
):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source)
    net()
    received = _provider(monkeypatch, "lost")
    first = _execute(_start(api, topic_id))
    with session_factory()() as db:
        assert db.get(BackgroundJob, first).state == "unknown"
        attempt = _attempt(db, received[0])
        assert attempt.send_consumed_at is not None and attempt.amount is None
        assert monitoring.budget_usage(db, topic_id).uncertain
        attempt_id = attempt.id
        domain_id = db.get(BackgroundJob, first).domain_id
        epoch_id = db.get(QueueControl, 1).epoch_id
    assert len(received) == 1
    assert _start(api, topic_id).json()["error"]["code"] == "payment_confirmation_required"
    view = api.get(f"/api/v1/monitoring/runs/{domain_id}").json()["operation"]
    assert not view["can_authorize_retry"]
    denied = api.c.post(
        f"/api/v1/jobs/{first}/retry",
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
        json={
            "expected_revision": view["revision"],
            "acknowledge_possible_charge": True,
            "reason": "Проверка финансовой блокировки",
        },
    )
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "retry_not_allowed"

    assert _late_cost(attempt_id, 0.25) == "recorded"
    with session_factory()() as db:
        assert monitoring.budget_usage(db, topic_id) == monitoring.BudgetUsage(
            Decimal("0.25"), False
        )
        assert db.get(BackgroundJob, first).state == "unknown"

    # A fresh interpreter has no worker memory. Fail the test if it tries to reach any transport.
    child = """
import sys
from uuid import UUID
import httpx
from app import jobs
from app.config import get_settings
from app.db import session_factory
from app.models import BackgroundJob

transports = []
def transport(**kwargs):
    transports.append(kwargs)
    raise RuntimeError("No provider transport expected")
httpx.HTTPTransport = transport
jobs.send_uuid = lambda operation: None
job_id = UUID(sys.argv[1])
jobs.maintenance()
jobs.execute_job(job_id)
with session_factory()() as db:
    assert db.get(BackgroundJob, job_id).state == "unknown"
assert not transports
"""
    env = {
        **os.environ,
        "QUEUE_EXECUTION_ENABLED": "true",
        "QUEUE_RUNTIME_EPOCH": str(epoch_id),
        "LLM_API_KEY": "synthetic-only",
        "LLM_BASE_URL": "https://synthetic.invalid/v1",
        "LLM_MODEL": "simulator",
        "LLM_MODEL_CHECK": "reviewer",
    }
    subprocess.run([sys.executable, "-B", "-c", child, str(first)], env=env, check=True, timeout=30)
    assert _start(api, topic_id).json()["error"]["code"] == "payment_confirmation_required"
    assert len(received) == 1


def test_concurrent_manual_and_schedule_share_one_paid_run(client_for, net, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=1)
    _set_due(topic_id)
    net()
    received = _provider(monkeypatch, 0.25)
    ready = Barrier(2, timeout=10)

    def manual():
        ready.wait()
        return _result(_start(api, topic_id))

    def schedule():
        ready.wait()
        return monitoring.tick()

    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(manual)
        tick = pool.submit(schedule)
        result = request.result(timeout=15)
        tick.result(timeout=15)
    monitoring.tick()
    operation = UUID(result["operation"]["id"])
    with session_factory()() as db:
        assert list(db.scalars(select(MonitorRun.id).where(MonitorRun.topic_id == topic_id))) == [
            UUID(result["id"])
        ]
    jobs.execute_job(operation)
    jobs.execute_job(operation)
    assert len(received) == 1


def test_disabled_monitor_limit_preserves_config_and_records_spend(client_for, net, monkeypatch):
    assert not get_settings().monitor_budget_limits_enabled
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=0)
    net()
    received = _provider(monkeypatch, 0.25, 0.30)
    first = _execute(_start(api, topic_id))
    _fresh(net)
    second = _execute(_start(api, topic_id))
    jobs.execute_job(first)
    with session_factory()() as db:
        assert db.get(BackgroundJob, second).state == "done"
        assert monitoring.budget_usage(db, topic_id).confirmed_rub == Decimal("0.55")
    settings = api.get(f"/api/v1/topics/{topic_id}/monitoring").json()
    assert settings["budget_limits_enabled"] is False
    assert settings["monthly_budget_rub"] == 0
    assert settings["month_spent_rub"] == 0.55
    assert len(received) == 2


@pytest.mark.parametrize("price", [0.25, 0.30])
def test_cost_at_or_over_limit_finishes_current_run_and_blocks_the_next(
    client_for, net, monkeypatch, price
):
    monkeypatch.setattr(get_settings(), "monitor_budget_limits_enabled", True)
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=0.25)
    net()
    received = _provider(monkeypatch, price)
    first = _execute(_start(api, topic_id))
    with session_factory()() as db:
        assert db.get(BackgroundJob, first).state == "done"
        assert monitoring.budget_usage(db, topic_id).confirmed_rub == Decimal(str(price))
    _fresh(net)
    denied = _result(_start(api, topic_id))
    assert denied["status"] == "skipped" and denied["operation"] is None
    assert "исчерпан" in denied["error"]
    _set_due(topic_id)
    assert jobs.maintenance()["scheduled"] == 0
    assert len(received) == 1


def test_budget_rechecked_at_transport_boundary_and_denial_is_not_unknown(
    client_for, net, monkeypatch
):
    monkeypatch.setattr(get_settings(), "monitor_budget_limits_enabled", True)
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source, monthly_budget_rub=1)
    net()

    def lower_limit_after_reserve():
        with session_factory().begin() as db:
            attempt = db.scalar(select(PaidAttempt))
            assert attempt.state == "possibly_sent" and attempt.send_consumed_at is None
            assert attempt.budget_upper_rub is None
            assert not monitoring.budget_usage(db, topic_id).uncertain
            assert not monitoring.budget_usage(db, uuid4()).uncertain
        assert (
            api.put(
                f"/api/v1/topics/{topic_id}/monitoring", json={"monthly_budget_rub": 0}
            ).status_code
            == 200
        )

    received = _provider(monkeypatch, before_confirm=lower_limit_after_reserve)
    first = _execute(_start(api, topic_id))
    with session_factory()() as db:
        attempt = db.scalar(select(PaidAttempt))
        assert attempt.state == "confirmed_error"
        assert attempt.send_consumed_at is None and attempt.amount is None
        receipt = db.scalar(select(PaidReceipt).where(PaidReceipt.attempt_id == attempt.id))
        assert receipt.evidence["error_code"] == "monitor_budget_denied"
        assert not monitoring.budget_usage(db, topic_id).uncertain
        assert db.get(BackgroundJob, first).state == "failed"
    _enable(api, topic_id, source, monthly_budget_rub=1)
    jobs.execute_job(first)
    assert not received


def test_period_attribution_and_pending_reservation_across_midnight(client_for, net, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    topic, source = _active_topic(api)
    topic_id = UUID(topic["id"])
    _enable(api, topic_id, source)
    net()
    received = _provider(monkeypatch, None)
    _execute(_start(api, topic_id))
    december = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
    january = datetime(2026, 1, 1, tzinfo=UTC)

    with session_factory().begin() as db:
        attempt = _attempt(db, received[0])
        attempt_id = attempt.id
        # Exercise the accounting timestamp independently of the test runner's system date.
        attempt.reserved_at = attempt.send_consumed_at = december
        db.flush()
        assert monitoring.budget_usage(db, topic_id, now=december).uncertain
        assert not monitoring.budget_usage(db, topic_id, now=january).uncertain
    assert _late_cost(attempt_id, 0.75) == "recorded"
    with session_factory().begin() as db:
        attempt = _attempt(db, received[0])
        assert monitoring.budget_usage(db, topic_id, now=december).confirmed_rub == Decimal("0.75")
        assert monitoring.budget_usage(db, topic_id, now=january).confirmed_rub == 0
        attempt.send_consumed_at = january
        db.flush()
        assert monitoring.budget_usage(db, topic_id, now=december).confirmed_rub == 0
        assert monitoring.budget_usage(db, topic_id, now=january).confirmed_rub == Decimal("0.75")
        # An admitted but unsettled send still blocks after midnight.
        attempt.send_consumed_at = december
        attempt.amount = None
        attempt.state = "possibly_sent"
        db.flush()
        assert monitoring.budget_usage(db, topic_id, now=january).uncertain
    assert len(received) == 1
