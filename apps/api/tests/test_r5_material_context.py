"""R5 intake and evidence selection with isolated PostgreSQL and synthetic data."""

from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select

from app.db import session_factory
from app.deps import Principal
from app.errors import ApiError
from app.models import KnowledgeItem, StoredFile, Topic, TopicClaimFlag, TopicVersion
from app.rbac import permissions_for
from app.services import task_context, task_materials
from app.topic_dossier import Claim, ClaimSource, Dossier

TODAY = date(2026, 12, 6)


@pytest.fixture(autouse=True)
def _task_cleanup():
    from app.models import AnalysisTask

    yield
    with session_factory().begin() as db:
        db.execute(delete(AnalysisTask))


def _principal(user, roles):
    return Principal(user=user, session=None, roles=set(roles), perms=permissions_for(set(roles)))


def test_task_materials_are_distinct_and_never_indexed(make_user):
    make_user("fixture@example.invalid", ["editor"])
    with session_factory().begin() as db:
        material = task_materials.persist(
            db,
            task_materials.prepare(
                comment="Где мост?",
                publication="Опубликован график ремонта.",
                attachments=(task_materials.Attachment("notes.txt", b"fixture details"),),
            ),
        )
        assert [item.role for item in material] == ["comment", "publication", "supplement"]
        assert material[2].text == "fixture details"
        assert db.get(StoredFile, material[2].file_id).data == b"fixture details"
        assert db.scalar(select(func.count()).select_from(KnowledgeItem)) == 0
        prompt_input = task_materials.preview_input("fixture", material)
        assert [item.id for item in prompt_input.materials] == [item.id for item in material]


def test_empty_input_is_rejected_and_images_are_retained_without_text(make_user):
    make_user("fixture@example.invalid", ["editor"])
    with session_factory().begin() as db:
        with pytest.raises(ApiError) as raised:
            task_materials.prepare(comment="  ")
        assert raised.value.code == "material_required"
        material = task_materials.persist(
            db,
            task_materials.prepare(
                attachments=(task_materials.Attachment("scan.png", b"\x89PNG\r\n\x1a\n"),),
            ),
        )
        assert material[0].extraction_status == "unsupported"
        assert task_materials.preview_input("fixture", material) is None


def _active(api, dossier):
    topic = api.post("/api/v1/topics", json={"title": "Светофор у моста"}).json()
    path = f"/api/v1/topics/{topic['id']}"
    version = topic["draft_version"]
    edit = api.put(
        f"{path}/versions/{version['id']}",
        json={
            "dossier": dossier.model_dump(mode="json"),
            "expected_revision": version["revision"],
        },
    )
    assert edit.status_code == 200, edit.text
    result = api.post(f"{path}/activate", json={"version_id": version["id"]})
    assert result.status_code == 200, result.text
    return UUID(topic["id"]), UUID(version["id"])


def test_context_tracks_flags_and_sources_and_excludes_irrelevant_knowledge(client_for, make_user):
    editor = client_for("editor@example.invalid", ["editor"])
    reader = _principal(make_user("reader@example.invalid", ["editor"]), ["editor"])
    source = ClaimSource(url="https://synthetic.invalid/bridge")
    known = Claim(text="Светофор установлен на мосту", status="verified", sources=[source])
    marked = Claim(text="Светофор работает ежедневно", status="verified", sources=[source])
    future = Claim(
        text="Светофор включат на ночь",
        status="verified",
        sources=[source],
        valid_from=date(2027, 1, 1),
    )
    hypothesis = Claim(text="Светофор изменит расписание автобуса")
    unrelated = Claim(text="Отремонтирован бассейн", status="verified", sources=[source])
    topic, version = _active(
        editor,
        Dossier(
            summary="Светофор на мосту",
            claims=[known, marked, future, hypothesis, unrelated],
        ),
    )
    with session_factory().begin() as db:
        db.add(
            TopicClaimFlag(
                topic_id=topic,
                version_id=version,
                claim_id=marked.id,
                flag="disputed",
                reason="Синтетическое расхождение",
            )
        )
    for text in ("Светофор обслуживают по графику", "Обслуживание городского бассейна"):
        assert (
            editor.post("/api/v1/knowledge/texts", json={"title": text, "text": text}).status_code
            == 201
        )
    with session_factory()() as db:
        result = task_context.build(db, reader, content="Светофор", today=TODAY, use_semantic=False)
        assert result.status == "ready"
        assert result.topic.version_id == version
        assert result.topic.content_hash == db.get(TopicVersion, version).content_hash
        assert [item.text for item in result.confirmed] == [known.text]
        assert [item.text for item in result.hypotheses] == [hypothesis.text]
        assert [item.text for item in result.contradictions] == [marked.text]
        assert result.unknown == [future.text]
        assert len(result.knowledge) == 1 and "Светофор" in result.knowledge[0].excerpt
        assert result.confirmed[0].sources == [source]


