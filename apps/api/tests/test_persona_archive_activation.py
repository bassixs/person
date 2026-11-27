from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.ai.client import set_provider_override
from app.config import get_settings
from app.services import personas
from tests.test_lab_activation import CLEAN, SIM, ScriptedLLM, judge

pytestmark = pytest.mark.usefixtures("legacy_queue_inline")


def _completed_checks(api, path):
    set_provider_override(ScriptedLLM(CLEAN, SIM, judge()))
    try:
        for url, body in (("validations", {"kind": "final"}), ("lab/runs", {})):
            response = api.post(f"{path}/{url}", json=body)
            assert response.status_code == 202, response.text
        version_id = api.get(path).json()["draft_version"]["id"]
        check = api.get(f"{path}/activation-check", params={"version_id": version_id})
        assert check.json()["blockers"] == []
    finally:
        set_provider_override(None)


@pytest.fixture
def ready_persona(client_for, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_base_url", "https://synthetic.invalid")
    monkeypatch.setattr(get_settings(), "llm_model_final", ScriptedLLM.model)
    api = client_for("editor@example.org", ["editor"])
    response = api.post("/api/v1/personas", json={"display_name": "Готовая персона"})
    assert response.status_code == 201, response.text
    data = response.json()
    path = f"/api/v1/personas/{data['id']}"
    _completed_checks(api, path)
    return api, path, data["draft_version"]["id"]


def _assert_archive_blocker(response):
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "activation_blocked"
    assert [blocker["code"] for blocker in error["details"]] == ["persona_archived"]


def test_archived_persona_cannot_replace_active_version(ready_persona):
    api, path, original_id = ready_persona
    assert api.post(f"{path}/activate", json={"version_id": original_id}).status_code == 200
    response = api.post(f"{path}/versions")
    assert response.status_code == 201, response.text
    version = response.json()
    _completed_checks(api, path)
    body = {"version_id": version["id"]}

    response = api.post(f"{path}/archive")
    assert response.status_code == 200
    before = response.json()
    assert before["status"] == "archived"
    assert before["active_version"]["id"] == original_id
    assert before["draft_version"]["id"] == version["id"]

    preview = api.get(f"{path}/activation-check", params=body)
    assert [b["code"] for b in preview.json()["blockers"]] == ["persona_archived"]
    _assert_archive_blocker(api.post(f"{path}/activate", json=body))
    assert api.get(path).json() == before
    events = api.get(f"{path}/history").json()
    assert sum(event["action"] == "persona.activate" for event in events) == 1
    assert any(
        event["action"] == "persona.activate_rejected"
        and event["details"]["blockers"] == ["persona_archived"]
        for event in events
    )

    assert api.post(f"{path}/unarchive").status_code == 200
    response = api.post(f"{path}/activate", json=body)
    assert response.status_code == 200, response.text
    assert api.get(path).json()["active_version"]["id"] == version["id"]


@pytest.mark.parametrize("delayed_action", ["activate", "archive"])
def test_archive_and_activation_use_latest_persona_status(
    ready_persona, client_for, monkeypatch, delayed_action
):
    api, path, version_id = ready_persona
    other = client_for("other-editor@example.org", ["editor"])
    entered = Event()
    resume = Event()
    operation = getattr(personas, delayed_action)

    def wait_after_route_loaded_persona(db, principal, persona, *args):
        assert persona.status == "draft"
        entered.set()
        assert resume.wait(timeout=10)
        return operation(db, principal, persona, *args)

    monkeypatch.setattr(personas, delayed_action, wait_after_route_loaded_persona)
    body = {"version_id": version_id}
    with ThreadPoolExecutor(max_workers=1) as executor:
        if delayed_action == "activate":
            pending = executor.submit(api.post, f"{path}/activate", json=body)
        else:
            pending = executor.submit(api.post, f"{path}/archive")
        try:
            assert entered.wait(timeout=10)
            if delayed_action == "activate":
                first = other.post(f"{path}/archive")
            else:
                first = other.post(f"{path}/activate", json=body)
            assert first.status_code == 200, first.text
        finally:
            resume.set()
        second = pending.result(timeout=10)

    current = api.get(path).json()
    assert current["status"] == "archived"
    if delayed_action == "activate":
        _assert_archive_blocker(second)
        assert current["active_version"] is None
        assert current["draft_version"]["id"] == version_id
    else:
        assert second.status_code == 200, second.text
        assert current["active_version"]["id"] == version_id
        restored = api.post(f"{path}/unarchive")
        assert restored.status_code == 200
        assert restored.json()["status"] == "active"
