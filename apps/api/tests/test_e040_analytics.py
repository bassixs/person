"""E040-30B. Count fake provider requests through the real 10B worker and PostgreSQL ledger."""

from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app import job_queue as queue
from app import jobs, queue_store
from app.ai import embeddings, paid_steps, topic_researcher
from app.ai.lab import SUITE
from app.config import VerifiedTariffSettings, get_settings
from app.db import session_factory
from app.knowledge.chunks import split
from app.models import (
    AiRun,
    AuditEvent,
    BackgroundJob,
    KnowledgeChunk,
    KnowledgeItem,
    PaidAttempt,
    PaidReceipt,
    PaidStep,
    QueueControl,
    QueueEpoch,
)
from app.services import validation
from tests.test_e040_store import expire, read
from tests.test_monitoring import FINDINGS, _active_topic, _enable
from tests.test_understanding import CARD, MATERIAL, _setup

pytestmark = pytest.mark.skipif(
    not hasattr(jobs, "execute_job"), reason="E040-30B runs with the 10B delivery port"
)

KINDS = ("validation", "lab", "understanding", "index", "signal", "monitor")
VEC = [1.0, *([0.0] * 1023)]
SIM = {"answers": [{"case_key": case.key, "response": f"Ответ {case.key}"} for case in SUITE]}


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.delenv("E040_LEGACY_TEST_INLINE", raising=False)
    settings = get_settings()
    for key, value in {
        "queue_execution_enabled": True,
        "llm_base_url": "https://synthetic.invalid/v1",
        "llm_api_key": SecretStr("synthetic-only"),
        "llm_model": "simulator",
        "llm_model_check": "reviewer",
        "llm_model_final": "final",
        "decisions_model": None,
        "embedding_model": None,
        "embedding_dimensions": 1024,
    }.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "ai_monthly_budget_rub", Decimal("100"))
    monkeypatch.setattr(
        settings,
        "ai_verified_tariffs",
        [
            VerifiedTariffSettings(
                provider="synthetic.invalid",
                endpoint=f"/v1/{endpoint}",
                model=model,
                version="e040-test",
                evidence_ref="in-process counted transport",
                max_input_tokens=0,
                max_output_tokens=8000,
                input_rub_per_million=Decimal(0),
                output_rub_per_million=Decimal(0),
                fixed_rub=Decimal("2"),
            )
            for endpoint, model in (
                ("chat/completions", "simulator"),
                ("chat/completions", "reviewer"),
                ("chat/completions", "final"),
                ("chat/completions", "required"),
                ("decisions", "decider"),
                ("embeddings", "vectors"),
            )
        ],
    )
    deliveries = []
    monkeypatch.setattr(jobs, "send_uuid", deliveries.append)
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic E040-30B")
        db.add(epoch)
        db.flush()
        gate.mode, gate.epoch_id = "open", epoch.id
    yield settings
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "closed", None