def test_explicit_topic_requires_active_version_and_reports_insufficiency(client_for, make_user):
    editor = client_for("editor@example.invalid", ["editor"])
    operator = _principal(make_user("operator@example.invalid", ["operator"]), ["operator"])
    topic, _ = _active(editor, Dossier(summary="Светофор на мосту"))
    with session_factory().begin() as db:
        absent = task_context.build(db, operator, content="Астрономия", today=TODAY)
        assert absent.status == "no_topic"
        selected = task_context.build(
            db,
            operator,
            content="Астрономия",
            today=TODAY,
            selected_topic=topic,
        )
        assert selected.status == "insufficient_evidence" and not selected.knowledge
        with pytest.raises(ApiError) as raised:
            task_context.build(
                db, operator, content="Светофор", today=TODAY, selected_topic=uuid4()
            )
        assert raised.value.status == 404
        assert db.get(Topic, topic) is not None


@pytest.fixture
def dispatched(monkeypatch):
    from app import jobs
    from app.config import get_settings
    from app.models import QueueControl, QueueEpoch

    monkeypatch.setattr(get_settings(), "queue_execution_enabled", True)
    published = []
    monkeypatch.setattr(jobs, "send_uuid", published.append)
    with session_factory().begin() as db:
        epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic R5")
        db.add(epoch)
        db.flush()
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "open", epoch.id
    return published


def test_http_intake_has_private_idempotent_e040_operation(client_for, dispatched):
    from app import jobs

    operator = client_for("operator@example.invalid", ["operator"])
    other = client_for("other@example.invalid", ["operator"])
    headers = {**operator._h(), "Idempotency-Key": str(uuid4())}
    path = "/api/v1/tasks"

    def post(comment):
        return operator.c.post(
            path,
            headers=headers,
            data={"title": "Светофор", "comment": comment, "publication": "Исходный текст"},
            files={"attachments": ("facts.txt", b"fixture", "text/plain")},
        )

    first = post("Где светофор?")
    assert first.status_code == 202, first.text
    assert post("Где светофор?").json() == first.json()
    assert post("Другой комментарий").status_code == 409
    url = f"{path}/{first.json()['id']}"
    assert other.get(url).status_code == 404
    queued = operator.get(url).json()
    assert queued["operation"]["state"] == "queued" and queued["context"] is None
    assert len(dispatched) == 1
    assert [entry["role"] for entry in queued["materials"]] == [
        "comment",
        "publication",
        "supplement",
    ]
    jobs.execute_job(dispatched[0])
    done = operator.get(url).json()
    assert done["operation"]["state"] == "done"
    assert done["analysis_status"] == "model_unavailable"
    assert done["context"]["status"] == "no_topic"
    jobs.execute_job(dispatched[0])
    assert operator.get(url).json() == done


