from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from uuid import UUID

import pytest

from app.ai.lab import SUITE, SUITE_VERSION
from app.db import session_factory
from app.models import LabResult, LabRun, ValidationRun
from app.services import personas


def _completed_checks(persona_id, version):
    # Persist successful reports independently of the AI providers.
    run_fields = {
        "persona_id": UUID(persona_id),
        "version_id": UUID(version["id"]),
        "content_hash": version["content_hash"],
        "status": "done",
        "finished_at": datetime.now(UTC),
    }
    with session_factory()() as db:
        db.add(ValidationRun(kind="final", summary="Проверка пройдена", **run_fields))
        db.add(
            LabRun(
                suite_version=SUITE_VERSION,
                pass_count=len(SUITE),
                results=[
                    LabResult(
                        position=position,
                        lab_group=case.group,
                        case_key=case.key,
                        prompt=case.prompt,
                        response="Тестовый ответ",
                        verdict="pass",
                    )
                    for position, case in enumerate(SUITE)
                ],
                **run_fields,
            )
        )
        db.commit()


@pytest.fixture
def ready_persona(client_for):
    api = client_for("editor@example.org", ["editor"])
    response = api.post("/api/v1/personas", json={"display_name": "Готовая персона"})
    assert response.status_code == 201, response.text
    data = response.json()
    _completed_checks(data["id"], data["draft_version"])
    return api, f"/api/v1/personas/{data['id']}", data["draft_version"]["id"]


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
    _completed_checks(path.rsplit("/", 1)[1], version)
    body = {"version_id": version["id"]}

    response = api.post(f"{path}/archive")
    assert response.status_code == 200
    before = response.json()
    assert before["status"] == "archived"
    assert before["active_version"]["id"] == original_id
    assert before["draft_version"]["id"] == version["id"]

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
