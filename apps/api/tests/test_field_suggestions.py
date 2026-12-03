"""Контекстные варианты пустого поля: опора, черновик, права и явный выбор."""

import json

import pytest

from app.ai.client import set_provider_override
from tests.test_interviews_proposals import ScriptedLLM, _draft, _persona

OPTIONS = {
    "options": [
        {
            "value": "Свободное время связано с гаражом и рыбалкой.",
            "rationale": "Опирается на увлечения из исходной легенды.",
            "basis": [{"path": "original_legend", "quote": "гараж, рыбалка"}],
        },
        {
            "value": "В быту важны занятия в гараже и отдых на рыбалке.",
            "rationale": "Другая осторожная формулировка того же контекста.",
            "basis": [{"path": "original_legend", "quote": "гараж, рыбалка"}],
        },
    ],
    "message": "",
}


@pytest.fixture
def provider():
    def use(*replies):
        llm = ScriptedLLM(*replies)
        set_provider_override(llm)
        return llm

    yield use
    set_provider_override(None)


def ask(api, persona, version, path="legend.life_situation", passport=None):
    return api.post(
        f"/api/v1/personas/{persona['id']}/field-suggestions",
        json={
            "version_id": version["id"],
            "expected_revision": version["revision"],
            "field_path": path,
            "passport": passport or version["passport"],
        },
    )