def start(api, kind, settings, monkeypatch, *, long=False, net=None):
    if kind in ("validation", "lab", "signal"):
        if kind in ("lab", "signal"):
            monkeypatch.setattr(settings, "decisions_model", "decider")
        created = api.post("/api/v1/personas", json={"display_name": "Синтетическая персона"})
        assert created.status_code == 201, created.text
        person = f"/api/v1/personas/{created.json()['id']}"
        if kind == "signal":
            path = f"{person}/consistency"
            op = api.get(path).json()["operation"]["id"]
            return UUID(op), path, 1
        if kind == "validation":
            path = f"{person}/validations"
            response = api.post(path, json={"kind": "final"})
        else:
            path = f"{person}/lab/runs"
            response = api.post(path)
    elif kind == "understanding":
        topic, item = _setup(api)
        if long:
            monkeypatch.setattr(settings, "embedding_model", "vectors")
            monkeypatch.setattr(topic_researcher, "MATERIALS_BUDGET", 15)
            with session_factory().begin() as db:
                material = db.get(KnowledgeItem, UUID(item["id"]))
                material.index_status, material.index_model = "ok", "vectors"
                db.add(
                    KnowledgeChunk(
                        item_id=material.id,
                        position=0,
                        char_start=0,
                        text=MATERIAL,
                        embedding=VEC,
                        model="vectors",
                    )
                )
        path = f"/api/v1/topics/{topic['id']}/understanding"
        response = api.post(path)
    elif kind == "index":
        monkeypatch.setattr(settings, "embedding_model", "vectors")
        monkeypatch.setattr(embeddings, "BATCH", 1)
        body = ("Синтетические сведения для проверки контекста. " * 58) if long else MATERIAL
        response = api.post("/api/v1/knowledge/texts", json={"title": "Источник", "text": body})
        assert response.status_code == 201, response.text
        data = response.json()
        return UUID(data["operation"]["id"]), f"/api/v1/knowledge/{data['id']}", len(split(body))
    else:
        assert net is not None
        net()
        topic, source = _active_topic(api)
        _enable(api, topic["id"], source)
        response = api.post(f"/api/v1/topics/{topic['id']}/monitoring/run")
        path = "/api/v1/monitoring/runs"

    assert response.status_code == 202, response.text
    data = response.json()
    expected = 1 + len(SUITE) if kind == "lab" else 2 if kind == "understanding" and long else 1
    return UUID(data["operation"]["id"]), f"{path}/{data['id']}", expected


@pytest.fixture
def rss():
    from app.knowledge import fetch as fetcher
    from app.knowledge.fetch import FetchResult
    from tests.test_monitoring import RSS

    def apply():
        fetcher.set_fetch_override(
            lambda url, _: FetchResult(url, url, 200, "application/rss+xml", RSS, False, 20)
        )

    yield apply
    fetcher.set_fetch_override(None)


def replies(kind, req):
    request = json.loads(req.content)
    model = request["model"]
    if req.url.path.endswith("/embeddings"):
        data = {"data": [{"index": i, "embedding": VEC} for i, _ in enumerate(request["input"])]}
    elif req.url.path.endswith("/decisions"):
        data = {
            "answers": {"verdict": {"choice": "pass"}}
            if kind == "lab"
            else {"conflict": {"noul": 0.01}, "severity": {"choice": "none"}}
        }
    else:
        content = {
            "validation": {"issues": []},
            "understanding": CARD,
            "monitor": FINDINGS,
            "lab": SIM,
        }[kind]
        data = {"choices": [{"message": {"content": json.dumps(content)}}]}
    return httpx.Response(200, json={**data, "model": model, "usage": {"cost_rub": 0.25}})


def instrument(monkeypatch, kind, operation, fault=None, at=1):
    sent, connections = [], []
    fired = False

    def send(req):
        nonlocal fired
        assert req.url.host == "synthetic.invalid"
        connections.append(req.url.path)
        applies = not fired and len(connections) == at
        if applies:
            fired = True
            if fault == "connect":
                raise httpx.ConnectTimeout("synthetic before sending")
        request_id = UUID(req.headers["x-client-request-id"])
        with session_factory()() as db:
            row = db.scalar(select(PaidAttempt).where(PaidAttempt.client_request_id == request_id))
            assert row is not None and row.send_consumed_at is not None
            assert db.get(PaidStep, row.step_id).operation_id == queue.current_execution.get().id
        sent.append(request_id)
        if applies and fault == "lost":
            raise httpx.ReadTimeout("synthetic reply lost")
        if applies and fault == "lease_after":
            expire(operation)
        return replies(kind, req)

    def transport(*, retries):
        assert retries == 0
        if fault == "lease_before":
            expire(operation)
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return sent, connections


def reconcile_received_request(request_id):
    """Attach verified synthetic billing evidence without changing the domain outcome."""
    with session_factory()() as db:
        attempt_id = db.scalar(
            select(PaidAttempt.id).where(PaidAttempt.client_request_id == request_id)
        )
    assert attempt_id is not None
    assert (
        queue_store.record_receipt(
            attempt_id,
            "financial_only",
            {"amount": "0.25", "currency": "RUB", "cost_kind": "synthetic_reconciliation"},
        )
        == "recorded"
    )


