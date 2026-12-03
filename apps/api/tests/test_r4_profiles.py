"""Studio, managed skill snapshots, explicit review and payment fencing on PostgreSQL."""

import json
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from app import jobs, queue_store
from app.ai import persona_profile as profile
from app.ai.paid_steps import PaidStepContext
from app.config import VerifiedTariffSettings, get_settings
from app.db import session_factory
from app.models import PaidAttempt, PaidStep, SkillConfig
from app.passport import FIELD_TYPES
from tests.test_e040_analytics import runtime as runtime
from tests.test_e040_analytics import status

pytestmark = pytest.mark.usefixtures("runtime")

LEGEND = "Вымышленная персона. Работала библиотекарем. Дата переезда неизвестна."


@pytest.fixture
def editable_skill():
    yield
    with session_factory().begin() as db:
        db.get(SkillConfig, profile.SLUG).draft = None


def _persona(api, mode="ai_draft"):
    payload = {"display_name": "Вымышленная Лина", "mode": mode}
    if mode != "manual":
        payload["legend_text"] = LEGEND
    response = api.post("/api/v1/personas", json=payload)
    assert response.status_code == 201, response.text
    data = response.json()
    base = f"/api/v1/personas/{data['id']}"
    return base, f"{base}/versions/{data['draft_version']['id']}", data


def _post(api, url, body, key=None):
    return api.c.post(url, json=body, headers={**api._h(), "Idempotency-Key": key or str(uuid4())})


def _start(api, base, version, **extra):
    data = {"version_id": version["id"], "expected_revision": version["revision"], **extra}
    key = str(uuid4())
    response = _post(api, f"{base}/profile-runs", data, key)
    assert response.status_code == 202, response.text
    run = response.json()
    return run, f"{base}/profile-runs/{run['id']}", key


def _result(sections, household="Предположительно много читает"):
    values = {
        "legend": {
            "occupation": {
                "kind": "source",
                "value": "библиотекарем",
                "quote": "Работала библиотекарем",
            },
            "geography": {
                "kind": "source",
                "value": "Вымышленный город",
                "quote": "Вымышленный город",
            },
        },
        "family": {
            "household": {"kind": "hypothesis", "value": household},
            "family_status": {"kind": "hypothesis", "value": "Гипотеза о семье"},
        },
        "experience": {
            "work_history": {
                "kind": "source",
                "value": "Работала врачом",
                "quote": "Работала врачом",
            }
        },
        "character": {"traits": {"kind": "hypothesis", "value": ["внимательность"]}},
        "worldview": {"values": {"kind": "hypothesis", "value": ["проверка сведений"]}},
        "competence": {"knowledge_limits": {"kind": "hypothesis", "value": "Ограниченный опыт"}},
        "speech": {"humor": {"kind": "hypothesis", "value": "Сдержанный"}},
        "behavior": {"on_new_facts": {"kind": "hypothesis", "value": "Проверит источник"}},
        "limits": {"known_unknowns": {"kind": "hypothesis", "value": ["Дата переезда"]}},
    }
    return {
        "sections": {
            key: {"fields": values[key], "narrative_hypothesis": f"Описание {key}"}
            for key in sections
        },
        "conflicts": [
            {"paths": ["experience.work_history"], "text": "Расхождение сведений об опыте"}
        ],
        "questions": [{"paths": ["legend.geography"], "text": "Где жила персона до переезда?"}],
    }


def _provider(monkeypatch, response=None, *, lost=False, model="simulator"):
    if not hasattr(PaidStepContext, "tariff_for"):
        pytest.skip("Requires the coordinated POLISH-30 transport")
    settings = get_settings()
    monkeypatch.setattr(settings, "ai_monthly_budget_rub", Decimal("100"))
    monkeypatch.setattr(
        settings,
        "ai_verified_tariffs",
        [
            VerifiedTariffSettings(
                provider="synthetic.invalid",
                endpoint="/v1/chat/completions",
                model="simulator",
                version="mock-v1",
                evidence_ref="in-process R4 fixture",
                max_input_tokens=0,
                max_output_tokens=8000,
                input_rub_per_million=Decimal(0),
                output_rub_per_million=Decimal(0),
                fixed_rub=Decimal("0.25"),
            )
        ],
    )
    calls = []

    def send(request):
        calls.append(json.loads(request.content))
        assert request.url.host == "synthetic.invalid"
        assert calls[-1]["model"] == "simulator"
        with session_factory()() as db:
            attempt = db.scalar(
                select(PaidAttempt)
                .join(PaidStep)
                .where(
                    PaidAttempt.client_request_id == UUID(request.headers["x-client-request-id"])
                )
            )
            assert attempt is not None and attempt.send_consumed_at is not None
        if lost:
            raise httpx.ReadTimeout("Синтетическая потеря ответа")
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": json.dumps(response)}}],
                "usage": {"cost_rub": 0.25},
            },
        )

    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return calls


def _execute(run):
    jobs.execute_job(UUID(run["operation"]["id"]))


