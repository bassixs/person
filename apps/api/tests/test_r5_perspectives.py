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
from app.passport import TRAIT_KEYS, PassportField, Portrait, Trait, content_hash, empty_passport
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
    passport.sections["limits"].fields["provenance_notes"] = PassportField(
        value="Служебное происхождение: запросить интервью",
        certainty="defined",
        editor_approved=True,
    )
    if trait in {"Сроки", "Внимателен к деталям"}:
        passport.sections["legend"].fields["occupation"] = PassportField(
            value="Автомеханик", certainty="defined", editor_approved=False
        )
        passport.sections["experience"].fields["work_history"] = PassportField(
            value="Привык сверять сметы", certainty="defined", editor_approved=False
        )
    passport.sections["character"].fields["traits"] = PassportField(
        value=[trait], certainty="defined", editor_approved=True
    )
    if trait == "Внимателен к деталям":
        passport.schema_version = 2
        passport.portrait = Portrait(text="Сначала просит показать результаты измерений")
        passport.traits = {
            k: Trait(value=2, certainty="defined", rationale="Сдержан") for k in TRAIT_KEYS
        }
        passport.sections["family"].fields["family_status"] = PassportField(
            value="Разведён", certainty="defined"
        )
        passport.sections["experience"].narrative = "Работал на СТО"
        passport.sections["speech"].fields["vocabulary"] = PassportField(
            value="Предпочитает конкретику", certainty="hypothesis"
        )
        passport.sections["competence"].fields["knowledge_areas"] = PassportField(
            value=["Диагностика тормозов"], certainty="defined"
        )
        passport.sections["limits"].fields["editor_restrictions"] = PassportField(
            value="Не даёт юридических советов", certainty="defined"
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
            schema_version=passport.schema_version,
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
    monkeypatch.setattr(settings, "llm_model", "claude-sonnet-5.5")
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
        assert data["model"] == ("claude-sonnet-5.5" if comparing else "fixture")
        assert "Служебное происхождение" not in json.dumps(data, ensure_ascii=False)
        if comparing and mode == "connect_once" and not connection_failures:
            connection_failures.append(True)
            raise httpx.ConnectTimeout("Синтетический сбой до отправки")
        calls.append(data)
        if not comparing:
            payload = {"summary": "Материал о ремонте моста"}
        elif mode == "garage":
            inputs = json.loads(data["messages"][1]["content"])
            (lens,) = inputs["analytical_lenses"]
            fields = lens["characteristics"]
            assert fields["legend.occupation"]["value"] == "Автомеханик"
            assert fields["character.traits"]["value"] == ["Внимателен к деталям"]
            assert fields["experience.work_history"]["value"] == "Привык сверять сметы"
            assert fields["legend.life_situation"]["value"] == LEGEND_MARKER
            assert fields["portrait"]["value"].startswith("Сначала")
            assert fields["family.family_status"]["value"] == "Разведён"
            assert fields["experience.narrative"]["value"] == "Работал на СТО"
            assert fields["speech.vocabulary"]["certainty"] == "hypothesis"
            assert fields["competence.knowledge_areas"]["value"] == ["Диагностика тормозов"]
            assert all(fields["traits." + k]["rationale"] == "Сдержан" for k in TRAIT_KEYS)
            assert "limits.provenance_notes" not in fields
            assert "editor_approved" not in repr(lens) and "persona_id" not in lens
            assert lens["editor_restrictions"] == "Не даёт юридических советов"
            assert LEGEND_MARKER not in repr(inputs["event_evidence"])
            refs = inputs["event_evidence"]
            primary = next(e["ref"] for e in refs if "предварительную смету" in e["text"])
            comment = next(e["ref"] for e in refs if "не приписали лишнего" in e["text"])
            payload = {
                "perspectives": [
                    {
                        "persona": "P1",
                        "attention": [
                            {
                                "focus": "evidence",
                                "evidence": [primary, comment],
                                "gap": True,
                                "quote": "список выявленных неисправностей и предварительную смету",
                                "analysis": "Внимательный к деталям механик различает смету на ремонт и результаты измерений. Для независимой проверки ему важны сами показания.",
                                "question": "Получит ли водитель вместе со сметой результаты измерений тормозов?",
                                "basis": [
                                    "legend.occupation",
                                    "character.traits",
                                    "experience.work_history",
                                ],
                            }
                        ],
                    }
                ]
            }
        else:
            inputs = json.loads(data["messages"][1]["content"])
            assert LEGEND_MARKER not in repr(inputs["event_evidence"])
            assert LEGEND_MARKER in repr(inputs["analytical_lenses"])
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
            one, two = inputs["analytical_lenses"]
            assert one["characteristics"]["legend.occupation"]["value"] == "Автомеханик"
            assert (
                one["characteristics"]["experience.work_history"]["value"] == "Привык сверять сметы"
            )
            assert "legend.occupation" not in two["characteristics"]
            assert "График ремонта моста" in inputs["event_evidence"][0]["text"]
            for row in payload["perspectives"]:
                for i, point in enumerate(row["attention"]):
                    point.update(
                        evidence=["E1", "E2"] if i else ["E1"],
                        quote="График ремонта моста",
                        basis=["experience.work_history"]
                        if row["persona"] == "P1"
                        else ["character.traits"],
                        analysis="Привычка сверять сметы заставляет искать этапы ремонта."
                        if row["persona"] == "P1"
                        else "Для планирования поездок важно, можно ли проехать по мосту.",
                        question=(
                            "Какие работы запланированы на мосту?"
                            if row["persona"] == "P1"
                            else "Будет ли проезд по мосту открыт?"
                        )
                        if not i
                        else "Где опубликован график ремонта?",
                    )
            if mode == "note_basis":
                payload["perspectives"][0]["attention"][0]["basis"] = ["limits.provenance_notes"]
            if mode == "foreign_basis":
                payload["perspectives"][1]["attention"][0]["basis"] = ["legend.occupation"]
            if mode == "fake_quote":
                payload["perspectives"][0]["attention"][0]["quote"] = "Несуществующий фрагмент"
            if mode == "template":
                payload["perspectives"][0]["attention"][0]["question"] = persona_analyst.QUESTIONS[
                    "timing"
                ]
            if mode == "invented":
                payload["perspectives"][0]["attention"][0]["fact"] = LEGEND_MARKER
            if mode == "foreign_ref":
                payload["perspectives"][0]["attention"][0]["evidence"] = ["P1"]

        return httpx.Response(
            200,
            json={
                "model": "fixture" if comparing and mode == "mismatch" else data["model"],
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"cost_rub": 0},
            },
        )

    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return calls


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "lost",
        "invented",
        "foreign_ref",
        "mismatch",
        "foreign_basis",
        "note_basis",
        "fake_quote",
        "template",
        "connect_once",
    ],
)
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
    assert "сметы" in a["analysis"] and "проехать" in b["analysis"]
    assert a["question"] != b["question"] and a["quote"] == "График ремонта моста"
    assert a["basis"] == ["experience.work_history"]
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