def due(operation):
    with session_factory().begin() as db:
        db.get(BackgroundJob, operation).available_at = queue.db_now(db) - timedelta(seconds=1)


def status(api, path):
    response = api.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def assert_result(api, path, kind):
    data = status(api, path)
    assert data["operation"]["state"] == "done"
    if kind == "signal":
        assert data["status"] == "ready" and data["level"] == "green" and data["model"] == "decider"
    elif kind == "index":
        assert data["index_status"] == "ok"
        with session_factory()() as db:
            rows = db.scalars(
                select(KnowledgeChunk).where(KnowledgeChunk.item_id == UUID(data["id"]))
            ).all()
        assert len(rows) == data["chunks_count"] and all(c.model == "vectors" for c in rows)
    else:
        assert data["status"] == "done"
        if kind == "understanding":
            assert data["card"]["known_facts"][0]["refs"][0]["quote_found"]
        elif kind == "lab":
            assert data["pass_count"] == len(SUITE)
        elif kind == "validation":
            assert data["model"] == "final" and data["critical_count"] == 0
        elif kind == "monitor":
            assert data["model"] == "reviewer"
    return data


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("fault", ["success", "connect", "lost", "lease_before", "lease_after"])
def test_analytics_delivery(runtime, client_for, monkeypatch, rss, kind, fault):
    api = client_for("editor@example.invalid", ["editor"])
    job, path, expected = start(api, kind, runtime, monkeypatch, net=rss)
    sent, connections = instrument(monkeypatch, kind, job, fault)
    jobs.execute_job(job)
    if fault == "success":
        assert len(sent) == expected
    elif fault == "connect":
        assert len(sent) == 0 and len(connections) == 1
        assert read(job).state == "retry"
        due(job)
        jobs.execute_job(job)
        assert len(sent) == expected and len(connections) == expected + 1
    elif fault == "lost":
        assert len(sent) == 1 and read(job).state == "unknown"
        jobs.maintenance()
        for _ in range(3):
            jobs.execute_job(job)
            view = status(api, path)
            assert view["operation"]["state"] == "unknown"
        assert len(sent) == 1
        return
    elif fault == "lease_before":
        assert len(sent) == len(connections) == 0
        jobs.maintenance()
        assert read(job).state == "unknown"
        jobs.execute_job(job)
        assert not sent
        return
    else:
        assert len(sent) == 1 and read(job).state == "running"
        assert status(api, path)["operation"]["state"] == "running"
        jobs.maintenance()
        assert read(job).state == "retry"
        due(job)
        jobs.execute_job(job)
        assert len(sent) == expected  # An accepted response from the previous worker was reused.
    assert_result(api, path, kind)
    for _ in range(3):
        jobs.execute_job(job)
    assert len(sent) == expected


@pytest.mark.parametrize("kind", ["lab", "index", "understanding"])
def test_partial_unknown_child_reuses_only_confirmed_steps(runtime, client_for, monkeypatch, kind):
    api = client_for("editor@example.invalid", ["editor"])
    parent, path, expected = start(api, kind, runtime, monkeypatch, long=True)
    sent, _ = instrument(monkeypatch, kind, parent, "lost", at=2)
    jobs.execute_job(parent)
    before = status(api, path)
    assert len(sent) == 2 and before["operation"]["state"] == "unknown"
    assert not before["operation"]["can_authorize_retry"]
    jobs.execute_job(parent)
    assert len(sent) == 2
    headers = {**api._h(), "Idempotency-Key": str(uuid4())}
    retry_url = f"/api/v1/jobs/{parent}/retry"
    payload = {
        "expected_revision": before["operation"]["revision"],
        "acknowledge_possible_charge": True,
        "reason": "Повтор для синтетической сверки",
    }
    denied = api.c.post(retry_url, headers=headers, json=payload)
    assert denied.status_code == 409
    assert denied.json()["error"]["details"]["reason_code"] == "ai_budget_uncertain"
    assert len(sent) == 2
    with session_factory()() as db:
        assert db.scalar(select(BackgroundJob.id).where(BackgroundJob.parent_id == parent)) is None
    reconcile_received_request(sent[-1])
    before = status(api, path)
    assert before["operation"]["state"] == "unknown"
    assert before["operation"]["can_authorize_retry"]
    payload["expected_revision"] = before["operation"]["revision"]
    response = api.c.post(retry_url, headers=headers, json=payload)
    assert response.status_code == 202, response.text
    child = UUID(response.json()["operation_id"])
    jobs.execute_job(child)
    result = assert_result(
        api,
        response.json()["status_url"].removeprefix("/api/v1")
        if not response.json()["status_url"].startswith("/api/v1")
        else response.json()["status_url"],
        kind,
    )
    assert result["operation"]["id"] == str(child)
    assert read(parent).state == "unknown" and len(sent) == expected + 1
    with session_factory()() as db:
        child_steps = db.scalars(select(PaidStep).where(PaidStep.operation_id == child)).all()
        assert sum(step.reused_from_step_id is not None for step in child_steps) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "job.retry_authorized",
                    AuditEvent.entity_id == str(child),
                )
            )
            == 1
        )


