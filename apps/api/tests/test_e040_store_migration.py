"""Additive upgrade and preservation of a populated 0009 database."""

import os
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, text

from app.passport import content_hash, empty_passport


def test_upgrade_from_populated_0009_leaves_history_and_closed_gate():
    raw_url = os.getenv("E040_MIGRATION_DATABASE_URL")
    if not raw_url:
        pytest.skip("requires a dedicated E040 migration database")
    url = make_url(raw_url)
    assert url.host in ("127.0.0.1", "localhost") and url.database == "e040_10a_migration"
    env = dict(os.environ, DATABASE_URL=raw_url, APP_ENV="test")

    def alembic(*args):
        subprocess.run([sys.executable, "-B", "-m", "alembic", *args], env=env, check=True)

    alembic("upgrade", "0009")
    engine = create_engine(url)
    try:
        pid, vid, rid = uuid4(), uuid4(), uuid4()
        passport = empty_passport()
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO personas (id, display_name, short_context, status, creation_mode, is_seed) "
                    "VALUES (:id, 'Тестовая запись', '', 'draft', 'manual', false)"
                ),
                {"id": pid},
            )
            db.execute(
                text(
                    "INSERT INTO persona_versions (id, persona_id, version_major, version_minor, "
                    "state, schema_version, passport, content_hash, revision) "
                    "VALUES (:id, :persona, 1, 0, 'draft', 1, CAST(:passport AS jsonb), :hash, 1)"
                ),
                {
                    "id": vid,
                    "persona": pid,
                    "hash": content_hash(passport),
                    "passport": passport.model_dump_json(),
                },
            )
            db.execute(
                text(
                    "INSERT INTO persona_validation_runs (id, persona_id, version_id, content_hash, "
                    "kind, status, critical_count, warning_count, info_count) "
                    "VALUES (:id, :persona, :version, :hash, 'final', 'running', 0, 0, 0)"
                ),
                {"id": rid, "persona": pid, "version": vid, "hash": content_hash(passport)},
            )
        snapshot = text(
            "SELECT to_jsonb(p), to_jsonb(v), to_jsonb(r) FROM personas p "
            "JOIN persona_versions v ON v.persona_id = p.id "
            "JOIN persona_validation_runs r ON r.version_id = v.id WHERE r.id = :id"
        )
        with engine.connect() as db:
            before = db.execute(snapshot, {"id": rid}).one()
        alembic("upgrade", "0010")
        with engine.connect() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0010"
            assert db.scalar(text("SELECT mode FROM queue_control WHERE id = 1")) == "closed"
            assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 0
            assert db.scalar(text("SELECT count(*) FROM queue_paid_attempts")) == 0
            assert db.execute(snapshot, {"id": rid}).one() == before
        alembic("downgrade", "0009")
        with engine.connect() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0009"
            assert db.scalar(text("SELECT to_regclass('background_jobs')")) is None
            assert db.execute(snapshot, {"id": rid}).one() == before
    finally:
        engine.dispose()


