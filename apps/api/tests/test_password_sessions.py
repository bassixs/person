import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import create_app
from tests.conftest import ApiClient

ME = "/api/v1/auth/me"
NEW_PASSWORD = "new-test-password"


@pytest.mark.parametrize("change_own_password", [False, True], ids=["admin-reset", "self-change"])
def test_password_change_revokes_all_user_sessions(client_for, change_own_password):
    admin = client_for("admin@example.org", ["admin"])
    email = "admin@example.org" if change_own_password else "editor@example.org"
    first = admin if change_own_password else client_for(email, ["editor"])
    second = ApiClient(TestClient(create_app()))
    assert second.login(email).status_code == 200
    other = client_for("other@example.org", ["author"])

    user_id = first.get(ME).json()["id"]
    assert second.get(ME).json()["id"] == user_id
    cookie_name = get_settings().session_cookie_name
    old_tokens = [client.c.cookies[cookie_name] for client in (first, second)]
    assert old_tokens[0] != old_tokens[1]

    assert (
        admin.patch(f"/api/v1/users/{user_id}", json={"password": NEW_PASSWORD}).status_code == 200
    )

    for client, token in zip((first, second), old_tokens, strict=True):
        assert client.c.cookies[cookie_name] == token
        response = client.get(ME)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "session_expired"
    assert other.get(ME).status_code == 200
    if not change_own_password:
        assert admin.get(ME).status_code == 200

    fresh = ApiClient(TestClient(create_app()))
    assert fresh.login(email).status_code == 401
    assert fresh.login(email, NEW_PASSWORD).status_code == 200
    assert fresh.get(ME).json()["id"] == user_id


def test_profile_update_preserves_all_user_sessions(client_for):
    admin = client_for("admin@example.org", ["admin"])
    email = "editor@example.org"
    first = client_for(email, ["editor"])
    second = ApiClient(TestClient(create_app()))
    assert second.login(email).status_code == 200
    user_id = first.get(ME).json()["id"]

    assert (
        admin.patch(f"/api/v1/users/{user_id}", json={"display_name": "Новое имя"}).status_code
        == 200
    )

    for client in (first, second):
        response = client.get(ME)
        assert response.status_code == 200
        assert response.json()["display_name"] == "Новое имя"