def test_concurrent_analytics_execution_does_not_duplicate_send(runtime, client_for, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    job, path, _ = start(api, "validation", runtime, monkeypatch)
    arrived, release = Event(), Event()
    sent = []

    def send(req):
        sent.append(req)
        arrived.set()
        assert release.wait(15)
        return replies("validation", req)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(send))
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(jobs.execute_job, job)
        try:
            assert arrived.wait(15)
            jobs.execute_job(job)
            assert len(sent) == 1
        finally:
            release.set()
        pending.result(timeout=15)
    report = assert_result(api, path, "validation")
    with session_factory()() as db:
        events = db.scalars(
            select(AuditEvent).where(
                AuditEvent.action == "persona.validation_done",
                AuditEvent.details["run_id"].astext == report["id"],
            )
        ).all()
        assert len(events) == 1 and events[0].details["actual_model"] == "final"
    assert len(sent) == 1


def test_execution_without_paid_context_cannot_send(runtime, client_for, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    job, _, _ = start(api, "validation", runtime, monkeypatch)

    def unexpected(*args, **kwargs):
        raise AssertionError("Provider must be unreachable without paid context")

    monkeypatch.setattr(httpx, "post", unexpected)
    monkeypatch.setattr(httpx, "HTTPTransport", unexpected)
    with queue.claim(job) as execution:
        assert execution
        assert paid_steps.current_paid_step() is None
        with pytest.raises(queue.LeaseLost):
            validation.execute(read(job).domain_id)
        with session_factory().begin() as db:
            queue.finish(db, job, execution.token, "failed", "operation_failed")


@pytest.mark.parametrize("kind", ["validation", "lab", "signal"])
def test_invalid_paid_output_never_creates_success(runtime, client_for, monkeypatch, kind):
    api = client_for("editor@example.invalid", ["editor"])
    job, path, _ = start(api, kind, runtime, monkeypatch)
    sent = []

    def provider(req):
        sent.append(req)
        model = json.loads(req.content)["model"]
        if kind == "validation":
            body = {
                "issues": [
                    {
                        "severity": "critical",
                        "kind": "contradiction",
                        "title": "Несовместимые сведения",
                        "explanation": "Тестовая проверка",
                        "field_paths": ["nonexistent.field"],
                    }
                ]
            }
        elif kind == "lab":
            body = {"answers": SIM["answers"][:-1]}
        else:
            return httpx.Response(200, json={"model": model, "answers": {}})
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": json.dumps(body)}}],
            },
        )

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(provider))
    jobs.execute_job(job)
    jobs.execute_job(job)
    view = status(api, path)
    assert read(job).reason_code == "invalid_result" and view["operation"]["state"] == "failed"
    assert len(sent) == 1
    if kind == "signal":
        assert view["level"] == "error"
    else:
        property_name = "issues" if kind == "validation" else "results"
        assert view["status"] == "failed" and view[property_name] == []


