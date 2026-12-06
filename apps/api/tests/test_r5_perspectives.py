"""R5.3 task-context and E-040 regressions with synthetic passports and transport."""

import json
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select

from app import jobs
from app.ai import persona_analyst
from app.config import get_settings
from app.db import session_factory
from app.models import AnalysisTask, KnowledgeItem, PaidAttempt, PaidStep, Persona, PersonaVersion
from app.passport import PassportField, content_hash, empty_passport
from app.services import task_context
from app.topic_dossier import Claim, ClaimSource, Dossier
from tests import test_r5_material_context as r5_fixtures
from tests.test_e040_analytics import due
from tests.test_r5_material_context import TODAY, _active, _principal

dispatched = r5_fixtures.dispatched

LEGEND_MARKER = "ВЫМЫШЛЕННЫЙ ФАКТ: мост построили в 1989 году"


@pytest.fixture(autouse=True)
def cleanup():
    yield
    with session_factory().begin() as db:
        db.execute(delete(AnalysisTask))


def _passport(trait, *, approved=True):
    passport = empty_passport()
    passport.sections["legend"].fields["full_name"] = PassportField(
        value=f"Перспектива {trait}", certainty="defined", editor_approved=True
    )
    passport.sections["legend"].fields["life_situation"] = PassportField(
        value=LEGEND_MARKER, certainty="defined", editor_approved=True
    )
    passport.sections["character"].fields["traits"] = PassportField(
        value=[trait], certainty="defined", editor_approved=True
    )
    with session_factory().begin() as db:
        persona = Persona(display_name="Имя из черновика", status="active" if approved else "draft")
        db.add(persona)
        db.flush()
        version = PersonaVersion(
            persona_id=persona.id,
            version_major=1,
            version_minor=0,
            state="active" if approved else "draft",
            schema_version=1,
            approved_at=jobs.queue.db_now(db) if approved else None,
            passport=passport.model_dump(mode="json"),
            content_hash=content_hash(passport),
        )
        db.add(version)
        db.flush()
        if approved:
            persona.active_version_id = version.id
        return persona.id, version.id


def _create(api, ids, *, key=None, topic=None):
    form = {"title": (None, "Работа моста"), "publication": (None, "График ремонта моста")}
    if topic:
        form["topic_id"] = (None, str(topic))
    return api.c.post(
        "/api/v1/tasks",
        files=[*form.items(), *(("persona_ids", (None, str(item))) for item in ids)],
        headers={**api._h(), "Idempotency-Key": str(key or uuid4())},
    )


def _transport(monkeypatch, *, mode):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_base_url", "https://synthetic.invalid/v1")
    monkeypatch.setattr(settings, "llm_model", "fixture")
    monkeypatch.setattr(settings, "llm_model_check", "fixture")
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic"))
    calls = []
    connection_failures = []

    def send(request):
        assert request.url.host == "synthetic.invalid"
        data = json.loads(request.content)
        with session_factory()() as db:
            attempt = db.scalar(
                select(PaidAttempt).where(
                    PaidAttempt.client_request_id == UUID(request.headers["X-Client-Request-Id"])
                )
            )
            assert attempt is not None and attempt.send_consumed_at is not None
        comparing = "analytical_lenses" in data["messages"][1]["content"]
        if comparing and mode == "connect_once" and not connection_failures:
            connection_failures.append(True)
            raise httpx.ConnectTimeout("Синтетический сбой до отправки")
        calls.append(data)
        if not comparing:
            payload = {"summary": "Материал о ремонте моста"}
        else:
            assert LEGEND_MARKER not in json.dumps(data, ensure_ascii=False)
            inputs = json.loads(data["messages"][1]["content"])
            assert [
                lens["characteristics"]["character.traits"]["value"]
                for lens in inputs["analytical_lenses"]
            ] == [["Сроки"], ["Доступ"]]
            assert all("characteristics" not in evidence for evidence in inputs["event_evidence"])
            assert any(entry["kind"] == "confirmed" for entry in inputs["event_evidence"])
            if mode == "lost":
                raise httpx.ReadTimeout("Синтетическая потеря ответа")
            payload = {
                "perspectives": [
                    {
                        "persona": "P1",
                        "attention": [
                            {"focus": "timing", "evidence": ["E1"], "gap": True},
                            {"focus": "evidence", "evidence": ["E2"], "gap": True},
                        ],
                    },
                    {
                        "persona": "P2",
                        "attention": [
                            {"focus": "access", "evidence": ["E1"], "gap": False},
                            {"focus": "evidence", "evidence": ["E2"], "gap": True},
                        ],
                    },
                ]
            }
            if mode == "invented":
                payload["perspectives"][0]["attention"][0]["fact"] = LEGEND_MARKER
            if mode == "foreign_ref":
                payload["perspectives"][0]["attention"][0]["evidence"] = ["P1"]

        return httpx.Response(
            200,
            json={
                "model": "fixture",
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"cost_rub": 0},
            },
        )

    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return calls


