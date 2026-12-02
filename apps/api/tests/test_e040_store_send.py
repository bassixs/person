"""E040-H-01: one PostgreSQL-backed check at the paid transport boundary."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from socket import socket
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app import job_queue as queue
from app import queue_store as ledger
from app.config import get_settings
from app.db import get_engine, session_factory
from app.models import BackgroundJob, PaidAttempt, QueueControl, QueueEpoch, QueueScope
from tests.test_e040_store import TEST_QUOTE, enqueue, expire, prepare, read, spec
from tests.test_e040_store import opened as opened

pytestmark = pytest.mark.usefixtures("opened")


@pytest.fixture
def reserved():
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        assert owner is not None
        step = prepare(job_id, owner)
        reservation = ledger.reserve(step, owner.token, quote=TEST_QUOTE)
        assert reservation["status"] == "reserved"
        yield (
            owner,
            step,
            (job_id, owner.token, reservation["attempt_id"], reservation["client_request_id"]),
        )


def get_attempt(attempt_id):
    with session_factory()() as db:
        return db.get(PaidAttempt, attempt_id)


def test_confirm_is_committed_before_transport_and_cannot_be_reused(reserved):
    owner, step, args = reserved
    calls = []

    def receive(request):
        assert request.headers["X-Client-Request-Id"] == str(args[3])
        attempt = get_attempt(args[2])
        assert attempt.state == "possibly_sent"
        assert attempt.send_consumed_at is not None
        calls.append(request)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        request = client.build_request(
            "POST", "https://fake.invalid/chat", headers={"X-Client-Request-Id": str(args[3])}
        )
        assert ledger.confirm_send(*args)
        assert client.send(request).status_code == 200
        assert not ledger.confirm_send(*args)
    assert len(calls) == 1
    assert ledger.reserve(step, owner.token, quote=TEST_QUOTE)["status"] == "blocked"
    with session_factory()() as db:
        count = db.scalar(
            select(func.count()).select_from(PaidAttempt).where(PaidAttempt.step_id == step)
        )
        assert count == 1


def test_expired_lease_during_transport_setup_stops_before_send(reserved):
    owner, step, args = reserved
    calls = []

    def prepare_transport():
        expire(owner.id)
        return httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200))

    with httpx.Client(transport=prepare_transport()) as client:
        request = client.build_request("POST", "https://fake.invalid/chat")
        if ledger.confirm_send(*args):
            client.send(request)
    assert not calls
    assert get_attempt(args[2]).send_consumed_at is None
    assert ledger.reserve(step, owner.token, quote=TEST_QUOTE)["status"] == "lost_lease"


def test_reservation_cannot_be_used_for_other_operation_or_request(reserved):
    _, _, args = reserved
    other_job = enqueue(spec())
    with queue.claim(other_job) as other:
        assert not ledger.confirm_send(other.id, other.token, args[2], args[3])
    assert not ledger.confirm_send(args[0], args[1], uuid4(), args[3])
    assert not ledger.confirm_send(*args[:3], uuid4())
    assert ledger.confirm_send(*args)


@pytest.mark.parametrize(
    "change", ["token", "epoch", "attempt", "state", "blocked_scope", "draining"]
)
def test_changed_ownership_or_reservation_is_rejected(reserved, change):
    owner, _, args = reserved
    token = owner.token
    with session_factory().begin() as db:
        job = db.get(BackgroundJob, owner.id)
        if change == "token":
            token = uuid4()
            job.claim_token = token
        elif change == "epoch":
            epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic replacement epoch")
            db.add(epoch)
            db.flush()
            db.get(QueueControl, 1).epoch_id = epoch.id
            # Even a replacement job epoch must not validate a reservation from the old epoch.
            job.epoch_id = epoch.id
        elif change == "attempt":
            job.attempt += 1
        elif change == "state":
            attempt = db.get(PaidAttempt, args[2])
            attempt.state = "confirmed_error"
        elif change == "blocked_scope":
            blocker = enqueue(spec())
            db.get(QueueScope, (job.kind, job.scope_key)).blocked_operation_id = blocker
        else:
            db.get(QueueControl, 1).mode = "draining"
    assert not ledger.confirm_send(*args)
    assert not ledger.confirm_send(owner.id, token, *args[2:])
    assert get_attempt(args[2]).send_consumed_at is None


def test_lost_advisory_lock_blocks_even_unexpired_reservation():
    job = enqueue(spec())
    with queue.claim(job) as owner:
        step = prepare(job, owner)
        attempt = ledger.reserve(step, owner.token, quote=TEST_QUOTE)
    assert not ledger.confirm_send(
        job, owner.token, attempt["attempt_id"], attempt["client_request_id"]
    )
    assert get_attempt(attempt["attempt_id"]).send_consumed_at is None


def test_two_callers_get_only_one_transport_admission(reserved):
    _, _, args = reserved
    ready = Barrier(2, timeout=10)

    def confirm(_):
        ready.wait()
        return ledger.confirm_send(*args)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, range(2))) == [False, True]
    assert not ledger.confirm_send(*args)


def test_database_outage_fails_closed(reserved, monkeypatch):
    _, _, args = reserved
    with socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        host, port = unavailable.getsockname()
        url = make_url(get_settings().database_url).set(host=host, port=port)
        engine = create_engine(url, connect_args={"connect_timeout": 2})
        try:
            with monkeypatch.context() as patch:
                patch.setattr(ledger, "session_factory", lambda: sessionmaker(bind=engine))
                assert not ledger.confirm_send(*args)
        finally:
            engine.dispose()
    attempt = get_attempt(args[2])
    assert attempt.state == "possibly_sent"
    assert attempt.send_consumed_at is None


def test_lost_commit_acknowledgment_does_not_retry_or_send(reserved, monkeypatch):
    _, _, args = reserved
    factory = sessionmaker(bind=get_engine())

    @event.listens_for(factory, "after_commit")
    def lose_acknowledgment(_session):
        raise OperationalError(None, None, RuntimeError("Synthetic lost commit acknowledgment"))

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "session_factory", lambda: factory)
        assert not ledger.confirm_send(*args)
    assert get_attempt(args[2]).send_consumed_at is not None
    assert not ledger.confirm_send(*args)


@pytest.mark.parametrize("consumed", [False, True])
def test_recovery_preserves_unknown_and_accepts_late_receipt(consumed):
    job = enqueue(spec())
    with queue.claim(job) as owner:
        step = prepare(job, owner)
        sent = ledger.reserve(step, owner.token, quote=TEST_QUOTE)
        args = job, owner.token, sent["attempt_id"], sent["client_request_id"]
        if consumed:
            assert ledger.confirm_send(*args)
        expire(job)
        assert not ledger.confirm_send(*args)
    assert queue.recover(job, domain_committed=lambda *_: False) == "unknown"
    assert not ledger.confirm_send(*args)
    with queue.claim(job) as duplicate:
        assert duplicate is None
    assert get_attempt(args[2]).amount is None
    if consumed:
        receipt = {"amount": "1.5", "currency": "RUB", "cost_kind": "fixture_provider"}
        assert ledger.record_receipt(args[2], "financial_only", receipt) == "recorded"
        assert get_attempt(args[2]).amount == Decimal("1.5")
    assert read(job).state == "unknown"
    assert not ledger.confirm_send(*args)
