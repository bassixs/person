"""Cross-check E040-H on a fresh disposable PostgreSQL 0010 with a counted HTTP fake."""

import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path.cwd()))
from app import job_queue as jobs
from app import queue_store as store
from app.ai import paid_steps as paid
from app.config import get_settings
from app.db import session_factory
from app.errors import ApiError
from app.models import (
    AiRun,
    BackgroundJob,
    PaidAttempt,
    QueueControl,
    QueueEpoch,
)
from tests.test_e040_store import enqueue, expire, read, spec

settings = get_settings()
url = make_url(settings.database_url)
assert settings.app_env == "test" and not settings.llm_api_key
assert url.host in ("localhost", "127.0.0.1") and url.database == "e040h_backend"
settings.queue_execution_enabled = True
with session_factory().begin() as db:
    assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 0
    epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic H acceptance")
    db.add(epoch)
    db.flush()
    gate = db.get(QueueControl, 1)
    gate.mode, gate.epoch_id = "open", epoch.id
    settings.queue_runtime_epoch = epoch.id

request = paid.PaidRequest("https://fake.invalid/chat", "fixture", {"model": "exact"}, 3, "H", "1")


def context(owner, unit="a"):
    return paid.PaidStepContext(owner.id, owner.token, "check", unit, store, store)


def invoke(ctx):
    return paid.execute_paid_step(ctx, request, lambda data: data["value"])


def fake(handler):
    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(handler)

    return patch.object(httpx, "HTTPTransport", transport)


def attempt_for(http_request):
    cid = UUID(http_request.headers["X-Client-Request-Id"])
    with session_factory()() as db:
        row = db.execute(
            select(PaidAttempt).where(PaidAttempt.client_request_id == cid)
        ).scalar_one()
        assert row.state == "possibly_sent"
        return row


def ok(model="exact", cost=None):
    return httpx.Response(
        200,
        json={
            "id": "r1",
            "model": model,
            "value": "ok",
            "usage": {} if cost is None else {"cost_rub": cost},
        },
    )


def finish(owner):
    with session_factory().begin() as db:
        jobs.finish(db, owner.id, owner.token, "done")


job = enqueue(spec())
calls = []
entered, release = Event(), Event()


def delayed(http_request):
    attempt = attempt_for(http_request)
    calls.append(attempt)
    entered.set()
    assert release.wait(15)
    return ok()


with jobs.claim(job) as owner, fake(delayed), ThreadPoolExecutor(1) as pool:
    ctx = context(owner)
    future = pool.submit(invoke, ctx)
    try:
        assert entered.wait(10)
        step = calls[0].step_id
        blocked = store.reserve(step, owner.token)
        assert blocked == {
            "status": "blocked",
            "attempt_id": None,
            "client_request_id": None,
        }
        with pytest.raises(paid.PaidStepStopped, match="payment_outcome_unknown"):
            invoke(ctx)
        assert len(calls) == 1
    finally:
        release.set()
    assert future.result(timeout=15) == "ok"
    assert store.reserve(step, owner.token)["status"] == "reused"
    assert store.read_result(store.load(step)["result_ref"])["model"] == "exact"
    assert invoke(ctx) == "ok" and len(calls) == 1
    finish(owner)
with session_factory()() as db:
    assert db.get(PaidAttempt, calls[0].id).amount is None
    assert db.get(AiRun, calls[0].id).cost_rub is None
assert read(job).state == "done"
print(
    "PASS committed reservation, concurrent loser, protected reuse, done; sends=1; both costs NULL",
    flush=True,
)

job = enqueue(spec())
lost = []


def timeout(http_request):
    lost.append(attempt_for(http_request))
    raise httpx.ReadTimeout("synthetic")


with jobs.claim(job) as owner, fake(timeout):
    with pytest.raises(paid.PaidStepStopped, match="payment_outcome_unknown"):
        invoke(context(owner))
    assert read(job).state == "unknown"
    for _ in range(3):
        assert store.reserve(lost[0].step_id, owner.token)["status"] == "lost_lease"
        with pytest.raises((jobs.LeaseLost, paid.PaidStepStopped)) as stopped:
            invoke(context(owner))
        if isinstance(stopped.value, paid.PaidStepStopped):
            assert stopped.value.reason_code == "lost_lease"