@pytest.mark.parametrize("mode", ["success", "lost", "invented", "foreign_ref", "connect_once"])
def test_worker_comparison_is_grounded_and_paid_once_per_stage(
    client_for, dispatched, monkeypatch, mode
):
    operator = client_for("perspectives@example.invalid", ["operator"])
    editor = client_for("editor@example.invalid", ["editor"])
    topic, topic_version = _active(
        editor,
        Dossier(
            summary="Ремонт моста",
            claims=[
                Claim(
                    text="График ремонта моста опубликован",
                    status="verified",
                    sources=[ClaimSource(url="https://synthetic.invalid/bridge")],
                )
            ],
        ),
    )
    left, first_version = _passport("Сроки")
    right, second_version = _passport("Доступ")
    requests = _transport(monkeypatch, mode=mode)
    key = uuid4()
    accepted = _create(operator, [left, right], key=key, topic=topic)
    assert accepted.status_code == 202, accepted.text
    assert _create(operator, [left, right], key=key, topic=topic).json() == accepted.json()
    assert _create(operator, [right, left], key=key, topic=topic).status_code == 409
    operation = dispatched[0]
    path = f"/api/v1/tasks/{accepted.json()['id']}"
    jobs.execute_job(operation)
    if mode == "connect_once":
        assert operator.get(path).json()["operation"]["state"] == "retry"
        assert len(requests) == 1
        due(operation)
    jobs.execute_job(operation)
    view = operator.get(path).json()
    assert len(requests) == 2, view
    assert [ref["name"] for ref in view["passports"]] == ["Перспектива Сроки", "Перспектива Доступ"]
    assert {ref["version_id"] for ref in view["passports"]} == {
        str(first_version),
        str(second_version),
    }
    with session_factory()() as db:
        steps = list(db.scalars(select(PaidStep).where(PaidStep.operation_id == operation)))
        assert {step.stage for step in steps} == {
            "understanding",
            "task-perspectives",
        }
    if mode not in ("success", "connect_once"):
        assert view["operation"]["state"] == ("unknown" if mode == "lost" else "failed")
        assert view["perspectives"] is None and view["context"] is None
        return
    assert view["operation"]["state"] == "done"
    assert view["context"]["topic"]["version_id"] == str(topic_version)
    assert view["perspectives"]["skill"] == persona_analyst.SLUG
    assert view["perspectives"]["version"] == "1.0"
    assert view["perspectives"]["context_digest"] and view["perspectives"]["definition_digest"]
    assert view["perspectives"]["shared_focuses"] == ["evidence"]
    a, b = [entry["attention"][0] for entry in view["perspectives"]["perspectives"]]
    assert a["focus"] == "timing" and a["information_gap"]
    assert b["focus"] == "access" and b["information_gap"] is None
    with session_factory().begin() as db:
        db.get(Persona, left).status = "archived"
    redacted = operator.get(path).json()
    assert redacted["perspective_status"] == "passports_no_longer_current"
    assert redacted["perspectives"] is None and redacted["context"]["topic"]


