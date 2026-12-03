"""PostgreSQL regressions for the backend POLISH handoff."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError
from sqlalchemy import select

from app import job_queue as queue
from app import jobs, queue_store, security
from app.config import get_settings
from app.db import session_factory
from app.errors import ApiError
from app.main import create_app
from app.models import (
    AiRun,
    AuditEvent,
    BackgroundJob,
    KnowledgeItem,
    PaidAttempt,
    QueueControl,
    QueueEpoch,
)
from app.topic_dossier import Dossier
from tests.conftest import PASSWORD, ApiClient
from tests.test_e040_store import spec


def test_suspension_revokes_old_cookies_and_correlates_request_id(client_for):
    admin = client_for("admin@example.invalid", ["admin"])
    editor = client_for("editor@example.invalid", ["editor"])
    other = ApiClient(TestClient(create_app()))
    assert other.login("editor@example.invalid", PASSWORD).status_code == 200
    user_id = editor.get("/api/v1/auth/me").json()["id"]
    path = f"/api/v1/users/{user_id}"
    rejected_id = "x" * 65
    result = admin.c.patch(
        path, headers={**admin._h(), "X-Request-ID": rejected_id}, json={"is_active": False}
    )
    assert result.status_code == 200
    request_id = result.headers["X-Request-ID"]
    assert request_id != rejected_id and len(request_id) <= 64
    with session_factory()() as db:
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.request_id == request_id))
    assert admin.patch(path, json={"is_active": True}).status_code == 200
    assert editor.get("/api/v1/auth/me").status_code == 401
    assert other.get("/api/v1/auth/me").status_code == 401


def test_limiter_bounds_ttl_and_limits_account_across_ips(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    limiter = security.LoginRateLimiter(capacity=4)
    assert limiter.check_and_hit("ip-1", "account-1", 2, 10)
    assert limiter.check_and_hit("ip-2", "account-1", 2, 10)
    assert not limiter.check_and_hit("ip-3", "account-1", 2, 10)
    assert not limiter.check_and_hit("ip-3", "account-2", 2, 10)
    now[0] = 11
    assert limiter.check_and_hit("ip-3", "account-2", 2, 10)
    assert len(limiter._hits) == 2


def test_unavailable_redis_blocks_production_login(monkeypatch):
    app = create_app()
    monkeypatch.setattr(get_settings(), "app_env", "production")

    class RedisDown:
        def eval(self, *args):
            raise ConnectionError("synthetic broker offline")

    monkeypatch.setattr(security, "_login_redis", lambda _: RedisDown())
    result = ApiClient(TestClient(app)).login("editor@example.invalid", PASSWORD)
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "login_unavailable"


@pytest.fixture
def open_queue(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "queue_execution_enabled", True)
    monkeypatch.setattr(settings, "ai_monthly_budget_rub", Decimal("3"))
    with session_factory().begin() as db:
        epoch = QueueEpoch(actor_id=uuid4(), reason="POLISH synthetic admission")
        db.add(epoch)
        db.flush()
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "open", epoch.id


def _prepare(operation, token):
    return queue_store.prepare(operation, token, "fixture", "unit", "a" * 64, "fake", "fake")


def test_budget_serializes_sends_in_different_scopes(open_queue):
    with session_factory().begin() as db:
        ids = [queue.enqueue(db, spec()).id, queue.enqueue(db, spec()).id]
    ready = Barrier(2, timeout=10)
    finished = Barrier(2, timeout=10)

    def attempt(operation):
        with queue.claim(operation) as owner:
            assert owner is not None
            step = _prepare(operation, owner.token)
            assert queue_store.reserve(step, owner.token, reuse_only=True)["status"] == "blocked"
            permit = queue_store.reserve(step, owner.token)
            assert permit["status"] == "reserved"
            args = (operation, owner.token, permit["attempt_id"], permit["client_request_id"])
            ready.wait()
            allowed = queue_store.confirm_send(*args)
            assert not queue_store.confirm_send(*args)
            finished.wait()
            return allowed

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ids)) == [False, True]
    with session_factory()() as db:
        rows = list(db.scalars(select(PaidAttempt)))
        assert len(rows) == 2
        assert sum(row.send_consumed_at is not None for row in rows) == 1
        assert all(row.budget_upper_rub is None for row in rows)


def test_application_limit_counts_actual_spend_after_the_send(open_queue):
    with session_factory().begin() as db:
        first_id = queue.enqueue(db, spec()).id
        next_id = queue.enqueue(db, spec()).id

    with queue.claim(first_id) as owner:
        assert owner is not None
        permit = queue_store.reserve(_prepare(first_id, owner.token), owner.token)
        assert permit["status"] == "reserved"
        assert queue_store.confirm_send(
            first_id, owner.token, permit["attempt_id"], permit["client_request_id"]
        )
        assert (
            queue_store.record_receipt(
                permit["attempt_id"],
                "confirmed_error",
                {"amount": 4, "currency": "RUB", "cost_kind": "synthetic"},
            )
            == "recorded"
        )

    with queue.claim(next_id) as owner:
        assert owner is not None
        step = _prepare(next_id, owner.token)
        assert queue_store.reserve(step, owner.token)["reason_code"] == "ai_budget_exhausted"

    with session_factory()() as db:
        settled = list(db.scalars(select(PaidAttempt)))
        assert len(settled) == 1
        assert settled[0].amount == Decimal("4")
        assert settled[0].budget_upper_rub is None


def test_direct_intent_concurrent_replay_and_zero_extra_sends(open_queue, make_user):
    actor = make_user("editor@example.invalid", ["editor"])
    key = uuid4()
    entered, finish = Event(), Event()
    sent = []
    args = {
        "actor_id": actor.id,
        "scope_key": "interview-round:fixture",
        "action_key": "round-1",
        "input_digest": jobs.digest({"question": "fixture"}),
    }

    def run(intent_key):
        with jobs.direct_paid_context(**args, intent_key=intent_key) as context:
            step = _prepare(context.operation_id, context.token)
            reservation = queue_store.reserve(step, context.token)
            assert reservation["status"] == "reserved"
            assert queue_store.confirm_send(
                context.operation_id,
                context.token,
                reservation["attempt_id"],
                reservation["client_request_id"],
            )
            sent.append(reservation["client_request_id"])
            entered.set()
            assert finish.wait(10)
            assert (
                queue_store.record_receipt(
                    reservation["attempt_id"],
                    "confirmed_error",
                    {"amount": 0, "currency": "RUB", "cost_kind": "synthetic"},
                )
                == "recorded"
            )
            with session_factory().begin() as db:
                jobs.complete_direct_action(db, context, response={"round": 1})
            return context.operation_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(run, key)
        assert entered.wait(10)
        try:
            with pytest.raises(ApiError, match=""):
                run(uuid4())
        finally:
            finish.set()
        operation = pending.result(timeout=15)
    with pytest.raises(jobs.DirectReplay) as replay:
        run(key)
    assert replay.value.response == {"round": 1}
    jobs.execute_job(operation)
    assert len(sent) == 1 and operation not in queue.dispatchable_ids()


def test_reindex_pages_replay_without_redis(open_queue, monkeypatch, client_for):
    editor = client_for("editor@example.invalid", ["editor"])
    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_model", "synthetic-model")
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic-only"))
    monkeypatch.setattr(settings, "llm_base_url", "https://synthetic.invalid/v1")
    published = []
    monkeypatch.setattr(jobs, "send_uuid", published.append)
    with session_factory().begin() as db:
        db.add_all(
            KnowledgeItem(
                title=f"Fixture {i}",
                sha256=f"{i:064x}",
                kind="text",
                format="txt",
                mime="text/plain",
                extraction_status="ok",
                text="fixture",
                text_chars=7,
            )
            for i in range(101)
        )
    path = "/api/v1/knowledge/reindex?all=true"
    first_key = str(uuid4())

    def send(url, key):
        return editor.c.post(url, headers={**editor._h(), "Idempotency-Key": key})

    first = send(path, first_key)
    assert first.status_code == 200
    page = first.json()
    assert page["queued"] == 100
    after = str(UUID(page["next_after"]))
    assert send(path, first_key).json() == page
    assert send(path, str(uuid4())).json() == {"queued": 0, "next_after": after}
    assert send(f"{path}&after={after}", first_key).status_code == 409
    assert send(f"{path}&after={after}", str(uuid4())).json() == {"queued": 1}
    assert published == []
    with session_factory()() as db:
        assert (
            len(list(db.scalars(select(BackgroundJob.id).where(BackgroundJob.kind == "index"))))
            == 101
        )


def test_validated_dossier_writer_rejects_overflow_without_mutation(client_for, make_user):
    from app.deps import Principal
    from app.models import Topic, TopicVersion
    from app.rbac import permissions_for
    from app.services import topics

    cli = client_for("editor@example.invalid", ["editor"])
    response = cli.post("/api/v1/topics", json={"title": "Synthetic"})
    assert response.status_code == 201
    info = response.json()
    actor = make_user("other@example.invalid", ["editor"])
    p = Principal(user=actor, session=None, roles={"editor"}, perms=permissions_for({"editor"}))
    with session_factory().begin() as db:
        topic = db.get(Topic, UUID(info["id"]))
        draft = db.get(TopicVersion, UUID(info["draft_version"]["id"]))
        topics.lock_topic_for_edit(db, topic)
        topics.lock_draft(db, draft)
        revision = draft.revision
        invalid = Dossier().model_copy(update={"residents_questions": ["Synthetic question"] * 201})
        with pytest.raises(ApiError) as failure:
            topics.save_dossier(db, p, topic, draft, invalid)
        assert failure.value.code == "invalid_dossier"
        assert draft.revision == revision and draft.dossier["residents_questions"] == []


def test_maintenance_continues_after_normal_skip(monkeypatch):
    from app.services import monitoring

    ids = [uuid4(), uuid4()]
    seen = []
    monkeypatch.setattr(monitoring, "tick", lambda: 0)
    monkeypatch.setattr(queue, "dispatchable_ids", lambda: ids)

    def publish(operation_id):
        seen.append(operation_id)
        return jobs.DeliveryResult.SKIPPED if operation_id == ids[0] else jobs.DeliveryResult.SENT

    monkeypatch.setattr(jobs, "publish", publish)
    assert jobs.maintenance()["dispatched"] == 1
    assert seen == ids


def test_interview_http_race_and_replay_use_one_send_per_action(
    open_queue, client_for, monkeypatch
):
    import json

    import httpx

    from app.ai import paid_steps
    from tests.test_interviews_proposals import PROCESS, ROUND1, _persona

    one = client_for("one@example.invalid", ["editor"])
    two = client_for("two@example.invalid", ["editor"])
    persona = _persona(one)["id"]
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_base_url", "https://synthetic.invalid/v1")
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic-only"))
    monkeypatch.setattr(settings, "llm_model", "fixture")
    calls = []
    replies = iter([ROUND1, PROCESS, ROUND1, ROUND1])

    def receive(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(next(replies))}}],
                "model": "fixture",
                "usage": {"cost_rub": 0},
            },
            request=request,
        )

    monkeypatch.setattr(paid_steps.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(receive))

    def post(cli, path, key, payload=None):
        return cli.c.post(path, headers={**cli._h(), "Idempotency-Key": key}, json=payload)

    path = f"/api/v1/personas/{persona}/interviews"
    refused_persona = _persona(one)["id"]
    refused_path = f"/api/v1/personas/{refused_persona}/interviews"
    refused_key = str(uuid4())
    monkeypatch.setattr(settings, "queue_retry_delay_seconds", 0)
    monkeypatch.setattr(settings, "ai_monthly_budget_rub", Decimal(0))
    unavailable = post(one, refused_path, refused_key)
    assert unavailable.status_code == 409 and calls == []
    monkeypatch.setattr(settings, "ai_monthly_budget_rub", Decimal("3"))

    def compete(url, payload, expected_status):
        keys = [str(uuid4()), str(uuid4())]
        barrier = Barrier(2)

        def send(index):
            barrier.wait(timeout=10)
            return post((one, two)[index], url, keys[index], payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(send, [0, 1]))
        assert all(response.status_code in {expected_status, 409} for response in result), [
            response.text for response in result
        ]
        index = next(
            i for i, response in enumerate(result) if response.status_code == expected_status
        )
        response = result[index].json()
        replay = post((one, two)[index], url, keys[index], payload)
        assert replay.status_code == expected_status and replay.json() == response
        return response

    interview = compete(path, None, 201)
    assert len(calls) == 1
    url = f"{path}/{interview['id']}/rounds"
    payload = {
        "answers": [{"question_id": q["id"], "kind": "unknown"} for q in interview["questions"]],
        "finish": True,
    }
    result = compete(url, payload, 200)
    assert result["interview"]["status"] == "completed" and len(calls) == 2
    real_complete = jobs.complete_direct_action

    def commit_interrupted(*args, **kwargs):
        raise RuntimeError("synthetic transaction failure after confirmed response")

    monkeypatch.setattr(settings, "queue_retry_delay_seconds", 0)
    key = str(uuid4())
    monkeypatch.setattr(jobs, "complete_direct_action", commit_interrupted)
    with pytest.raises(RuntimeError, match="synthetic transaction failure"):
        post(one, path, key)
    assert len(calls) == 3
    monkeypatch.setattr(jobs, "complete_direct_action", real_complete)
    new_cycle = post(one, path, key)
    assert new_cycle.status_code == 201 and new_cycle.json()["id"] != interview["id"]
    assert len(calls) == 3
    assert post(one, refused_path, refused_key).status_code == 201
    assert len(calls) == 4


def test_legacy_reconciliation_counts_verified_amount_once(open_queue, make_user):
    actor = make_user("operator@example.invalid", ["admin"])
    with session_factory().begin() as db:
        trace = AiRun(skill="fixture", skill_version="1", status="ok", cost_rub=0)
        db.add(trace)
        db.flush()
        run_id = trace.id
        assert queue_store._legacy_application_budget(db, queue.db_now(db)) == (Decimal(0), 1)
    receipt = {"amount_rub": Decimal("1.5"), "evidence_ref": "mock-receipt:legacy-1"}
    assert queue_store.reconcile_legacy_application_cost(run_id, actor.id, **receipt) == "recorded"
    assert (
        queue_store.reconcile_legacy_application_cost(run_id, actor.id, **receipt)
        == "already_recorded"
    )
    with session_factory()() as db:
        assert queue_store._legacy_application_budget(db, queue.db_now(db)) == (Decimal("1.5"), 0)
        assert db.get(AiRun, run_id).cost_rub == 0
        assert not list(db.scalars(select(PaidAttempt.id)))


def test_file_ingestion_does_not_block_reads_and_keeps_only_one_identity(client_for, monkeypatch):
    from app.services import knowledge

    first = client_for("first@example.invalid", ["editor"])
    second = client_for("second@example.invalid", ["editor"])
    entered = Barrier(2)
    release = Event()
    real = knowledge.extract_upload

    def slow_fixture(data, filename):
        entered.wait(timeout=10)
        assert release.wait(10)
        return real(data, filename)

    monkeypatch.setattr(knowledge, "extract_upload", slow_fixture)

    def upload(cli):
        return cli.c.post(
            "/api/v1/knowledge/files",
            headers=cli._h(),
            files={"file": ("sample.txt", b"fixture with concurrent identity", "text/plain")},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        uploads = [pool.submit(upload, cli) for cli in (first, second)]
        try:
            assert first.get("/api/v1/knowledge").status_code == 200
        finally:
            release.set()
        result = [task.result(timeout=30) for task in uploads]
    assert sorted(response.status_code for response in result) == [201, 409]
    with session_factory()() as db:
        assert len(list(db.scalars(select(KnowledgeItem.id)))) == 1


def test_suggestion_read_does_not_create_payment_or_proposals(open_queue, client_for):
    from inspect import signature

    from app.models import ChangeProposal
    from app.services.field_suggestions import suggest
    from tests.test_field_suggestions import ask
    from tests.test_interviews_proposals import _draft, _persona

    if "generate" not in signature(suggest).parameters:
        pytest.skip("Requires the coordinated POLISH-30 suggestion service")
    editor = client_for("editor@example.invalid", ["editor"])
    persona = _persona(editor)
    draft = _draft(editor, persona["id"])
    cached = ask(editor, persona, draft)
    assert cached.status_code == 200 and cached.json()["proposals"] == []
    path = f"/api/v1/personas/{persona['id']}/field-suggestions?generate=true"
    result = editor.post(
        path,
        json={
            "version_id": draft["id"],
            "expected_revision": draft["revision"],
            "field_path": "legend.life_situation",
            "passport": draft["passport"],
        },
    )
    assert result.status_code == 422
    with session_factory()() as db:
        assert db.scalar(select(BackgroundJob.id).where(BackgroundJob.kind == "direct")) is None
        assert db.scalar(select(ChangeProposal.id)) is None
        assert db.scalar(select(PaidAttempt.id)) is None


def test_profile_evidence_is_tied_to_current_value_and_persona(client_for):
    from app import audit
    from app.ai import persona_profile
    from app.models import PersonaSourceMaterial, PersonaVersion
    from app.passport import Passport
    from app.services import profiles
    from tests.test_interviews_proposals import _draft, _persona

    editor = client_for("editor@example.invalid", ["editor"])
    combined = client_for("combined@example.invalid", ["editor", "operator"])
    operator = client_for("operator@example.invalid", ["operator"])
    persona = _persona(editor)
    other = _persona(editor)
    draft = _draft(editor, persona["id"])
    path = f"/api/v1/personas/{persona['id']}/versions/{draft['id']}"
    assert editor.get(path).json().get("profile_provenance") is None
    run, field = uuid4(), "legend.full_name"
    with session_factory().begin() as db:
        version = db.get(PersonaVersion, UUID(draft["id"]))
        source = db.scalar(
            select(PersonaSourceMaterial).where(
                PersonaSourceMaterial.persona_id == UUID(persona["id"])
            )
        )
        details = {
            "changed": [field],
            "provenance": {
                field: {
                    "run_id": str(run),
                    "source_id": str(source.id),
                    "source_hash": persona_profile.source_hash(source.content),
                    "quote": "гараж, рыбалка",
                    "accepted_value_hash": profiles._path_digest(
                        Passport.model_validate(version.passport), field
                    ),
                }
            },
        }
        audit.record(
            db,
            actor_id=None,
            action="persona.profile_apply",
            entity_type="persona_version",
            entity_id=version.id,
            details=details,
        )
    assert combined.get(path).json()["profile_provenance"][field] == {
        "run_id": str(run),
        "source_id": str(source.id),
        "quote": "гараж, рыбалка",
    }
    assert operator.get(path).status_code in {403, 404}
    assert editor.get(f"/api/v1/personas/{other['id']}/versions/{draft['id']}").status_code == 404
    with session_factory().begin() as db:
        # Even if the latest value matches again, a manual edit invalidates the old live link.
        audit.record(
            db,
            actor_id=None,
            action="persona.edit",
            entity_type="persona_version",
            entity_id=draft["id"],
            details={"changed": [field]},
        )
    assert editor.get(path).json().get("profile_provenance") is None
