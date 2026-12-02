"""Upgrade the populated 0010 schema with durable E-040 operations and receipts."""

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app import jobs
from app.ai.skill_registry import BUILTIN
from app.db import get_engine
from scripts import queue_ready
from tests import test_e040_analytics as analytics
from tests.test_e040_analytics import instrument, start, status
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
                    f"FROM (SELECT to_jsonb(t) AS row_data FROM {table} AS t) snapshot"
                )
            )
            for table in _TABLES
        }


def test_populated_upgrade_preserves_e040_history_and_executes_queued_work(
    client_for, runtime, monkeypatch
):
    api_dir = Path(__file__).resolve().parents[1]
    config = Config(str(api_dir / "alembic.ini"))
    config.set_main_option("script_location", str(api_dir / "alembic"))
    head = queue_ready.application_migration_head()
    command.downgrade(config, "0010")
    try:
        with pytest.raises(RuntimeError, match=f"expected {head}, found 0010"):
            queue_ready.gate("open", None)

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
        jobs.execute_job(pending)
        jobs.execute_job(pending)
        assert len(pending_sends) == len(connections) == 1
        card = status(api, pending_url)
        assert card["operation"]["state"] == "done"
        assert card["card"]["known_facts"][0]["refs"][0]["quote_found"] is True
    finally:
        command.upgrade(config, "head")