def test_0013_stops_on_active_duplicate_without_rewriting_history():
    raw_url = os.getenv("POLISH_MIGRATION_DATABASE_URL")
    if not raw_url:
        pytest.skip("requires a dedicated POLISH migration database")
    url = make_url(raw_url)
    assert url.host in ("127.0.0.1", "localhost") and url.database == "polish10_migration"
    env = dict(os.environ, DATABASE_URL=raw_url, APP_ENV="test")

    def alembic(*args, check=True):
        return subprocess.run(
            [sys.executable, "-B", "-m", "alembic", *args],
            env=env,
            check=check,
            capture_output=True,
        )

    alembic("upgrade", "0012")
    engine = create_engine(url)
    try:
        first, second = uuid4(), uuid4()
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO knowledge_items (id, title, kind, layer, format, mime, "
                    "sha256, text, text_chars, extraction_status, extraction_note) VALUES "
                    "(:first, 'fixture A', 'text', 'global', 'txt', 'text/plain', :sha, 'x', 1, 'ok', ''), "
                    "(:second, 'fixture B', 'text', 'global', 'txt', 'text/plain', :sha, 'x', 1, 'ok', '')"
                ),
                {"first": first, "second": second, "sha": "a" * 64},
            )
        reported = alembic("upgrade", "0013", check=False)
        assert reported.returncode and b"reconcile duplicate active material SHA" in reported.stderr
        with engine.begin() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012"
            assert (
                db.scalar(text("SELECT count(*) FROM knowledge_items WHERE archived_at IS NULL"))
                == 2
            )
            db.execute(
                text("UPDATE knowledge_items SET archived_at = now() WHERE id = :id"),
                {"id": second},
            )
            persona_id, version_id, left, right = uuid4(), uuid4(), uuid4(), uuid4()
            passport = empty_passport()
            db.execute(
                text(
                    "INSERT INTO personas (id, display_name, short_context, status, creation_mode, "
                    "is_seed) VALUES (:id, 'QA', '', 'draft', 'manual', false)"
                ),
                {"id": persona_id},
            )
            db.execute(
                text(
                    "INSERT INTO persona_versions (id, persona_id, version_major, version_minor, "
                    "state, schema_version, passport, content_hash, revision) VALUES "
                    "(:id, :pid, 1, 0, 'draft', 1, CAST(:passport AS jsonb), :hash, 1)"
                ),
                {
                    "id": version_id,
                    "pid": persona_id,
                    "passport": passport.model_dump_json(),
                    "hash": content_hash(passport),
                },
            )
            db.execute(
                text(
                    "INSERT INTO persona_interview_sessions (id, persona_id, version_id, status, rounds) "
                    "VALUES (:left, :pid, :vid, 'active', 0), (:right, :pid, :vid, 'active', 0)"
                ),
                {"left": left, "right": right, "pid": persona_id, "vid": version_id},
            )
        reported = alembic("upgrade", "0013", check=False)
        assert reported.returncode and b"reconcile multiple active sessions" in reported.stderr
        with engine.begin() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012"
            assert (
                db.scalar(
                    text("SELECT count(*) FROM persona_interview_sessions WHERE status='active'")
                )
                == 2
            )
            db.execute(
                text("UPDATE persona_interview_sessions SET status='completed' WHERE id=:id"),
                {"id": right},
            )
            interviews = db.execute(
                text("SELECT to_jsonb(i) FROM persona_interview_sessions i ORDER BY id")
            ).all()
            snapshot = db.execute(
                text("SELECT to_jsonb(i) FROM knowledge_items i ORDER BY id")
            ).all()
        alembic("upgrade", "0013")
        with engine.connect() as db:
            assert (
                db.execute(text("SELECT to_jsonb(i) FROM knowledge_items i ORDER BY id")).all()
                == snapshot
            )
            assert (
                db.execute(
                    text("SELECT to_jsonb(i) FROM persona_interview_sessions i ORDER BY id")
                ).all()
                == interviews
            )
            assert db.scalar(text("SELECT mode FROM queue_control WHERE id=1")) == "closed"
            assert db.scalar(text("SELECT to_regclass('uq_knowledge_items_active_sha')"))
            assert db.scalar(text("SELECT to_regclass('ix_ai_skill_runs_profile_history')"))
            db.execute(text("SET LOCAL enable_seqscan = off"))
            plan = db.scalars(
                text(
                    "EXPLAIN SELECT id FROM ai_skill_runs "
                    "WHERE slug = 'persona-profile' AND profile_input ->> 'persona_id' = 'fixture' "
                    "ORDER BY created_at DESC, id DESC LIMIT 20"
                )
            ).all()
            assert any("ix_ai_skill_runs_profile_history" in line for line in plan)
        alembic("downgrade", "0012")
        with engine.connect() as db:
            assert (
                db.execute(text("SELECT to_jsonb(i) FROM knowledge_items i ORDER BY id")).all()
                == snapshot
            )
    finally:
        engine.dispose()
