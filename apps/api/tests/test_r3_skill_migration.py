"""Upgrade the populated 0010 schema with durable E-040 operations and receipts."""

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import jobs, queue_store
from app.ai.skill_registry import BUILTIN
from app.db import get_engine
from scripts import queue_ready
from tests import test_e040_analytics as analytics
from tests.test_e040_analytics import instrument, start, status
from tests.test_skills_api import URL, _material, _start
from tests.test_understanding import _setup

runtime = analytics.runtime

_TABLES = (
    "users",
    "personas",
    "persona_versions",
    "persona_validation_runs",
    "topics",
    "topic_versions",
    "topic_understanding_runs",
    "knowledge_items",
    "knowledge_item_topics",
    "audit_events",
    "ai_runs",
    "queue_control",
    "queue_epochs",
    "queue_scopes",
    "queue_intents",
    "background_jobs",
    "queue_job_events",
    "queue_paid_steps",
    "queue_paid_attempts",
    "queue_paid_receipts",
    "queue_paid_artifacts",
)


def _snapshot():
    with get_engine().connect() as db:
        return {
            table: db.scalar(
                text(
                    f"SELECT coalesce(jsonb_agg(row_data ORDER BY row_data::text), '[]'::jsonb) "
                    f"FROM (SELECT to_jsonb(t) - ARRAY['direct_response', 'budget_upper_rub', 'tariff_version'] AS row_data FROM {table} AS t) snapshot"
                )
            )
            for table in _TABLES
        }


def _as_legacy_fixture():
    # The current API populates synthetic data on its own schema. Convert only
    # fixture-only metadata absent from the source revisions before migrating.
    with get_engine().begin() as conn:
        assert not conn.scalar(text("SELECT count(*) FROM background_jobs WHERE kind='direct'"))
        conn.execute(
            text("UPDATE queue_paid_attempts SET budget_upper_rub=NULL, tariff_version=NULL")
        )


def test_populated_upgrade_preserves_e040_history_and_executes_queued_work(
    client_for, runtime, monkeypatch
):
    api_dir = Path(__file__).resolve().parents[1]
    config = Config(str(api_dir / "alembic.ini"))
    config.set_main_option("script_location", str(api_dir / "alembic"))
    head = queue_ready.application_migration_head()
    try:
        api = client_for("migration-editor@example.invalid", ["editor"])
        done, done_url, _ = start(api, "validation", runtime, monkeypatch)
        sent, _ = instrument(monkeypatch, "validation", done)
        jobs.execute_job(done)
        assert len(sent) == 1 and status(api, done_url)["operation"]["state"] == "done"

        lost, lost_url, _ = start(api, "validation", runtime, monkeypatch)
        lost_sends, _ = instrument(monkeypatch, "validation", lost, "lost")
        jobs.execute_job(lost)
        assert len(lost_sends) == 1
        assert status(api, lost_url)["operation"]["state"] == "unknown"

        topic, _ = _setup(api)
        start_url = f"/api/v1/topics/{topic['id']}/understanding"
        headers = {**api._h(), "Idempotency-Key": str(uuid4())}
        response = api.c.post(start_url, headers=headers)
        assert response.status_code == 202, response.text
        admitted = response.json()
        pending = UUID(admitted["operation"]["id"])
        pending_url = f"{start_url}/{admitted['id']}"
        assert status(api, pending_url)["operation"]["state"] == "queued"
        before = _snapshot()
        assert len(before["queue_paid_attempts"]) == 2
        assert len(before["queue_paid_receipts"]) == len(before["queue_paid_artifacts"]) == 1
        assert len(before["queue_intents"]) == 1
        gate_epoch = UUID(before["queue_control"][0]["epoch_id"])

        _as_legacy_fixture()
        command.downgrade(config, "0010")
        assert before == _snapshot()
        with pytest.raises(RuntimeError, match=f"expected {head}, found 0010"):
            queue_ready.gate("open", None)
        command.upgrade(config, "0011")
        assert before == _snapshot()
        command.upgrade(config, "head")
        command.check(config)
        assert before == _snapshot()
        assert queue_ready.gate("open", gate_epoch).mode == "open"
        registry = status(api, "/api/v1/skills/topic-researcher")
        assert registry["active"] == BUILTIN.label
        assert registry["published"][0]["definition"] == BUILTIN.definition.model_dump(mode="json")

        replay = api.c.post(start_url, headers=headers)
        assert replay.status_code == 202 and replay.json()["operation"]["id"] == str(pending)

        pending_sends, connections = instrument(monkeypatch, "understanding", pending)
        jobs.execute_job(done)
        jobs.execute_job(lost)
        assert not connections
        assert status(api, lost_url)["operation"]["state"] == "unknown"
        with get_engine().connect() as conn:
            lost_attempt = conn.execute(
                text("SELECT id FROM queue_paid_attempts WHERE client_request_id=:request_id"),
                {"request_id": lost_sends[0]},
            ).scalar_one()
        assert (
            queue_store.record_receipt(
                lost_attempt,
                "financial_only",
                {"amount": "0", "currency": "RUB", "cost_kind": "synthetic_reconciliation"},
            )
            == "recorded"
        )
        assert status(api, lost_url)["operation"]["state"] == "unknown"
        jobs.execute_job(pending)
        jobs.execute_job(pending)
        assert len(pending_sends) == len(connections) == 1
        card = status(api, pending_url)
        assert card["operation"]["state"] == "done"
        assert card["card"]["known_facts"][0]["refs"][0]["quote_found"] is True
    finally:
        command.upgrade(config, "head")