def test_rejects_draft_and_stops_before_transport_if_persona_withdrawn(
    client_for, dispatched, monkeypatch
):
    api = client_for("operator@example.invalid", ["operator"])
    draft, _ = _passport("Черновик", approved=False)
    assert _create(api, [draft]).status_code == 404
    active, _ = _passport("Сроки")
    assert _create(api, [active, active]).status_code == 422
    calls = _transport(monkeypatch, mode="success")
    response = _create(api, [active])
    assert response.status_code == 202, response.text
    with session_factory().begin() as db:
        db.get(Persona, active).status = "archived"
    jobs.execute_job(dispatched[0])
    result = api.get(f"/api/v1/tasks/{response.json()['id']}").json()
    assert result["operation"]["state"] == "failed"
    assert result["operation"]["reason_code"] == "input_changed"
    assert calls == []


def test_topic_materials_augment_global_and_restricted_claim_source_is_not_confirmation(
    client_for, make_user
):
    editor = client_for("evidence@example.invalid", ["editor"])
    reader = _principal(make_user("reader@example.invalid", ["editor"]), ["editor"])
    operator = _principal(make_user("operator@example.invalid", ["operator"]), ["operator"])
    base = editor.post(
        "/api/v1/knowledge/texts", json={"title": "Источник", "text": "Ремонт моста"}
    )
    assert base.status_code == 201
    known = Claim(
        text="Ремонт моста идёт",
        status="verified",
        sources=[ClaimSource(knowledge_item_id=UUID(base.json()["id"]))],
    )
    topic, _ = _active(editor, Dossier(summary="Ремонт моста", claims=[known]))
    other, _ = _active(editor, Dossier(summary="Ремонт площади"))
    for topic_id, label in [(topic, "Локальный график"), (other, "Чужой график")]:
        result = editor.post(
            "/api/v1/knowledge/texts",
            json={
                "title": label,
                "text": f"{label} ремонта моста",
                "layer": "topic",
                "topic_ids": [str(topic_id)],
            },
        )
        assert result.status_code == 201, result.text
    with session_factory().begin() as db:

        def context(principal):
            return task_context.build(
                db,
                principal,
                content="Ремонт моста",
                today=TODAY,
                selected_topic=topic,
                use_semantic=False,
            )

        result = context(reader)
        assert [item.title for item in result.knowledge] == ["Локальный график", "Источник"]
        assert result.status == "ready"
        restricted = context(operator)
        assert not restricted.knowledge and not restricted.confirmed
        db.get(KnowledgeItem, UUID(base.json()["id"])).archived_at = jobs.queue.db_now(db)
        db.flush()
        stale = context(reader)
        assert stale.status == "insufficient_evidence" and not stale.confirmed


def test_ambiguous_context_skips_perspective_send(client_for, dispatched, monkeypatch):
    editor = client_for("ambiguity-editor@example.invalid", ["editor"])
    operator = client_for("ambiguity-operator@example.invalid", ["operator"])
    _active(editor, Dossier(summary="График ремонта моста"))
    _active(editor, Dossier(summary="Опубликован график ремонта моста"))
    left, _ = _passport("Сроки")
    right, _ = _passport("Доступ")
    requests = _transport(monkeypatch, mode="success")
    response = _create(operator, [left, right])
    assert response.status_code == 202, response.text
    jobs.execute_job(dispatched[0])
    view = operator.get(f"/api/v1/tasks/{response.json()['id']}").json()
    assert len(requests) == 1
    assert view["operation"]["state"] == "done"
    assert view["perspective_status"] == "topic_selection_required"
    assert view["perspectives"] is None and len(view["context"]["candidates"]) == 2