def test_garage_trial_without_approved_topic(client_for, dispatched, monkeypatch):
    api = client_for("garage@example.invalid", ["operator"])
    person, _ = _passport("Внимателен к деталям")
    calls = _transport(monkeypatch, mode="garage")
    materials = {
        "title": "Бесплатная диагностика старых автомобилей — где подвох?",
        "publication": "Вымышленная новость для испытания. В Калуге запускают месячную акцию для владельцев автомобилей старше десяти лет. По субботам на трёх партнёрских СТО бесплатно проверят тормоза, рулевое управление и подвеску. По итогам водитель получит список выявленных неисправностей и предварительную смету. Организаторы обещают, что ремонт можно сделать в любом сервисе. На первом этапе предусмотрено 300 мест. Для записи просят указать телефон и госномер. Станциям компенсируют расходы за каждую проведённую диагностику.",
        "comment": "У меня машине 14 лет. Скажут, что тормоза плохие, и не выпустят, пока не заплачу за ремонт? И кто проверит, что мне не приписали лишнего, если та же станция потом зарабатывает на запчастях?",
        "persona_ids": str(person),
        "prepare_result": "true",
    }
    run = api.c.post(
        "/api/v1/tasks",
        files={k: (None, v) for k, v in materials.items()},
        headers={**api._h(), "Idempotency-Key": str(uuid4())},
    )
    assert run.status_code == 202, run.text
    jobs.execute_job(dispatched[0])
    jobs.execute_job(dispatched[0])
    result = api.get("/api/v1/tasks/" + run.json()["id"]).json()
    assert result["perspective_status"] == "done", result["operation"]
    assert result["perspectives"]["model"] == "claude-sonnet-5.5"
    assert result["perspectives"]["rules_version"] == "3"
    assert result["context"]["confirmed"] == []
    assert result["output_status"] == "insufficient_evidence" and not result["output"]["variants"]
    point = result["perspectives"]["perspectives"][0]["attention"][0]
    assert point["quote"] in materials["publication"]
    assert "механик" in point["analysis"] and "тормозов" in point["question"]
    assert "механик" not in json.dumps(result["output"], ensure_ascii=False)
    assert len(calls) == 2