def test_result_does_not_apply_to_changed_passport(runtime, client_for, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    job, path, _ = start(api, "validation", runtime, monkeypatch)
    root = path.split("/validations/")[0]
    draft_id = api.get(root).json()["draft_version"]["id"]
    draft_url = f"{root}/versions/{draft_id}"
    calls = []

    def provider(req):
        calls.append(req)
        draft = api.get(draft_url).json()
        passport = draft["passport"]
        age = passport["sections"]["legend"]["fields"]["age_range"]
        age.update(value="около 45 лет", certainty="defined")
        assert (
            api.put(
                draft_url,
                json={
                    "passport": passport,
                    "expected_revision": draft["revision"],
                },
            ).status_code
            == 200
        )
        assert api.get(draft_url).json()["content_hash"] != draft["content_hash"]
        return replies("validation", req)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(provider))
    jobs.execute_job(job)
    assert len(calls) == 1 and status(api, path)["status"] != "done"
    expire(job)
    jobs.maintenance()
    due(job)
    jobs.execute_job(job)
    assert read(job).state == "failed" and read(job).reason_code == "input_changed"
    report = status(api, path)
    assert report["status"] == "failed" and not report["is_current"] and len(calls) == 1
    with session_factory()() as db:
        assert (
            db.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.action == "persona.validation_done",
                    AuditEvent.details["run_id"].astext == report["id"],
                )
            )
            is None
        )


def test_lab_explanations_are_a_distinct_paid_step(runtime, client_for, monkeypatch):
    api = client_for("editor@example.invalid", ["editor"])
    job, path, total = start(api, "lab", runtime, monkeypatch)
    sent = []

    def provider(req):
        sent.append(req.url.path)
        model = json.loads(req.content)["model"]
        if req.url.path.endswith("/decisions") and len(sent) == 2:
            return httpx.Response(
                200,
                json={
                    "model": model,
                    "answers": {"verdict": {"choice": "warning"}},
                    "usage": {"cost_rub": 0.25},
                },
            )
        if model == "reviewer":
            return httpx.Response(
                200,
                json={
                    "model": model,
                    "usage": {"cost_rub": 0.25},
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "items": [
                                            {
                                                "case_key": SUITE[0].key,
                                                "explanation": "Нужна проверка.",
                                            }
                                        ]
                                    }
                                )
                            }
                        }
                    ],
                },
            )
        return replies("lab", req)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(provider))
    jobs.execute_job(job)
    jobs.execute_job(job)
    report = status(api, path)
    assert report["status"] == "done" and report["warning_count"] == 1
    assert report["results"][0]["explanation"] == "Нужна проверка."
    assert len(sent) == total + 1 and sent.count("/v1/chat/completions") == 2
    with session_factory()() as db:
        units = set(db.scalars(select(PaidStep.unit_key).where(PaidStep.operation_id == job)))
    assert units == {"simulation", "judge", *(case.key for case in SUITE)}


@pytest.mark.parametrize("adapter", ["client", "decisions", "embeddings"])
def test_adapter_can_be_imported_before_worker(adapter):
    subprocess.run([sys.executable, "-B", "-c", f"import app.ai.{adapter}"], check=True)


def run_reply(client_for, runtime, monkeypatch, kind, usage):
    api = client_for("receipt@example.invalid", ["editor"])
    operation, path, _ = start(api, kind, runtime, monkeypatch)
    sends = []

    def receive(request):
        assert request.url.host == "synthetic.invalid"
        sends.append(UUID(request.headers["x-client-request-id"]))
        if usage is None:
            raise httpx.ReadTimeout("Synthetic lost response")
        original = replies(kind, request).text
        # Replace the fixture's cost object before parsing so that precision
        # and non-finite values reach the adapter exactly as sent on the wire.
        content = original.replace('"usage":{"cost_rub":0.25}', '"usage":' + usage)
        assert content != original
        return httpx.Response(200, headers={"x-request-id": "synthetic"}, content=content)

    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(receive)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    jobs.execute_job(operation)
    jobs.execute_job(operation)
    assert len(sends) == 1
    with session_factory()() as db:
        attempt_id = db.scalar(
            select(PaidAttempt.id).where(PaidAttempt.client_request_id == sends[0])
        )
    assert attempt_id is not None
    return api, operation, path, attempt_id, sends