def _edit(api, url, version, section, field, value):
    body = version["passport"]
    if field == "narrative":
        body["sections"][section]["narrative"] = value
    else:
        body["sections"][section]["fields"][field].update(
            value=value,
            certainty="defined" if value is not None else "unknown",
        )
    response = api.put(url, json={"passport": body, "expected_revision": version["revision"]})
    assert response.status_code == 200, response.text
    return response.json()


def test_full_profile_and_explicit_apply_preserve_editor_changes(client_for, monkeypatch):
    editor = client_for("profile-editor@example.invalid", ["editor"])
    admin = client_for("profile-admin@example.invalid", ["admin"])
    operator = client_for("profile-operator@example.invalid", ["operator"])
    base, version_url, persona = _persona(editor)
    initial = _edit(
        editor, version_url, status(editor, version_url), "family", "family_status", "Правка"
    )
    run, path, key = _start(editor, base, initial)
    assert set(run["sections"]) == set(FIELD_TYPES)
    assert "family.family_status" in run["protected_paths"]
    assert admin.get(path).status_code == 200 and operator.get(path).status_code == 403
    assert (
        admin.post(f"{path}/apply", json={"expected_revision": initial["revision"]}).status_code
        == 403
    )
    calls = _provider(monkeypatch, _result(FIELD_TYPES))
    _execute(run)
    _execute(run)
    assert len(calls) == 1
    assert status(editor, version_url)["passport"] == initial["passport"]
    result = status(editor, path)
    assert result["status"] == "done" and result["operation"]["state"] == "done"
    assert result["confirmed_cost_rub"].rstrip("0") == "0.25"
    assert result["model"] == "simulator" and result["skill_version"] == "1.0"
    assert result["result"]["source_id"] == persona["source_materials"][0]["id"]
    assert "experience.work_history" in result["result"]["unknown_paths"]
    assert "legend.geography" in result["result"]["unknown_paths"]
    assert result["result"]["questions"] and result["result"]["conflicts"]

    # A revision change after generation protects the newly edited narrative too.
    edited = _edit(editor, version_url, initial, "family", "narrative", "Ручной нарратив")
    stale = editor.post(f"{path}/apply", json={"expected_revision": initial["revision"]})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "revision_conflict"
    review = editor.post(f"{path}/apply", json={"expected_revision": edited["revision"]})
    assert review.status_code == 200, review.text
    assert review.json()["skipped_paths"]["family.narrative"] == "manual"
    passport = status(editor, version_url)["passport"]["sections"]
    assert passport["legend"]["fields"]["occupation"]["source_kind"] == "original_legend"
    assert passport["family"]["fields"]["household"]["certainty"] == "hypothesis"
    assert passport["family"]["fields"]["family_status"]["value"] == "Правка"
    assert passport["family"]["narrative"] == "Ручной нарратив"
    assert passport["experience"]["fields"]["work_history"]["certainty"] == "unknown"
    assert status(editor, base)["active_version"] is None
    assert status(editor, path)["review"] == review.json()
    repeat = _post(
        editor,
        f"{base}/profile-runs",
        {
            "version_id": initial["id"],
            "expected_revision": initial["revision"],
        },
        key,
    )
    assert repeat.status_code == 202 and repeat.json()["id"] == run["id"]

    current = status(editor, version_url)
    followup, followup_path, _ = _start(editor, base, current, sections=["legend"])
    answer = _result(["legend"])
    answer["questions"] = []
    answer["sections"]["legend"]["fields"]["occupation"] = {
        "kind": "hypothesis",
        "value": "Возможно, была врачом",
    }
    later_calls = _provider(monkeypatch, answer)
    _execute(followup)
    assert len(later_calls) == 1
    assert status(editor, followup_path)["result"]["questions"]
    protected_source = editor.post(
        f"{followup_path}/apply", json={"expected_revision": current["revision"]}
    )
    assert protected_source.status_code == 200
    assert protected_source.json()["skipped_paths"]["legend.occupation"] == "source"
    assert (
        status(editor, version_url)["passport"]["sections"]["legend"]["fields"]["occupation"][
            "value"
        ]
        == "библиотекарем"
    )


def test_regenerate_selected_sections_preserves_cleared_values_and_other_sections(
    client_for, monkeypatch
):
    api = client_for("repeat-editor@example.invalid", ["editor"])
    base, version_url, _ = _persona(api, "legend")
    first = status(api, version_url)
    run, path, _ = _start(api, base, first, sections=["family", "speech"])
    calls = _provider(monkeypatch, _result(["family", "speech"]))
    _execute(run)
    applied = api.post(f"{path}/apply", json={"expected_revision": first["revision"]})
    assert applied.status_code == 200, applied.text
    edited = _edit(api, version_url, status(api, version_url), "family", "family_status", None)
    baseline = edited["passport"]["sections"]
    second, second_path, _ = _start(api, base, edited, sections=["family"])
    second_calls = _provider(monkeypatch, _result(["family"], "Новое предположение"))
    _execute(second)
    review = api.post(f"{second_path}/apply", json={"expected_revision": edited["revision"]})
    assert review.status_code == 200, review.text
    assert len(calls) == len(second_calls) == 1
    result = status(api, version_url)["passport"]["sections"]
    assert result["family"]["fields"]["family_status"]["value"] is None
    assert result["family"]["fields"]["household"]["value"] == "Новое предположение"
    assert {key: value for key, value in result.items() if key != "family"} == {
        key: value for key, value in baseline.items() if key != "family"
    }