def test_grounded_variants_are_cached_and_apply_only_after_choice(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    llm = provider(OPTIONS)
    response = ask(ed, persona, version)
    assert response.status_code == 200, response.text
    items = response.json()["proposals"]
    assert len(items) == 2 and {p["proposed_certainty"] for p in items} == {"hypothesis"}
    assert items[0]["generator"]["basis"][0]["quote"] == "гараж, рыбалка"
    assert _draft(ed, persona["id"])["passport"] == version["passport"]
    assert ask(ed, persona, version).json()["proposals"][0]["id"] == items[0]["id"]
    assert len(llm.calls) == 1
    result = ed.post(
        f"/api/v1/personas/{persona['id']}/proposals/{items[0]['id']}/accept",
        json={"expected_revision": version["revision"]},
    )
    assert result.status_code == 200, result.text
    after = _draft(ed, persona["id"])
    value = after["passport"]["sections"]["legend"]["fields"]["life_situation"]
    assert value["value"] == items[0]["proposed_value"]
    assert value["source_kind"] == "ai_suggestion" and value["certainty"] == "hypothesis"
    repeated = ed.post(
        f"/api/v1/personas/{persona['id']}/proposals/{items[0]['id']}/accept",
        json={"expected_revision": after["revision"]},
    )
    assert repeated.status_code == 409
    all_items = ed.get(
        f"/api/v1/personas/{persona['id']}/proposals", params={"status": "all"}
    ).json()
    assert {p["status"] for p in all_items} == {"accepted", "stale"}


def test_uses_unsaved_context_without_saving_it(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    incoming = json.loads(json.dumps(version["passport"]))
    incoming["sections"]["legend"]["fields"]["occupation"].update(
        value="Библиотекарь", certainty="defined"
    )
    llm = provider(
        {
            "options": [
                {
                    "value": "Работает библиотекарем.",
                    "rationale": "Из заполненного редактором поля профессии.",
                    "basis": [{"path": "legend.occupation", "quote": "Библиотекарь"}],
                }
            ]
        }
    )
    response = ask(ed, persona, version, passport=incoming)
    assert response.status_code == 200
    assert "Библиотекарь" in json.dumps(llm.calls, ensure_ascii=False)
    assert _draft(ed, persona["id"])["passport"] == version["passport"]
    saved = ed.put(
        f"/api/v1/personas/{persona['id']}/versions/{version['id']}",
        json={"passport": incoming, "expected_revision": version["revision"]},
    )
    assert saved.status_code == 200
    proposal = response.json()["proposals"][0]
    result = ed.post(
        f"/api/v1/personas/{persona['id']}/proposals/{proposal['id']}/accept",
        json={"expected_revision": saved.json()["revision"]},
    )
    assert result.status_code == 200, result.text


def test_rejects_invented_basis_and_wrong_value_type(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    provider(
        {
            "options": [
                {
                    "value": "Механик",
                    "rationale": "Придуманная опора",
                    "basis": [{"path": "original_legend", "quote": "работает механиком"}],
                },
                {
                    "value": "Механик",
                    "rationale": "Несуществующее поле",
                    "basis": [{"path": "legend.fake", "quote": "гараж"}],
                },
                {
                    "value": ["рыбалка"],
                    "rationale": "Неверный тип значения",
                    "basis": [{"path": "original_legend", "quote": "рыбалка"}],
                },
            ]
        }
    )
    response = ask(ed, persona, version)
    assert response.status_code == 200 and response.json()["proposals"] == []
    assert response.json()["message"]


def test_unknown_is_a_valid_answer_and_name_alone_is_not_context(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    llm = provider(
        {"options": [], "message": "В легенде нет возраста. Уточните возрастной диапазон."}
    )
    response = ask(ed, persona, version, "legend.age_range")
    assert response.json()["proposals"] == [] and "возраста" in response.json()["message"]
    manual = ed.post(
        "/api/v1/personas", json={"display_name": "Тестовая персона", "mode": "manual"}
    ).json()
    empty = _draft(ed, manual["id"])
    assert ask(ed, manual, empty).json()["proposals"] == []
    assert len(llm.calls) == 1


def test_context_change_makes_field_suggestions_stale(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    provider(OPTIONS)
    proposal = ask(ed, persona, version).json()["proposals"][0]
    incoming = version["passport"]
    incoming["sections"]["legend"]["fields"]["occupation"].update(
        value="Учитель", certainty="defined"
    )
    saved = ed.put(
        f"/api/v1/personas/{persona['id']}/versions/{version['id']}",
        json={"passport": incoming, "expected_revision": version["revision"]},
    ).json()
    result = ed.post(
        f"/api/v1/personas/{persona['id']}/proposals/{proposal['id']}/accept",
        json={"expected_revision": saved["revision"]},
    )
    assert result.status_code == 409 and result.json()["error"]["code"] == "proposal_stale"


def test_access_locked_fields_and_revision(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    assert ask(ed, persona, version, "legend.full_name").status_code == 422
    assert ask(ed, persona, dict(version, revision=99)).status_code == 409
    admin = client_for("admin@example.org", ["admin"])
    assert ask(admin, persona, version).status_code == 403
    assert ask(ed, persona, version).status_code == 503


def test_list_field_accepts_grounded_tags(client_for, provider):
    ed = client_for("ed@example.org", ["editor"])
    persona = _persona(ed)
    version = _draft(ed, persona["id"])
    provider(
        {
            "options": [
                {
                    "value": ["рыбалка", "гараж"],
                    "rationale": "Оба увлечения прямо указаны в легенде.",
                    "basis": [{"path": "original_legend", "quote": "гараж, рыбалка"}],
                }
            ]
        }
    )
    response = ask(ed, persona, version, "experience.hobbies")
    assert response.status_code == 200
    proposal = response.json()["proposals"][0]
    accepted = ed.post(
        f"/api/v1/personas/{persona['id']}/proposals/{proposal['id']}/accept",
        json={"expected_revision": version["revision"]},
    )
    assert accepted.status_code == 200
    field = _draft(ed, persona["id"])["passport"]["sections"]["experience"]["fields"]["hobbies"]
    assert field["value"] == ["рыбалка", "гараж"]
    assert field["source_kind"] == "ai_suggestion" and field["certainty"] == "hypothesis"


pytestmark = pytest.mark.usefixtures("legacy_queue_inline")