with fake(timeout):
    for _ in range(3):
        assert jobs.recover(job, domain_committed=lambda *_: False) is None
        with jobs.claim(job) as next_owner:
            assert next_owner is None
assert len(lost) == 1
assert (
    store.record_receipt(
        lost[0].id,
        "financial_only",
        {"amount": "1.25", "currency": "RUB", "cost_kind": "synthetic"},
    )
    == "recorded"
)
assert read(job).state == "unknown"
with session_factory()() as db:
    assert db.get(PaidAttempt, lost[0].id).amount == Decimal("1.25")
print(
    "PASS lost response and redispatch; sends=1; late receipt; still unknown",
    flush=True,
)

rev = read(job).revision
barrier = Barrier(2, timeout=10)


def authorize(actor):
    barrier.wait()
    try:
        with session_factory().begin() as db:
            return jobs.authorize_retry(
                db,
                job,
                jobs.Intent(actor, uuid4(), "a" * 64),
                rev,
                "Synthetic explicit consent",
                True,
                lambda _: uuid4(),
            ).id
    except ApiError as exc:
        return exc.code


with ThreadPoolExecutor(2) as pool:
    winners = list(pool.map(authorize, [uuid4(), uuid4()]))
assert sum(isinstance(x, UUID) for x in winners) == 1 and "retry_already_authorized" in winners
with session_factory()() as db:
    assert (
        db.scalar(
            select(func.count()).select_from(BackgroundJob).where(BackgroundJob.parent_id == job)
        )
        == 1
    )
print(
    "PASS concurrent consent; one child; one retry_already_authorized; no send",
    flush=True,
)

job = enqueue(spec())
late = []
entered, release = Event(), Event()


def late_reply(req):
    late.append(attempt_for(req))
    entered.set()
    assert release.wait(20)
    return ok(cost=1.5)


with fake(late_reply), ThreadPoolExecutor(1) as pool:
    with jobs.claim(job) as owner:
        ctx = context(owner)
        pending = pool.submit(invoke, ctx)
        assert entered.wait(10)
        expire(job)
    try:
        assert jobs.recover(job, domain_committed=lambda *_: False) == "unknown"
    finally:
        release.set()
    with pytest.raises(paid.PaidStepStopped, match="lost_lease"):
        pending.result(timeout=15)
    with pytest.raises(jobs.LeaseLost):
        finish(owner)
assert read(job).state == "unknown" and len(late) == 1
with session_factory()() as db:
    assert db.get(PaidAttempt, late[0].id).amount == Decimal("1.5")
print(
    "PASS late result after recovery; receipt persisted; stale apply rejected; sends=1",
    flush=True,
)

for model in ("alias", None):
    job = enqueue(spec())
    seen = []

    def wrong(req, seen=seen, model=model):
        seen.append(attempt_for(req))
        return ok(model=model, cost=0)

    with fake(wrong), jobs.claim(job) as owner:
        with pytest.raises(paid.PaidStepStopped, match="model_mismatch"):
            invoke(context(owner))
        with pytest.raises(paid.PaidStepStopped):
            invoke(context(owner))
        with session_factory().begin() as db:
            jobs.finish(db, job, owner.token, "failed", "model_mismatch")
    assert len(seen) == 1 and read(job).state == "failed"
print("PASS wrong/missing actual model; one send per operation; no fallback", flush=True)

# Exercise the dispatch boundary: the DB lease expires while the HTTP client is being built.
# Only the clock boundary is injected. Store, advisory locks, tokens and adapter are genuine.
job = enqueue(spec())
observed = []


def accept(req):
    observed.append(attempt_for(req))
    return ok()


def setup_transport(*, retries):
    expire(job)
    return httpx.MockTransport(accept)


with jobs.claim(job) as owner, patch.object(httpx, "HTTPTransport", setup_transport):
    with pytest.raises((paid.PaidStepStopped, jobs.LeaseLost)):
        invoke(context(owner))
    with pytest.raises(jobs.LeaseLost):
        finish(owner)
print("PRE_HTTP_EXPIRY sends_after_expiry=", len(observed), flush=True)
assert not observed, "expired worker reached provider after reservation, before HTTP dispatch"