@pytest.mark.usefixtures("runtime")
def test_r4_upgrade_preserves_populated_r3_registry_runs_and_payment(client_for, monkeypatch):
    api_dir = Path(__file__).resolve().parents[1]
    config = Config(str(api_dir / "alembic.ini"))
    config.set_main_option("script_location", str(api_dir / "alembic"))
    api = client_for("migration-r4-editor@example.invalid", ["editor"])
    _, operation, path = _start(
        api, f"{URL}/runs", {"title": "Сохранённая карточка Р3", "material_ids": [_material(api)]}
    )
    sends, _ = instrument(monkeypatch, "understanding", operation)
    jobs.execute_job(operation)
    assert len(sends) == 1
    original = status(api, path)
    assert original["status"] == "done" and original["confirmed_cost_rub"] == "0.250000000000"

    def r3_rows():
        with get_engine().connect() as db:
            return [
                db.execute(
                    text(
                        f"SELECT to_jsonb(t) - 'profile_input' - 'profile_review' "
                        f"FROM {table} AS t WHERE slug = 'topic-researcher' ORDER BY 1"
                    )
                )
                .scalars()
                .all()
                for table in ("ai_skill_configs", "ai_skill_versions", "ai_skill_runs")
            ]

    previous = _snapshot(), r3_rows()
    _as_legacy_fixture()
    command.downgrade(config, "0011")
    try:
        assert previous == (_snapshot(), r3_rows())
        with pytest.raises(
            RuntimeError, match=f"expected {queue_ready.application_migration_head()}, found 0011"
        ):
            queue_ready.gate("open", None)
        command.upgrade(config, "head")
        assert previous == (_snapshot(), r3_rows())
        assert status(api, path) == original
        config_slug = "/api/v1/skills/persona-profile"
        response = api.put(
            f"{config_slug}/draft",
            json={"expected_revision": 0, "definition": {"instruction": "Сохранить историю Р4"}},
        )
        assert response.status_code == 200
        with pytest.raises(
            DBAPIError, match="Cannot remove persona-profile skill with recorded activity"
        ):
            command.downgrade(config, "0011")
        assert status(api, path) == original
        assert status(api, config_slug)["draft"]["revision"] == 1
    finally:
        command.upgrade(config, "head")
        with get_engine().begin() as db:
            db.execute(
                text("UPDATE ai_skill_configs SET draft = NULL WHERE slug = 'persona-profile'")
            )
