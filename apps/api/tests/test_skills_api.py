"""The registry, HTTP API and paid queue share one committed version/snapshot."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app import jobs
from app.ai import skill_registry as registry
from app.db import session_factory
from app.models import AuditEvent, KnowledgeItem, PaidAttempt, PaidStep, SkillVersion
from tests.test_e040_analytics import due, instrument, reconcile_received_request, replies, status
from tests.test_e040_analytics import runtime as runtime
from tests.test_understanding import MATERIAL

pytestmark = pytest.mark.usefixtures("runtime")

URL = "/api/v1/skills/topic-researcher"


def _material(api):
    response = api.post("/api/v1/knowledge/texts", json={"title": "Сводка", "text": MATERIAL})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _post(api, url, body, key=None):
    return api.c.post(url, json=body, headers={**api._h(), "Idempotency-Key": key or str(uuid4())})


def _start(api, url, body, key=None):
    response = _post(api, url, body, key)
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["requested_model"] == "reviewer" and run["model"] is None
    return run, UUID(run["operation"]["id"]), f"{URL}/runs/{run['id']}"


def test_lifecycle_snapshot_publication_history_and_rbac(client_for, monkeypatch):
    editor = client_for("editor@example.invalid", ["editor"])
    author = client_for("author@example.invalid", ["author"])
    admin = client_for("admin@example.invalid", ["admin"])
    operator = client_for("operator@example.invalid", ["operator"])
    assert operator.get("/api/v1/skills").status_code == 403
    assert editor.get("/api/v1/skills").json()[0]["slug"] == "topic-researcher"
    initial = status(editor, URL)
    assert initial["active"] == "1.0"
    assert initial["published"][0]["definition"] == registry.BUILTIN.definition.model_dump(
        mode="json"
    )
    definition = {"instruction": "Разбери материал Ревизия 1", "input_schema": {"max_materials": 2}}
    save = {"expected_revision": 0, "definition": definition}
    assert admin.put(f"{URL}/draft", json=save).status_code == 403
    assert (
        author.put(
            f"{URL}/draft", json={**save, "definition": {**definition, "code": "__import__()"}}
        ).status_code
        == 422
    )
    draft = author.put(f"{URL}/draft", json=save)
    assert draft.status_code == 200, draft.text
    assert draft.json()["draft"]["revision"] == 1
    assert author.put(f"{URL}/draft", json=save).status_code == 409
    assert author.post(f"{URL}/versions", json={"expected_revision": 1}).status_code == 403

    material = _material(author)
    body = {"title": "Мост", "material_ids": [material]}
    key = str(uuid4())
    draft_body = {**body, "expected_revision": 1}
    _, operation, path = _start(author, f"{URL}/draft/runs", draft_body, key)
    assert (
        _post(author, f"{URL}/draft/runs", {**draft_body, "title": "Иная"}, key).status_code == 409
    )
    assert editor.get(path).status_code == 404

    published = editor.post(f"{URL}/versions", json={"expected_revision": 1})
    assert published.status_code == 200, published.text
    assert published.json()["active"] == "1.0"
    label = published.json()["published"][-1]["label"]
    again = editor.post(f"{URL}/versions", json={"expected_revision": 1})
    assert again.json() == published.json()
    edit = author.put(
        f"{URL}/draft",
        json={
            "expected_revision": 1,
            "definition": {"instruction": "Ревизия 2"},
        },
    )
    assert edit.status_code == 200 and edit.json()["draft"]["revision"] == 2
    assert edit.json()["published"][-1]["definition"]["instruction"] == definition["instruction"]
    _, duplicate, _ = _start(author, f"{URL}/draft/runs", draft_body, key)
    assert duplicate == operation
    assert _post(author, f"{URL}/draft/runs", draft_body).status_code == 409

    sent, _ = instrument(monkeypatch, "understanding", operation)
    jobs.execute_job(operation)
    jobs.execute_job(operation)
    assert len(sent) == 1
    preview = status(author, path)

    assert preview["status"] == "done" and preview["operation"]["state"] == "done", preview
    assert Decimal(preview["confirmed_cost_rub"]) == Decimal("0.25")
    assert preview["cost_uncertain"] is False
    assert preview["draft_revision"] == 1 and preview["model"] == "reviewer"
    assert preview["definition_digest"] == draft.json()["draft"]["definition_digest"]
    assert preview["result"]["sources"][0]["material_id"] == material
    assert len(preview["result"]["card"]["known_facts"]) == 1
    assert len(preview["result"]["card"]["unverified_claims"]) == 3
    with session_factory()() as db:
        attempt = db.scalar(
            select(PaidAttempt).join(PaidStep).where(PaidStep.operation_id == operation)
        )
        assert attempt.state == "confirmed_result"
        assert attempt.evidence["actual_model"] == "reviewer"
        audit = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "skill.run_done", AuditEvent.entity_id == preview["id"]
            )
        )
        assert audit.details["model"] == "reviewer"

    switched = editor.post(f"{URL}/activate", json={"version": label, "expected_active": "1.0"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["previous"] == "1.0" and switched.json()["active"] == label
    assert editor.post(f"{URL}/rollback", json={"expected_active": "1.0"}).status_code == 409
    active, active_op, active_path = _start(author, f"{URL}/runs", body)
    assert active["version"] == label and active["draft_revision"] is None
    rolled = editor.post(f"{URL}/rollback", json={"expected_active": label})
    assert rolled.status_code == 200 and rolled.json()["active"] == "1.0"
    sent_active = []

    def send_active(request):
        sent_active.append(request)
        payload = replies("understanding", request).json()
        payload["usage"]["cost_rub"] = 1e-12
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(send_active))
    jobs.execute_job(active_op)
    active_view = status(author, active_path)
    assert len(sent_active) == 1 and active_view["version"] == label
    assert active_view["confirmed_cost_rub"] == "0.000000000001"
    history = status(author, f"{URL}/runs")
    assert {row["id"]: row["confirmed_cost_rub"] for row in history} == {
        preview["id"]: "0.250000000000",
        active["id"]: "0.000000000001",
    }
    assert not any(row["cost_uncertain"] for row in history)
    assert status(editor, f"{URL}/runs") == []

    for statement in (
        "UPDATE ai_skill_versions SET definition = '{}'::jsonb WHERE label = :label",
        "DELETE FROM ai_skill_versions WHERE label = :label",
    ):
        with pytest.raises(DBAPIError), session_factory().begin() as db:
            db.execute(text(statement), {"label": label})
    with session_factory()() as db:
        assert db.get(SkillVersion, ("topic-researcher", label)) is not None


@pytest.mark.parametrize("fault", ["lost", "lease_before", "lease_after", "source_changed"])
def test_skill_queue_failure_has_no_unauthorized_resend(client_for, monkeypatch, fault):
    editor = client_for("editor@example.invalid", ["editor"])
    other = client_for("author@example.invalid", ["author"])
    material = _material(editor)
    payload = {"title": "Карточка", "material_ids": [material]}
    _, operation, path = _start(editor, f"{URL}/runs", payload)
    sent, connections = instrument(monkeypatch, "understanding", operation, fault)
    if fault == "source_changed":
        with session_factory().begin() as db:
            db.get(KnowledgeItem, UUID(material)).text = "Заменённый текст материала"
    jobs.execute_job(operation)
    first = status(editor, path)
    assert first["result"] is None
    jobs.maintenance()
    if fault == "lease_after":
        assert status(editor, path)["operation"]["state"] == "retry"
        due(operation)
        jobs.execute_job(operation)
        assert status(editor, path)["status"] == "done"
    for _ in range(2):
        jobs.execute_job(operation)
    if fault in ("lost", "lease_before"):
        unknown = status(editor, path)
        assert unknown["operation"]["state"] == "unknown" and unknown["result"] is None
        assert Decimal(unknown["confirmed_cost_rub"]) == 0
        assert unknown["cost_uncertain"] is (fault == "lost")
        assert (
            _post(other, f"{URL}/runs", {**payload, "title": "Изменённая тема"}).status_code == 409
        )
    if fault == "source_changed":
        assert status(editor, path)["operation"]["reason_code"] == "input_changed"
    expected = 0 if fault in ("lease_before", "source_changed") else 1
    assert len(sent) == len(connections) == expected


def test_concurrent_delivery_sends_once(client_for, monkeypatch):
    editor = client_for("editor@example.invalid", ["editor"])
    _, operation, path = _start(
        editor, f"{URL}/runs", {"title": "Карточка", "material_ids": [_material(editor)]}
    )
    entered, release = Event(), Event()
    requests = []

    def send(request):
        requests.append(request)
        entered.set()
        assert release.wait(5)
        return replies("understanding", request)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, retries: httpx.MockTransport(send))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(jobs.execute_job, operation)
        try:
            assert entered.wait(5)
            pool.submit(jobs.execute_job, operation).result(timeout=5)
        finally:
            release.set()
        first.result(timeout=5)
    assert len(requests) == 1
    assert status(editor, path)["operation"]["state"] == "done"


def test_unknown_retry_needs_original_actor_and_explicit_confirmation(client_for, monkeypatch):
    editor = client_for("editor@example.invalid", ["editor"])
    other = client_for("author@example.invalid", ["author"])
    _, operation, path = _start(
        editor, f"{URL}/runs", {"title": "Карточка", "material_ids": [_material(editor)]}
    )
    sent, _ = instrument(monkeypatch, "understanding", operation, "lost")
    jobs.execute_job(operation)
    view = status(editor, path)
    assert not view["operation"]["can_authorize_retry"]
    retry = f"/api/v1/jobs/{operation}/retry"
    payload = {
        "expected_revision": view["operation"]["revision"],
        "acknowledge_possible_charge": True,
        "reason": "Повтор подтверждён сотрудником",
    }
    assert _post(other, retry, payload).status_code == 404
    assert (
        _post(editor, retry, {**payload, "acknowledge_possible_charge": False}).status_code == 422
    )
    denied = _post(editor, retry, payload)
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "retry_not_allowed"
    assert len(sent) == 1
    reconcile_received_request(sent[0])
    view = status(editor, path)
    assert view["operation"]["can_authorize_retry"]
    payload["expected_revision"] = view["operation"]["revision"]
    response = _post(editor, retry, payload)
    assert response.status_code == 202, response.text
    jobs.execute_job(UUID(response.json()["operation_id"]))
    assert len(sent) == 2
    successor = status(editor, response.json()["status_url"])
    assert successor["status"] == "done" and successor["version"] == view["version"]
    assert status(editor, path)["operation"]["state"] == "unknown"
