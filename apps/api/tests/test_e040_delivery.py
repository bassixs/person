"""E040-10B API and recovery tests on PostgreSQL, with an imitated broker."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app import job_queue as queue
from app import jobs, queue_store
from app.celery_app import app as celery
from app.config import get_settings
from app.db import session_factory
from app.integrations import queue as diagnosis
from app.models import (
    BackgroundJob,
    KnowledgeItem,
    MonitorRun,
    Persona,
    QueueControl,
    QueueEpoch,
    QueueRetryAuthorization,
    TopicMonitorSettings,
    ValidationRun,
)
from app.services import monitoring, validation
from scripts import queue_cutover
from tests.test_e040_store import TEST_QUOTE, expire, read, spec


@pytest.fixture(autouse=True)
def no_inline(monkeypatch):
    monkeypatch.delenv("E040_LEGACY_TEST_INLINE", raising=False)
    monkeypatch.setattr(validation, "llm_configured", lambda: True)


@pytest.fixture
def broker(monkeypatch):
    sent = []

    def publish(op):
        sent.append(str(op))
        with session_factory()() as db:
            assert db.get(BackgroundJob, op) is not None

    monkeypatch.setattr(jobs, "send_uuid", publish)
    return sent


@pytest.fixture
def opened(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "queue_execution_enabled", True)
    monkeypatch.setattr(s, "ai_monthly_budget_rub", Decimal("100"))
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic release")
        db.add(epoch)
        db.flush()
        gate.mode, gate.epoch_id = "open", epoch.id
    yield epoch.id
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "closed", None


def persona(client):
    response = client.post("/api/v1/personas", json={"display_name": "Тест"})
    assert response.status_code == 201, response.text
    return response.json()


def post(client, path, payload=None, *, key=None):
    headers = client._h()
    if key is not None:
        headers["Idempotency-Key"] = str(key)
    return client.c.post(path, headers=headers, json=payload)


def ledger_attempt(job_id):
    with queue.claim(job_id) as owner:
        step = queue_store.prepare(
            job_id, owner.token, "check", "fixture", "a" * 64, "model", "fake"
        )
        result = queue_store.reserve(step, owner.token, quote=TEST_QUOTE)
        assert result["status"] == "reserved"
        return result["attempt_id"]


def test_closed_read_and_start_never_use_legacy_fallback(client_for, broker):
    client = client_for("editor@example.org", ["editor"])
    pid = persona(client)["id"]
    path = f"/api/v1/personas/{pid}"
    assert client.get(f"{path}/consistency").json()["status"] == "unavailable"
    response = post(client, f"{path}/validations", {"kind": "check"})
    assert response.status_code == 503 and response.json()["error"]["code"] == "queue_paused"
    assert client.get(f"{path}/validations").json() == []
    assert not broker


def test_concurrent_start_reuses_same_order_and_exact_uuid(opened, client_for, broker):
    first = client_for("first@example.org", ["editor"])
    second = client_for("second@example.org", ["editor"])
    path = f"/api/v1/personas/{persona(first)['id']}/validations"
    ready = Barrier(2, timeout=10)
    requests = [(first, uuid4()), (second, uuid4())]

    def launch(pair):
        ready.wait()
        return post(pair[0], path, {"kind": "check"}, key=pair[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(launch, requests))
    assert [r.status_code for r in responses] == [202, 202], [r.text for r in responses]
    original, replay = (r.json() for r in responses)
    assert original["id"] == replay["id"]
    op = original["operation"]["id"]
    assert op == replay["operation"]["id"]
    assert broker and set(broker) == {op}
    assert len(first.get(path).json()) == 1
    follow = post(first, path, {"kind": "check"}, key=requests[0][1])
    assert follow.json()["id"] == original["id"]
    changed = post(first, path, {"kind": "final"}, key=requests[0][1])
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "idempotency_conflict"
    with queue.claim(UUID(op)) as owner, session_factory().begin() as db:
        queue.finish(db, owner.id, owner.token, "done")
    assert post(first, path, {"kind": "check"}).json()["error"]["code"] == "intent_key_required"


def test_rollback_sends_zero_and_redis_outage_leaves_accepted_uuid(
    opened, client_for, broker, monkeypatch
):
    with session_factory()() as db:
        rejected = jobs.admit(db, spec()).id
        db.rollback()
    assert read(rejected) is None and broker == []
    client = client_for("editor@example.org", ["editor"])
    path = f"/api/v1/personas/{persona(client)['id']}/validations"
    with monkeypatch.context() as patch:

        def unavailable(*args, **kwargs):
            raise ConnectionError("synthetic unavailable Redis")

        patch.setattr(jobs, "send_uuid", unavailable)
        response = post(client, path, {"kind": "check"}, key=uuid4())
    assert response.status_code == 202, response.text
    job = UUID(response.json()["operation"]["id"])
    assert read(job).dispatched_at is None and job in queue.dispatchable_ids()
    result = jobs.maintenance()
    assert result["dispatched"] == 1 and broker == [str(job)]
    assert read(job).dispatched_at is not None
    assert jobs.maintenance()["dispatched"] == 0


def test_recovery_and_duplicate_delivery_use_original_uuid(opened, client_for, broker, monkeypatch):
    client = client_for("editor@example.org", ["editor"])
    path = f"/api/v1/personas/{persona(client)['id']}/validations"
    data = post(client, path, {"kind": "check"}, key=uuid4()).json()
    job_id, domain_id = UUID(data["operation"]["id"]), UUID(data["id"])
    with queue.claim(job_id):
        with session_factory().begin() as db:
            db.get(ValidationRun, domain_id).status = "running"
        expire(job_id)
    assert jobs.maintenance()["recovered"] == 1
    assert read(job_id).state == "retry"
    assert client.get(path).json()[0]["status"] == "queued"
    with session_factory().begin() as db:
        db.get(BackgroundJob, job_id).available_at = queue.db_now(db) - timedelta(seconds=1)
    observed = []

    def execute(domain):
        observed.append(domain)
        with session_factory().begin() as db:
            run = db.get(ValidationRun, domain)
            run.status, run.finished_at = "done", queue.db_now(db)
            db.flush()
            assert run not in db.dirty
            assert db.get(BackgroundJob, job_id).state == "running"

    monkeypatch.setattr(validation, "execute", execute)
    assert jobs.maintenance()["dispatched"] == 1
    jobs.execute_job(job_id)
    jobs.execute_job(job_id)
    assert observed == [domain_id]
    assert read(job_id).state == "done"
    assert client.get(path).json()[0]["operation"]["state"] == "done"
    assert set(broker) == {str(job_id)}


def test_expired_lease_rolls_back_a_preflushed_domain_result(opened, client_for, broker):
    client = client_for("editor@example.org", ["editor"])
    path = f"/api/v1/personas/{persona(client)['id']}/validations"
    data = post(client, path, {"kind": "check"}, key=uuid4()).json()
    job_id, domain_id = UUID(data["operation"]["id"]), UUID(data["id"])
    with queue.claim(job_id) as execution:
        assert execution is not None
        expire(job_id)
        with pytest.raises(queue.LeaseLost), session_factory().begin() as db:
            run = db.get(ValidationRun, domain_id)
            run.status, run.finished_at = "done", queue.db_now(db)
            db.flush()
    with session_factory()() as db:
        assert db.get(ValidationRun, domain_id).status == "queued"
    assert jobs.maintenance()["recovered"] == 1
    assert read(job_id).state == "retry"


def test_retry_race_keys_rights_and_audit(opened, client_for, broker):
    first = client_for("editor@example.org", ["editor"])
    other = client_for("second@example.org", ["editor"])
    admin = client_for("admin@example.org", ["admin"])
    path = f"/api/v1/personas/{persona(first)['id']}/validations"
    data = post(first, path, {"kind": "check"}, key=uuid4()).json()
    parent = UUID(data["operation"]["id"])
    attempt = ledger_attempt(parent)
    assert queue_store.mark_unknown(attempt, "payment_outcome_unknown") == "recorded"
    view = first.get(path).json()[0]
    assert not view["operation"]["can_authorize_retry"]
    assert view["status"] == "failed"
    assert not admin.get(path).json()[0]["operation"]["can_authorize_retry"]
    assert post(first, path, {"kind": "check"}, key=uuid4()).json()["error"]["code"] == (
        "payment_confirmation_required"
    )
    endpoint = f"/api/v1/jobs/{parent}/retry"
    payload = {
        "expected_revision": view["operation"]["revision"],
        "acknowledge_possible_charge": True,
        "reason": "Сверка",
    }
    assert post(admin, endpoint, payload, key=uuid4()).status_code == 403
    assert (
        first.c.post(endpoint, json=payload, headers={"Idempotency-Key": str(uuid4())}).status_code
        == 403
    )
    assert post(first, endpoint, payload).status_code == 422
    assert post(first, endpoint, payload, key=uuid4()).status_code == 409
    assert (
        queue_store.record_receipt(
            attempt,
            "financial_only",
            {"amount": "0", "currency": "RUB", "cost_kind": "synthetic_reconciliation"},
        )
        == "recorded"
    )
    view = first.get(path).json()[0]
    assert view["operation"]["can_authorize_retry"]
    payload["expected_revision"] = view["operation"]["revision"]
    ready = Barrier(2, timeout=10)
    contenders = [(first, uuid4()), (other, uuid4())]

    def approve(pair):
        ready.wait()
        return post(pair[0], endpoint, payload, key=pair[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, contenders))
    assert sorted(r.status_code for r in results) == [202, 409], [r.text for r in results]
    winner = next(i for i, result in enumerate(results) if result.status_code == 202)
    child, loser = results[winner].json(), results[1 - winner].json()["error"]
    assert loser["code"] == "retry_already_authorized"
    assert loser["details"]["status_url"] == child["status_url"]
    replay = post(contenders[winner][0], endpoint, payload, key=contenders[winner][1])
    assert replay.json() == child
    assert read(parent).state == "unknown"
    with session_factory()() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(QueueRetryAuthorization)
                .where(QueueRetryAuthorization.parent_id == parent)
            )
            == 1
        )


def test_first_enable_holds_history_and_an_old_snapshot_needs_external_epoch(
    client_for, make_user, broker, monkeypatch
):
    editor = client_for("editor@example.org", ["editor"])
    admin = make_user("admin@example.org", ["admin"])
    pid = UUID(persona(editor)["id"])
    with session_factory().begin() as db:
        p = db.get(Persona, pid)
        version = p.versions[0]
        run = ValidationRun(
            persona_id=pid,
            version_id=version.id,
            content_hash=version.content_hash,
            kind="check",
            status="running",
        )
        db.add(run)
        db.flush()
        historical = run.id
    epoch = uuid4()
    with session_factory().begin() as db:
        queue_cutover.inventory(db, admin.id, "Synthetic inventory")
    with session_factory().begin() as db:
        queue_cutover.open_epoch(db, admin.id, epoch, "Synthetic external reconciliation")
    with session_factory().begin() as db:
        queue_cutover.open_epoch(db, admin.id, epoch, "Repeated command")
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "queue_execution_enabled", True)
    # The DB is open, but execution stays blocked after restoration without the new external epoch.
    monkeypatch.setattr(settings, "queue_runtime_epoch", uuid4())
    path = f"/api/v1/personas/{pid}/validations"
    shown = editor.get(path).json()[0]
    assert shown["status"] == "running" and shown["operation"]["state"] == "held"
    assert post(editor, path, {"kind": "check"}).json()["error"]["code"] == "queue_paused"
    assert jobs.maintenance()["dispatched"] == 0
    monkeypatch.setattr(settings, "queue_runtime_epoch", epoch)
    assert jobs.maintenance()["dispatched"] == 0
    assert (
        post(editor, path, {"kind": "check"}, key=uuid4()).json()["error"]["code"]
        == "operation_held"
    )
    assert not broker
    with session_factory().begin() as db:
        assert db.get(ValidationRun, historical).status == "running"
        db.get(QueueControl, 1).mode = "closed"


def active_topic(editor):
    topic = editor.post("/api/v1/topics", json={"title": "Тема", "summary": "Описание"}).json()
    tid = topic["id"]
    vid = topic["draft_version"]["id"]
    assert (
        editor.post(f"/api/v1/topics/{tid}/activate", json={"version_id": vid}).status_code == 200
    )
    source = editor.post(
        "/api/v1/sources", json={"name": "Источник", "url": "https://fake.invalid/feed"}
    ).json()
    path = f"/api/v1/topics/{tid}/monitoring"
    assert (
        editor.put(
            path,
            json={
                "enabled": True,
                "source_ids": [source["id"]],
                "frequency": "daily",
            },
        ).status_code
        == 200
    )
    return UUID(tid), path


def test_manual_and_scheduled_monitoring_share_one_run(opened, client_for, broker):
    editor = client_for("editor@example.org", ["editor"])
    tid, path = active_topic(editor)
    ready = Barrier(2, timeout=10)

    def schedule():
        ready.wait()
        return monitoring.tick()

    with ThreadPoolExecutor(max_workers=2) as pool:
        tick = pool.submit(schedule)
        ready.wait()
        manual = post(editor, f"{path}/run", key=uuid4())
        tick.result(timeout=10)
    assert manual.status_code == 202, manual.text
    epoch = manual.json()["operation"]["id"]
    listed = editor.get(f"{path}/runs").json()
    assert [r["operation"]["id"] for r in listed] == [epoch]
    with session_factory()() as db:
        assert (
            db.scalar(
                select(func.count()).select_from(MonitorRun).where(MonitorRun.topic_id == tid)
            )
            == 1
        )
    assert set(broker) == {epoch}


def test_old_monitoring_slot_is_not_caught_up(opened, client_for, broker):
    editor = client_for("editor@example.org", ["editor"])
    tid, path = active_topic(editor)
    with session_factory().begin() as db:
        db.get(TopicMonitorSettings, tid).next_run_at = db.get(
            QueueEpoch, opened
        ).opened_at - timedelta(days=2)
    assert monitoring.tick() == 0
    assert editor.get(f"{path}/runs").json() == []
    assert not broker


def test_index_batch_replay_and_read_projection(opened, client_for, broker, monkeypatch):
    editor = client_for("editor@example.org", ["editor"])
    monkeypatch.setattr(jobs.embeddings, "embeddings_configured", lambda: True)
    response = editor.post(
        "/api/v1/knowledge/texts", json={"title": "Источник", "text": "Текст для индекса"}
    )
    assert response.status_code == 201, response.text
    item = response.json()
    op = UUID(item["operation"]["id"])
    assert item["index_status"] == "pending"
    assert editor.get(f"/api/v1/knowledge/{item['id']}").json()["operation"]["id"] == str(op)
    key = uuid4()
    for _ in range(2):
        r = post(editor, "/api/v1/knowledge/reindex?all=true", key=key)
        assert r.status_code == 200 and r.json() == {"queued": 0}
    assert set(broker) == {str(op)}
    attempt = ledger_attempt(op)
    queue_store.mark_unknown(attempt, "payment_outcome_unknown")
    r = post(editor, "/api/v1/knowledge/reindex?all=true", key=uuid4())
    assert r.status_code == 409 and r.json()["error"]["code"] == "payment_confirmation_required"
    with session_factory()() as db:
        it = db.get(KnowledgeItem, UUID(item["id"]))
        assert it.index_status == "failed" and it.text == "Текст для индекса"


def test_queue_diagnostics_requires_admin_and_both_workers(opened, client_for, broker, monkeypatch):
    admin = client_for("admin@example.org", ["admin"])
    editor = client_for("editor@example.org", ["editor"])
    assert not broker
    endpoint = "/api/v1/integrations/queue/check"
    assert editor.post(endpoint).status_code == 403
    monkeypatch.setattr(diagnosis, "_redis", lambda: True)
    monkeypatch.setattr(diagnosis, "_workers", lambda: {"long"})
    monkeypatch.setattr(diagnosis, "_maintenance_age", lambda: 1)
    r = admin.post(endpoint)
    assert r.status_code == 200 and not r.json()["ok"] and not r.json()["verified"]
    monkeypatch.setattr(diagnosis, "_workers", lambda: {"long", "service"})
    assert admin.post(endpoint).json()["verified"]
    assert admin.get("/api/v1/jobs/status").json()["mode"] == "open"
    assert not broker


def test_real_redis_connection_refusal_preserves_committed_outbox(opened, client_for, monkeypatch):
    from socket import socket

    editor = client_for("editor@example.org", ["editor"])
    path = f"/api/v1/personas/{persona(editor)['id']}/validations"
    with socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        host, port = endpoint.getsockname()
        monkeypatch.setitem(celery.conf, "broker_write_url", f"redis://{host}:{port}/0")
        result = post(editor, path, {"kind": "check"}, key=uuid4())
    assert result.status_code == 202, result.text
    op = UUID(result.json()["operation"]["id"])
    assert read(op).state == "queued"
    assert read(op).dispatched_at is None