def test_registry_snapshot_preview_and_incomplete_result(client_for, monkeypatch, editable_skill):
    api = client_for("profile-registry@example.invalid", ["editor"])
    slug = f"/api/v1/skills/{profile.SLUG}"
    assert status(api, "/api/v1/skills?input_kind=persona_profile")[0]["slug"] == profile.SLUG
    assert status(api, slug)["published"][0]["definition"]["instruction"] == profile.SYSTEM
    created = api.put(
        f"{slug}/draft",
        json={
            "expected_revision": 0,
            "definition": {"instruction": "Инструкция Р4, ревизия 1"},
        },
    )
    assert created.status_code == 200, created.text
    base, version_url, _ = _persona(api, "legend")
    version = status(api, version_url)
    run, path, _ = _start(api, base, version, sections=["family"], skill_draft_revision=1)
    assert (
        api.put(
            f"{slug}/draft",
            json={
                "expected_revision": 1,
                "definition": {"instruction": "Ревизия 2"},
            },
        ).status_code
        == 200
    )
    calls = _provider(monkeypatch, _result(["family"]))
    _execute(run)
    assert "Инструкция Р4, ревизия 1" in calls[0]["messages"][0]["content"]
    assert status(api, path)["status"] == "done"
    assert (
        api.post(f"{path}/apply", json={"expected_revision": version["revision"]}).status_code
        == 409
    )

    regular, regular_path, _ = _start(api, base, version, sections=["family", "speech"])
    calls = _provider(monkeypatch, _result(["family"]))
    _execute(regular)
    view = status(api, regular_path)
    assert view["operation"]["reason_code"] == "invalid_result"
    assert view["result"] is None and len(calls) == 1
    assert (
        api.post(
            f"{regular_path}/apply", json={"expected_revision": version["revision"]}
        ).status_code
        == 409
    )


def test_unknown_payment_holds_other_profile_requests_and_manual_requires_source(
    client_for, monkeypatch
):
    api = client_for("lost-editor@example.invalid", ["editor"])
    base, version_url, _ = _persona(api, "manual")
    version = status(api, version_url)
    body = {"version_id": version["id"], "expected_revision": version["revision"]}
    err = _post(api, f"{base}/profile-runs", body)
    assert err.status_code == 409 and err.json()["error"]["code"] == "original_legend_required"

    base, version_url, _ = _persona(api, "legend")
    version = status(api, version_url)
    queued, path, _ = _start(api, base, version, sections=["family"])
    called = _provider(monkeypatch, lost=True)
    _execute(queued)
    jobs.maintenance()
    _execute(queued)
    result = status(api, path)
    assert result["operation"]["state"] == "unknown" and result["cost_uncertain"]
    assert result["result"] is None
    conflict = _post(
        api,
        f"{base}/profile-runs",
        {
            "version_id": version["id"],
            "expected_revision": version["revision"],
            "sections": ["speech"],
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "payment_confirmation_required"
    assert len(called) == 1
    assert not result["operation"]["can_authorize_retry"]
    retry_url = f"/api/v1/jobs/{queued['operation']['id']}/retry"
    retry_body = {
        "expected_revision": result["operation"]["revision"],
        "acknowledge_possible_charge": True,
        "reason": "Явное решение в тесте",
    }
    denied = _post(api, retry_url, retry_body)
    assert denied.status_code == 409
    assert denied.json()["error"]["details"]["reason_code"] == "ai_budget_uncertain"
    sent = _provider(monkeypatch, _result(["family"]))
    jobs.maintenance()
    assert sent == []
    with session_factory()() as db:
        attempt_id = db.scalar(select(PaidAttempt.id).where(PaidAttempt.state == "unknown"))
    assert attempt_id is not None
    assert (
        queue_store.record_receipt(
            attempt_id,
            "financial_only",
            {
                "amount": "0.25",
                "currency": "RUB",
                "cost_kind": "manual_invoice",
            },
        )
        == "recorded"
    )
    jobs.maintenance()
    assert sent == []
    result = status(api, path)
    assert result["operation"]["state"] == "unknown"
    assert result["operation"]["can_authorize_retry"]
    retry_body["expected_revision"] = result["operation"]["revision"]
    retry = _post(api, retry_url, retry_body)
    assert retry.status_code == 202, retry.text
    retry_id = UUID(retry.json()["operation_id"])
    jobs.execute_job(retry_id)
    jobs.execute_job(retry_id)
    retried = status(api, retry.json()["status_url"])
    assert len(sent) == 1 and retried["status"] == "done"
    assert retried["input_digest"] == queued["input_digest"]
