from datetime import date
from uuid import UUID

import pytest

from app.db import session_factory
from app.models import Topic, TopicVersion
from app.services import topics
from app.topic_dossier import Claim, effective_status, safe_to_use

START = date(2030, 3, 10)
END = date(2030, 3, 20)
MIDDLE = date(2030, 3, 15)
BEFORE = date(2030, 3, 9)
AFTER = date(2030, 3, 21)


@pytest.mark.parametrize(
    ("start", "end", "today", "expected"),
    [
        (START, END, BEFORE, "stale"),
        (START, END, START, "verified"),
        (START, END, MIDDLE, "verified"),
        (START, END, END, "verified"),
        (START, END, AFTER, "stale"),
        (None, END, BEFORE, "verified"),
        (None, END, AFTER, "stale"),
        (START, None, BEFORE, "stale"),
        (START, None, AFTER, "verified"),
        (None, None, MIDDLE, "verified"),
        (START, START, START, "verified"),
        (END, START, BEFORE, "stale"),
        (END, START, MIDDLE, "stale"),
        (END, START, AFTER, "stale"),
    ],
)
def test_verified_claim_validity_window(start, end, today, expected):
    claim = Claim(
        text="Действует ограничение", status="verified", valid_from=start, valid_until=end
    )
    status = effective_status(claim, today)
    assert status == expected
    assert safe_to_use(status) is (expected == "verified")


@pytest.mark.parametrize("status", ["unverified", "disputed", "refuted", "stale"])
def test_valid_dates_do_not_make_unusable_claim_verified(status):
    claim = Claim(text="Действует ограничение", status=status, valid_from=START, valid_until=END)
    assert effective_status(claim, MIDDLE) == status
    assert not safe_to_use(status)


@pytest.mark.parametrize("today", [BEFORE, MIDDLE, AFTER])
@pytest.mark.parametrize("flag", ["disputed", "refuted", "stale"])
def test_urgent_flag_takes_priority_over_validity_dates(today, flag):
    claim = Claim(
        text="Действует ограничение", status="verified", valid_from=START, valid_until=END
    )
    status = effective_status(claim, today, flag)
    assert status == flag
    assert not safe_to_use(status)


def test_reading_claim_validity_preserves_active_dossier_and_sources(client_for, monkeypatch):
    today = BEFORE

    class FixedDate(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(topics, "date", FixedDate)
    editor = client_for("editor@example.org", ["editor"])
    response = editor.post("/api/v1/topics", json={"title": "Ограничение движения"})
    assert response.status_code == 201, response.text
    data = response.json()
    draft = data["draft_version"]
    path = f"/api/v1/topics/{data['id']}"
    version_path = f"{path}/versions/{draft['id']}"
    response = editor.put(
        version_path,
        json={
            "expected_revision": draft["revision"],
            "dossier": {
                "summary": "Ограничение на период ремонта",
                "claims": [
                    {
                        "text": "Действует ограничение",
                        "status": "verified",
                        "valid_from": START.isoformat(),
                        "valid_until": END.isoformat(),
                        "sources": [
                            {
                                "title": "Распоряжение",
                                "url": "https://example.org/order",
                                "quote": "Действует ограничение",
                            }
                        ],
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    saved = response.json()["version"]
    response = editor.post(f"{path}/activate", json={"version_id": draft["id"]})
    assert response.status_code == 200, response.text

    for current_date, status, safe in (
        (BEFORE, "stale", False),
        (START, "verified", True),
        (END, "verified", True),
        (AFTER, "stale", False),
    ):
        today = current_date
        response = editor.get(version_path)
        assert response.status_code == 200, response.text
        current = response.json()
        assert current["state"] == "active"
        for field in ("dossier", "content_hash", "revision"):
            assert current[field] == saved[field]
        effective = current["claims_effective"][0]
        assert effective["effective_status"] == status
        assert effective["safe_to_use"] is safe
        for counts in (
            editor.get(path).json()["counts"],
            editor.get("/api/v1/topics").json()["items"][0]["counts"],
        ):
            assert counts["verified"] == int(safe)
            assert counts["unsafe"] == int(not safe)

    with session_factory()() as db:
        version = db.get(TopicVersion, UUID(draft["id"]))
        topic = db.get(Topic, UUID(data["id"]))
        assert version.state == "active"
        assert version.dossier == saved["dossier"]
        assert version.content_hash == saved["content_hash"]
        assert version.revision == saved["revision"]
        assert topic.active_version_id == version.id