@pytest.mark.parametrize("kind", ["validation", "signal", "index"])
@pytest.mark.parametrize(
    ("usage", "amount"),
    [
        ('{"cost_rub":0}', "0"),
        ('{"cost_rub":1.25}', "1.25"),
        ('{"cost_rub":0.000000000001}', "0.000000000001"),
        ('{"cost_rub":0.0000000000010}', "0.000000000001"),
        ('{"cost_rub":1000000000000}', "1000000000000"),
        ("{}", None),
        ('{"cost_rub":null}', None),
        ('{"cost_rub":-1}', None),
        ('{"cost_rub":"1.25"}', None),
        ('{"cost_rub":true}', None),
        ('{"cost_rub":1e-13}', None),
        ('{"cost_rub":1.0000000000000001}', None),
        ('{"cost_rub":1e-400}', None),
        ('{"cost_rub":10000000000000}', None),
        ('{"cost_rub":1e400}', None),
        ('{"cost_rub":NaN}', None),
        ('{"cost_rub":Infinity}', None),
        ('{"cost_rub":-Infinity}', None),
        ('{"cost_rub":{"invalid":NaN}}', None),
        ('{"cost":Infinity}', None),
    ],
)
def test_price_does_not_control_result_validity(
    client_for, runtime, monkeypatch, kind, usage, amount
):
    api, _, path, attempt_id, sends = run_reply(client_for, runtime, monkeypatch, kind, usage)
    assert status(api, path)["operation"]["state"] == "done"
    expected = Decimal(amount) if amount is not None else None
    with session_factory()() as db:
        attempt = db.get(PaidAttempt, attempt_id)
        receipt = db.scalars(select(PaidReceipt).where(PaidReceipt.attempt_id == attempt_id)).one()
        trace = db.get(AiRun, attempt_id)
        assert receipt.outcome == attempt.state == "confirmed_result"
        assert attempt.amount == expected
        assert attempt.currency == ("RUB" if expected is not None else None)
        assert attempt.cost_kind == ("provider_reported" if expected is not None else None)
        assert receipt.evidence.get("amount") == amount
        assert trace.status == "ok"
        assert trace.cost_rub == (float(expected) if expected is not None else None)
        assert attempt.ai_run_id == trace.id
        stored = queue_store.read_result(receipt.evidence["result_ref"])
        if expected is None:
            assert "cost_rub" not in stored["usage"]
    assert len(sends) == 1


@pytest.mark.parametrize("kind", ["validation", "signal", "index"])
@pytest.mark.parametrize("lost", [False, True])
def test_late_price_does_not_reopen_or_resend(client_for, runtime, monkeypatch, kind, lost):
    api, operation, path, attempt_id, sends = run_reply(
        client_for, runtime, monkeypatch, kind, None if lost else '{"cost_rub":1e-13}'
    )
    expected_job = "unknown" if lost else "done"
    expected_attempt = "unknown" if lost else "confirmed_result"
    assert status(api, path)["operation"]["state"] == expected_job
    evidence = {"amount": "0", "currency": "RUB", "cost_kind": "synthetic_reconciliation"}
    assert queue_store.record_receipt(attempt_id, "financial_only", evidence) == "recorded"
    assert queue_store.record_receipt(attempt_id, "financial_only", evidence) == "already_recorded"
    jobs.execute_job(operation)
    assert status(api, path)["operation"]["state"] == expected_job
    with session_factory()() as db:
        attempt = db.get(PaidAttempt, attempt_id)
        trace = db.get(AiRun, attempt_id)
        assert attempt.state == expected_attempt and attempt.amount == Decimal(0)
        if lost:
            assert trace is None
        else:
            assert trace.cost_rub is None
    assert len(sends) == 1
