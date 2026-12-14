"""PostgreSQL invariants for E040-10A, without Celery, Redis or external providers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update

from app import job_queue as queue
from app import queue_store as ledger
from app.config import get_settings
from app.db import session_factory
from app.errors import ApiError
from app.models import (
    BackgroundJob,
    PaidAttempt,
    PaidReceipt,
    QueueControl,
    QueueEpoch,
    QueueJobEvent,
    QueueRetryAuthorization,
    ValidationRun,
)

DIGEST = "a" * 64


@pytest.fixture
def opened(monkeypatch):
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_monthly_budget_rub", Decimal("100"))
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic test epoch")
        db.add(epoch)
        db.flush()
        gate.mode, gate.epoch_id = "open", epoch.id
    yield epoch.id
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "closed", None


def spec(kind="validation"):
    domain = uuid4()
    return queue.JobSpec(kind, domain, str(domain), str(domain), DIGEST, "manual")


def enqueue(specification, intent=None):
    with session_factory().begin() as db:
        return queue.enqueue(db, specification, intent).id


def read(operation_id):
    with session_factory()() as db:
        return db.get(BackgroundJob, operation_id)


def prepare(job_id, execution, unit_key="part-1"):
    return ledger.prepare(
        job_id, execution.token, "validation", unit_key, DIGEST, "fixture", "mock"
    )


def expire(job_id):
    with session_factory().begin() as db:
        db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_until=func.clock_timestamp() - timedelta(seconds=1))
        )


def assert_error(code, fn, *args):
    with pytest.raises(ApiError) as exc:
        fn(*args)
    assert exc.value.code == code


def test_outbox_is_visible_only_after_commit_and_replay_uses_same_uuid(opened):
    specification = spec()
    intent = queue.Intent(uuid4(), uuid4(), DIGEST)
    with session_factory()() as db:
        discarded = queue.enqueue(db, specification, intent).id
        assert discarded not in queue.dispatchable_ids()
        db.rollback()
    assert read(discarded) is None

    job_id = enqueue(specification, intent)
    assert job_id in queue.dispatchable_ids()
    assert enqueue(specification, intent) == job_id
    assert enqueue(specification) == job_id
    assert_error(
        "idempotency_conflict", enqueue, specification, replace(intent, fingerprint="b" * 64)
    )

    with queue.claim(job_id) as owner:
        assert owner is not None
        with queue.claim(job_id) as duplicate:
            assert duplicate is None
        with session_factory().begin() as db:
            queue.finish(db, job_id, owner.token, "done")
    with queue.claim(job_id) as duplicate:
        assert duplicate is None
    assert enqueue(specification, intent) == job_id
    assert read(job_id).attempt == 1


def test_simultaneous_domain_orders_and_paid_reservations_have_one_winner(opened):
    specification = spec()
    start = Barrier(2, timeout=10)

    def order(request):
        start.wait()
        return enqueue(replace(specification, domain_id=uuid4()), request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [queue.Intent(uuid4(), uuid4(), DIGEST) for _ in range(2)]
        jobs = list(pool.map(order, requests))
    assert jobs[0] == jobs[1]
    job_id = jobs[0]

    with queue.claim(job_id) as owner:
        step = prepare(job_id, owner)
        assert step == prepare(job_id, owner)
        start.reset()

        def reserve(_):
            start.wait()
            return ledger.reserve(step, owner.token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, range(2)))
        assert {result["status"] for result in results} == {"reserved", "blocked"}
        sent = next(result for result in results if result["status"] == "reserved")
        with session_factory()() as db:
            attempt = db.get(PaidAttempt, sent["attempt_id"])
            assert attempt.state == "possibly_sent"
            assert attempt.client_request_id == sent["client_request_id"]
        assert ledger.reserve(prepare(job_id, owner, "part-2"), owner.token)["status"] == "blocked"


def test_expired_or_disconnected_owner_cannot_send_or_write(opened):
    job = enqueue(spec())
    with queue.claim(job) as owner:
        step = prepare(job, owner)
        assert queue.heartbeat(job, owner.token)
        revision = read(job).revision
        expire(job)
        assert not queue.heartbeat(job, owner.token)
        assert read(job).revision == revision
        assert ledger.reserve(step, owner.token)["status"] == "lost_lease"
        with pytest.raises(queue.LeaseLost), session_factory().begin() as db:
            queue.finish(db, job, owner.token, "done")
        # Expiration alone cannot steal a session advisory lock.
        assert queue.recover(job, domain_committed=lambda *_: False) is None
    job2 = enqueue(spec())
    with queue.claim(job2) as owner2:
        step2 = prepare(job2, owner2)
    assert ledger.reserve(step2, owner2.token)["status"] == "lost_lease"
    assert not queue.heartbeat(job2, owner2.token)
    assert queue.recover(job, domain_committed=lambda *_: False) == "retry"
    with queue.claim(job) as early:
        assert early is None
    with session_factory().begin() as db:
        db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == job)
            .values(available_at=func.clock_timestamp())
        )
    with queue.claim(job) as successor:
        assert successor.attempt == 2 and successor.token != owner.token
        assert ledger.reserve(step, owner.token)["status"] == "lost_lease"


def test_uncertain_charge_stops_automation_and_one_child_inherits_confirmed_steps(
    opened, client_for
):
    api = client_for("editor@example.org", ["editor"])
    data = api.post("/api/v1/personas", json={"display_name": "Очередь"}).json()
    version = data["draft_version"]
    with session_factory().begin() as db:
        run = ValidationRun(
            persona_id=UUID(data["id"]),
            version_id=UUID(version["id"]),
            content_hash=version["content_hash"],
            kind="final",
            status="running",
        )
        db.add(run)
        db.flush()
        specification = replace(spec(), domain_id=run.id)
        job_id = queue.enqueue(db, specification).id

    physical_sends = []
    with queue.claim(job_id) as owner:
        first = prepare(job_id, owner, "confirmed")
        reserved = ledger.reserve(first, owner.token)
        physical_sends.append(reserved["client_request_id"])
        result = ledger.store_result(reserved["attempt_id"], {"answer": "fixture"})
        evidence = {
            **result,
            "actual_model": "fixture",
            "amount": "1.250",
            "currency": "RUB",
            "cost_kind": "provider_reported",
        }
        assert (
            ledger.record_receipt(reserved["attempt_id"], "confirmed_result", evidence)
            == "recorded"
        )
        assert (
            ledger.record_receipt(reserved["attempt_id"], "confirmed_result", evidence)
            == "already_recorded"
        )
        second = prepare(job_id, owner, "uncertain")
        lost = ledger.reserve(second, owner.token)
        physical_sends.append(lost["client_request_id"])
        # Simulate loss of the response and worker, including the unavoidable window before send.
        expire(job_id)

    assert queue.recover(job_id, domain_committed=lambda *_: False) == "unknown"
    for _ in range(3):
        with queue.claim(job_id) as duplicate:
            assert duplicate is None
        assert ledger.reserve(second, owner.token)["status"] == "lost_lease"
        assert queue.recover(job_id, domain_committed=lambda *_: False) is None
    assert physical_sends.count(lost["client_request_id"]) == 1
    assert_error("payment_confirmation_required", enqueue, replace(specification, domain_key="new"))
    with session_factory()() as db:
        assert db.get(ValidationRun, run.id).status == "failed"
        attempt = db.get(PaidAttempt, lost["attempt_id"])
        assert attempt.evidence == {}
        assert attempt.amount is None

    late = {
        "amount": "0.50",
        "currency": "RUB",
        "cost_kind": "manual_invoice",
        "proof_ref": "proof-1",
    }
    assert ledger.record_receipt(lost["attempt_id"], "financial_only", late) == "recorded"
    assert read(job_id).state == "unknown"
    assert_error("payment_confirmation_required", enqueue, specification)

    rev = read(job_id).revision
    intent = queue.Intent(uuid4(), uuid4(), DIGEST)
    race = Barrier(2, timeout=10)

    def authorize(request, wait=True):
        if wait:
            race.wait()
        try:
            with session_factory().begin() as db:
                return queue.authorize_retry(
                    db, job_id, request, rev, "Проверен риск оплаты", True, lambda _: uuid4()
                ).id
        except ApiError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [intent, queue.Intent(uuid4(), uuid4(), DIGEST)]
        outcomes = list(pool.map(authorize, contenders))
    assert outcomes.count("retry_already_authorized") == 1
    winner = next(i for i, result in enumerate(outcomes) if result != "retry_already_authorized")
    child = outcomes[winner]
    assert authorize(contenders[winner], wait=False) == child
    with queue.claim(child) as new_owner:
        inherited = prepare(child, new_owner, "confirmed")
        assert ledger.reserve(inherited, new_owner.token)["status"] == "reused"
        assert ledger.read_result(ledger.load(inherited)["result_ref"]) == {"answer": "fixture"}
        new_step = prepare(child, new_owner, "uncertain")
        assert ledger.reserve(new_step, new_owner.token)["status"] == "reserved"
    with session_factory()() as db:
        assert db.get(QueueRetryAuthorization, job_id).attempt_id == lost["attempt_id"]
        assert db.get(ValidationRun, run.id).status == "failed"
        assert (
            db.scalar(
                select(func.count())
                .select_from(PaidReceipt)
                .where(PaidReceipt.attempt_id == reserved["attempt_id"])
            )
            == 1
        )
        assert db.get(QueueJobEvent, (job_id, 3)).state == "unknown"


def test_closed_mode_held_and_old_epoch_never_dispatch(opened, monkeypatch):
    specification = spec()
    job_id = enqueue(specification)
    with session_factory().begin() as db:
        held = BackgroundJob(
            kind="validation",
            domain_id=uuid4(),
            domain_key="historic",
            scope_key="historic",
            input_digest=DIGEST,
            trigger="legacy",
            admission="inventory",
            state="held",
            reason_code="legacy_held",
        )
        db.add(held)
        db.flush()
    assert held.id not in queue.dispatchable_ids()
    with queue.claim(held.id) as owner:
        assert owner is None
    assert queue.recover(held.id, domain_committed=lambda *_: False) is None
    with session_factory().begin() as db:
        epoch = QueueEpoch(actor_id=uuid4(), reason="New epoch")
        db.add(epoch)
        db.flush()
        db.get(QueueControl, 1).epoch_id = epoch.id
    assert job_id not in queue.dispatchable_ids()
    assert_error("operation_held", enqueue, specification)
    with queue.claim(job_id) as owner:
        assert owner is None
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", False)
    assert queue.dispatchable_ids() == []
    assert_error("queue_paused", enqueue, spec())
    assert read(held.id).state == "held"


def test_retry_budget_conflicting_receipts_and_accounting(opened):
    job_id = enqueue(spec())
    evidence = {"safe_to_retry": True, "amount": 0, "currency": "RUB", "cost_kind": "no_charge"}
    with queue.claim(job_id) as owner:
        step = prepare(job_id, owner)
        sent = [ledger.reserve(step, owner.token)]
        for _ in range(2):
            assert (
                ledger.record_receipt(sent[-1]["attempt_id"], "confirmed_error", evidence)
                == "recorded"
            )
            sent.append(ledger.reserve(step, owner.token))
        assert len({item["client_request_id"] for item in sent}) == 3
        assert (
            ledger.record_receipt(sent[-1]["attempt_id"], "confirmed_error", evidence) == "recorded"
        )
        assert ledger.reserve(step, owner.token)["status"] == "blocked"
        differing_cost = {**evidence, "amount": "12"}
        assert (
            ledger.record_receipt(sent[0]["attempt_id"], "confirmed_error", differing_cost)
            == "reconciliation_required"
        )
        assert (
            ledger.record_receipt(sent[0]["attempt_id"], "confirmed_error", differing_cost)
            == "reconciliation_required"
        )
        assert read(job_id).state == "unknown"
        with pytest.raises(queue.LeaseLost), session_factory().begin() as db:
            queue.finish(db, job_id, owner.token, "done")
    with session_factory()() as db:
        attempt = db.get(PaidAttempt, sent[0]["attempt_id"])
        assert attempt.reconcile_required
        assert attempt.evidence["amount"] == "0"
        assert attempt.amount == 0
        assert (
            db.scalar(
                select(func.count())
                .select_from(PaidReceipt)
                .where(PaidReceipt.attempt_id == attempt.id)
            )
            == 2
        )


def test_domain_write_rolls_back_with_lost_fence(opened):
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        expire(job_id)
        with pytest.raises(queue.LeaseLost), session_factory().begin() as db:
            db.execute(text("UPDATE roles SET title = 'synthetic' WHERE code = 'editor'"))
            queue.finish(db, job_id, owner.token, "done")
    with session_factory()() as db:
        assert db.scalar(text("SELECT title FROM roles WHERE code = 'editor'")) != "synthetic"


def test_scheduled_slot_is_owned_even_if_it_reuses_manual_run(opened):
    manual = spec("monitor")
    job_id = enqueue(manual)
    with session_factory()() as db:
        slot = queue.db_now(db)
    scheduled = replace(manual, domain_id=uuid4(), trigger="schedule", scheduled_for=slot)
    assert enqueue(scheduled) == job_id
    with queue.claim(job_id) as owner, session_factory().begin() as db:
        assert queue.current_execution.get() == owner
        queue.finish(db, job_id, owner.token, "done")
    assert queue.current_execution.get() is None
    assert enqueue(replace(scheduled, domain_id=uuid4())) == job_id
    assert enqueue(replace(scheduled, scheduled_for=slot + timedelta(days=1))) != job_id


def test_draining_keeps_receipts_and_stops_new_external_steps(opened):
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = prepare(job_id, owner)
        sent = ledger.reserve(step, owner.token)
        with session_factory().begin() as db:
            db.get(QueueControl, 1).mode = "draining"
        assert_error("queue_paused", enqueue, spec())
        assert ledger.reserve(step, owner.token)["status"] == "lost_lease"
        assert ledger.record_receipt(sent["attempt_id"], "confirmed_error", {}) == "recorded"
        with session_factory().begin() as db:
            queue.finish(db, job_id, owner.token, "failed", "provider_rejected")
    assert read(job_id).state == "failed"


@pytest.mark.parametrize(
    "issue", [None, "invalid_format", "invalid_json", "schema_violation", "length_limit"]
)
def test_late_invalid_result_receipt_preserves_cost_and_history(opened, issue):
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = prepare(job_id, owner)
        sent = ledger.reserve(step, owner.token)
        attempt_id = sent["attempt_id"]
        assert ledger.confirm_send(job_id, owner.token, attempt_id, sent["client_request_id"])
        ledger.mark_unknown(attempt_id, "provider_response_lost")
    previous = read(job_id).state
    evidence = dict(
        amount="2.5",
        currency="RUB",
        cost_kind="provider_reported",
        error_code="invalid_result",
        safe_to_retry=False,
    )
    if issue:
        evidence.update(
            result_issue=issue, finish_reason="length" if issue == "length_limit" else "stop"
        )
    assert ledger.record_receipt(attempt_id, "confirmed_error", evidence) == "recorded"
    assert ledger.record_receipt(attempt_id, "confirmed_error", evidence) == "already_recorded"
    with session_factory()() as db:
        attempt = db.get(PaidAttempt, attempt_id)
        receipt = db.scalars(select(PaidReceipt).where(PaidReceipt.attempt_id == attempt_id)).one()
        assert attempt.evidence == receipt.evidence == evidence
        assert attempt.amount == Decimal("2.5") and attempt.state == "confirmed_error"
    assert read(job_id).state == previous
    with queue.claim(job_id) as duplicate:
        assert duplicate is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"finish_reason": "Length"},
        {"finish_reason": []},
        {"finish_reason": None},
        {"result_issue": "private-data"},
        {"result_issue": {}},
        {"result_issue": None},
        {"safe_to_retry": True},
        {"safe_to_retry": 0},
        {"error_code": "model_mismatch"},
    ],
)
def test_reject_invalid_diagnostic_evidence(overrides):
    evidence = dict(error_code="invalid_result", result_issue="invalid_json", safe_to_retry=False)
    with pytest.raises(ValueError):
        ledger._validated_evidence("confirmed_error", {**evidence, **overrides})


def test_issue_requires_explicit_nonretryable_error():
    for outcome in ("confirmed_result", "financial_only", "confirmed_error"):
        with pytest.raises(ValueError, match="Result issue"):
            ledger._validated_evidence(
                outcome, {"result_issue": "invalid_json", "error_code": "invalid_result"}
            )


@pytest.mark.parametrize("late,known", [(False, True), (False, False), (True, True)])
def test_profile_issues_in_postgres(opened, late, known):
    from tests.test_e040_paid_steps import PROFILE_ISSUES

    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = ledger.prepare(
            job_id,
            owner.token,
            "persona-profile",
            "profile",
            DIGEST,
            "fixture",
            "mock",
            schema_version="3." + DIGEST,
        )
        sent = ledger.reserve(step, owner.token)
        attempt_id = sent["attempt_id"]
        assert ledger.confirm_send(job_id, owner.token, attempt_id, sent["client_request_id"])
        evidence = dict(
            error_code="invalid_result",
            safe_to_retry=False,
            result_issue="schema_violation",
            finish_reason="stop",
            validation_issues=PROFILE_ISSUES,
        )
        if known:
            evidence.update(amount="1.25", currency="RUB", cost_kind="provider_reported")
        if late:
            ledger.mark_unknown(attempt_id, "provider_response_lost")
        previous = read(job_id).state
        assert ledger.record_receipt(attempt_id, "confirmed_error", evidence) == "recorded"
        assert ledger.record_receipt(attempt_id, "confirmed_error", evidence) == "already_recorded"
        assert read(job_id).state == previous
        assert ledger.reserve(step, owner.token)["status"] != "reserved"
    with session_factory()() as db:
        attempt = db.scalars(select(PaidAttempt)).one()
        receipt = db.scalars(select(PaidReceipt)).one()
        assert attempt.evidence == receipt.evidence == evidence
        assert attempt.amount == (Decimal("1.25") if known else None)
        assert attempt.state == "confirmed_error" and not receipt.conflict


def test_port_rejects_untrusted_profile_issues_before_write(opened):
    item = {"kind": "structure", "code": "required", "path": "traits.empathy.value"}
    evidence = dict(
        error_code="invalid_result",
        safe_to_retry=False,
        result_issue="schema_violation",
        validation_issues=[item],
    )
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = ledger.prepare(
            job_id,
            owner.token,
            "persona-profile",
            "profile",
            DIGEST,
            "fixture",
            "mock",
            schema_version="3." + DIGEST,
        )
        attempt_id = ledger.reserve(step, owner.token)["attempt_id"]
        for invalid in (
            None,
            [],
            [item, item],
            [dict(item, kind="domain")],
            [dict(item, code="private-marker")],
            [dict(item, path="traits.private-marker")],
            [dict(item, path="sections.family.fields.full_name")],
            [item, dict(item, ctx={"input": "private-marker"})],
            [dict(item, code=[])],
            [dict(item, path="traits.empathy." + ("x" * 129))],
        ):
            with pytest.raises(ValueError, match="Invalid validation issues"):
                ledger.record_receipt(
                    attempt_id, "confirmed_error", dict(evidence, validation_issues=invalid)
                )
        for override in (
            {"result_issue": "invalid_json"},
            {"result_issue": "length_limit"},
            {"finish_reason": "length"},
            {"error_code": "model_mismatch"},
            {"safe_to_retry": True},
            {"schema_version": "2." + DIGEST},
        ):
            with pytest.raises(ValueError):
                ledger.record_receipt(attempt_id, "confirmed_error", {**evidence, **override})
        for outcome in ("financial_only", "confirmed_result"):
            with pytest.raises(ValueError):
                ledger.record_receipt(attempt_id, outcome, evidence)
    with session_factory()() as db:
        attempt = db.get(PaidAttempt, attempt_id)
        assert attempt.state == "possibly_sent" and not attempt.evidence
        assert db.scalar(select(PaidReceipt)) is None


@pytest.mark.parametrize("stage,version", [("persona-profile", "2"), ("validation", "3")])
def test_port_checks_persisted_profile_identity(opened, stage, version):
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = ledger.prepare(
            job_id,
            owner.token,
            stage,
            "profile",
            DIGEST,
            "fixture",
            "mock",
            schema_version=version + "." + DIGEST,
        )
        attempt_id = ledger.reserve(step, owner.token)["attempt_id"]
        evidence = dict(
            error_code="invalid_result",
            safe_to_retry=False,
            result_issue="schema_violation",
            validation_issues=[{"kind": "structure", "code": "extra", "path": "$"}],
            schema_version="3." + DIGEST,
        )
        with pytest.raises(ValueError, match="v2 profile step"):
            ledger.record_receipt(attempt_id, "confirmed_error", evidence)
    with session_factory()() as db:
        assert db.scalar(select(PaidReceipt)) is None


def test_recovery_does_not_retry_a_confirmed_nonretryable_charge(opened):
    job_id = enqueue(spec())
    with queue.claim(job_id) as owner:
        step = prepare(job_id, owner)
        sent = ledger.reserve(step, owner.token)
        assert (
            ledger.record_receipt(
                sent["attempt_id"],
                "confirmed_error",
                {
                    "amount": "2.5",
                    "currency": "RUB",
                    "cost_kind": "provider_reported",
                    "error_code": "invalid_result",
                    "safe_to_retry": False,
                },
            )
            == "recorded"
        )
        with pytest.raises(ValueError), session_factory().begin() as db:
            queue.finish(db, job_id, owner.token, "retry")
        expire(job_id)
    assert queue.recover(job_id, domain_committed=lambda *_: False) == "failed"
    with queue.claim(job_id) as duplicate:
        assert duplicate is None


def test_outbox_factory_is_called_only_for_a_new_order(opened):
    specification = spec()
    created = []

    def new_domain():
        domain_id = uuid4()
        created.append(domain_id)
        return domain_id

    with session_factory().begin() as db:
        first = queue.enqueue(db, specification, create_domain=new_domain)
        first_id = first.id
    with session_factory().begin() as db:
        second = queue.enqueue(
            db, replace(specification, domain_id=uuid4()), create_domain=new_domain
        )
        assert second.id == first_id
        assert created == [second.domain_id]


@pytest.mark.parametrize(
    ("endpoint", "reusable"), [("/v1/decisions", True), ("/v1/chat/completions", False)]
)
def test_pinned_decisions_reuse_checks_endpoint(opened, endpoint, reusable):
    job_id = enqueue(spec())
    alias = "pplx-decider-v1.2"
    actual = "pplx-decider-v1.2-20261016"
    with queue.claim(job_id) as owner:
        step = ledger.prepare(
            job_id,
            owner.token,
            "test",
            "one",
            "a" * 64,
            alias,
            "api.aitunnel.ru",
            endpoint=endpoint,
        )
        reserved = ledger.reserve(step, owner.token)
        attempt = reserved["attempt_id"]
        result = ledger.store_result(attempt, {"model": actual})
        assert (
            ledger.record_receipt(
                attempt,
                "confirmed_result",
                {**result, "requested_model": alias, "actual_model": actual},
            )
            == "recorded"
        )
        assert ledger.reserve(step, owner.token)["status"] == ("reused" if reusable else "blocked")
        with session_factory()() as db:
            assert queue._nonretryable_receipt(db, job_id) is not reusable