@pytest.mark.parametrize("lose_response", [False, True])
def test_worker_uses_registered_skill_and_records_one_physical_send(
    client_for, dispatched, monkeypatch, lose_response
):
    import json

    import httpx
    from pydantic import SecretStr

    from app import jobs
    from app.config import get_settings
    from app.models import PaidAttempt

    settings = get_settings()
    monkeypatch.setattr(settings, "llm_base_url", "https://synthetic.invalid/v1")
    monkeypatch.setattr(settings, "llm_model", "fixture")
    monkeypatch.setattr(settings, "llm_model_check", "fixture")
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic-only"))
    sends = []

    def sent(request):
        assert request.url.host == "synthetic.invalid"
        sends.append(request.headers["X-Client-Request-Id"])
        with session_factory()() as db:
            attempt = db.scalar(
                select(PaidAttempt).where(PaidAttempt.client_request_id == UUID(sends[-1]))
            )
            assert attempt is not None and attempt.send_consumed_at is not None
        if lose_response:
            raise httpx.ReadTimeout("synthetic response lost")
        payload = {"summary": "Вопрос о работе светофора", "open_questions": ["Когда включат?"]}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "model": "fixture",
                "usage": {"cost_rub": 0},
            },
        )

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(sent))
    api = client_for("editor@example.invalid", ["editor"])
    response = api.c.post(
        "/api/v1/tasks",
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
        files={"title": (None, "Работа светофора"), "comment": (None, "Где светофор?")},
    )
    assert response.status_code == 202, response.text
    for _ in range(2):
        jobs.execute_job(dispatched[0])
    view = api.get(f"/api/v1/tasks/{response.json()['id']}").json()
    assert len(sends) == 1, view
    if lose_response:
        assert view["operation"]["state"] == "unknown"
        assert view["context"] is None
        return
    assert view["operation"]["state"] == "done"
    assert view["analysis"]["card"]["summary"] == "Вопрос о работе светофора"
    assert view["analysis"]["definition_digest"] and view["analysis"]["version"]
    assert view["analysis"]["sources"][0]["material_id"] == view["materials"][0]["id"]
    assert view["context"]["status"] == "no_topic"


def test_cutover_keeps_linked_task_and_rejects_orphan(
    client_for, dispatched, monkeypatch, make_user
):
    from app.config import get_settings
    from app.models import AnalysisTask, AuditEvent, BackgroundJob, QueueControl
    from scripts import queue_cutover

    api = client_for("editor@example.invalid", ["editor"])
    response = api.c.post(
        "/api/v1/tasks",
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
        files={"title": (None, "fixture"), "comment": (None, "fixture comment")},
    )
    assert response.status_code == 202, response.text
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", False)
    auditor = make_user("auditor@example.invalid", ["admin"]).id
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "closed", None
        assert queue_cutover.inventory(db, auditor, "synthetic") == 0
        assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 1
        db.add(AnalysisTask(title="Orphan", input_digest="0" * 64))
    with pytest.raises(ValueError, match="missing its E-040 operation"):
        with session_factory().begin() as db:
            queue_cutover.inventory(db, auditor, "synthetic")
    with session_factory()() as db:
        assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 1
        events = db.scalars(select(AuditEvent).where(AuditEvent.action == "queue.inventory")).all()
        assert len(events) == 1


def test_closed_queue_does_not_store_task_or_attachment(client_for):
    from app.models import AnalysisTask, BackgroundJob

    api = client_for("editor@example.invalid", ["editor"])
    result = api.c.post(
        "/api/v1/tasks",
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
        data={"title": "Светофор"},
        files={"attachments": ("facts.txt", b"fixture", "text/plain")},
    )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "queue_paused"
    with session_factory()() as db:
        for model in (AnalysisTask, BackgroundJob, StoredFile):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_ambiguous_search_requires_selection_and_archived_topic_is_hidden(client_for, make_user):
    editor = client_for("editor@example.invalid", ["editor"])
    reader = _principal(make_user("reader@example.invalid", ["operator"]), ["operator"])
    dossier = Dossier(summary="Светофор на мосту")
    first, _ = _active(editor, dossier)
    second, _ = _active(editor, dossier)
    with session_factory()() as db:
        result = task_context.build(db, reader, content="Светофор", today=TODAY)
        assert result.status == "topic_selection_required"
        assert {candidate.topic_id for candidate in result.candidates} == {first, second}
        selected = task_context.build(
            db,
            reader,
            content="Светофор",
            today=TODAY,
            selected_topic=second,
        )
        assert selected.topic.topic_id == second
    assert editor.post(f"/api/v1/topics/{second}/archive").status_code == 200
    with session_factory()() as db:
        filtered = task_context.visible_snapshot(db, reader, selected)
        assert filtered.status == "no_topic" and filtered.topic is None
