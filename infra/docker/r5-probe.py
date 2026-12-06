"""R5 hosted CI smoke, executed inside the API container."""

import hashlib
import json
import sys
import time
from contextlib import closing
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
from app.ai import persona_analyst
from app.celery_app import app
from app.db import session_factory
from app.models import (
    AnalysisTask,
    AuditEvent,
    PaidAttempt,
    PaidReceipt,
    PaidStep,
    Persona,
    PersonaVersion,
)
from app.passport import PassportField, content_hash, empty_passport
from app.topic_dossier import Claim, ClaimSource, Dossier
from sqlalchemy import select, text

FACT = "График ремонта моста опубликован"
ORIGINAL = FACT + ". Когда откроют проезд?"
SOURCE = "https://synthetic.invalid/bridge"
LEGEND = "ВЫМЫШЛЕННЫЙ ФАКТ: мост построили в 1989 году"
EMAILS = ("editor@example.org", "operator@example.org")
PASSWORD = "r5-synthetic-password"


def digest(db, table):
    document = db.scalar(
        text(
            f"SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY id)::text, '[]') FROM {table} t"
        )
    )
    return hashlib.sha256(document.encode()).hexdigest()


def manifest():
    with session_factory()() as db:
        return {
            name: digest(db, name)
            for name in ("users", "personas", "persona_versions", "ai_runs")
        }


def seed(revision="0013"):
    with session_factory().begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == revision
        passport = empty_passport()
        passport.sections["legend"].fields["full_name"] = PassportField(
            value="Синтетическая перспектива", certainty="defined", editor_approved=True
        )
        passport.sections["legend"].fields["life_situation"] = PassportField(
            value=LEGEND, certainty="defined", editor_approved=True
        )
        passport.sections["character"].fields["traits"] = PassportField(
            value=["Доступ"], certainty="defined", editor_approved=True
        )
        persona = Persona(display_name="Синтетическая карточка", status="active")
        db.add(persona)
        db.flush()
        version = PersonaVersion(
            persona_id=persona.id,
            version_major=1,
            version_minor=0,
            state="active",
            schema_version=1,
            approved_at=db.scalar(text("SELECT now()")),
            passport=passport.model_dump(mode="json"),
            content_hash=content_hash(passport),
        )
        db.add(version)
        db.flush()
        persona.active_version_id = version.id
        db.execute(
            text(
                "INSERT INTO ai_runs (id, skill, skill_version, status, attempts, cost_rub) "
                "VALUES (:id, 'r5-existing-fixture', '1', 'ok', 1, 0.125)"
            ),
            {"id": uuid4()},
        )
    print(json.dumps(manifest(), sort_keys=True))


def client(email):
    c = httpx.Client(base_url="http://127.0.0.1:8000", timeout=10)
    login = c.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    login.raise_for_status()
    c.headers["Cookie"] = "; ".join(
        f"{key}={value}" for key, value in login.cookies.items()
    )
    c.headers["X-CSRF-Token"] = login.json()["csrf_token"]
    return c


def start(c, persona, key, *, extra="", expected=202):
    fields = [
        ("title", (None, "Ремонт моста")),
        ("publication", (None, ORIGINAL)),
        ("prepare_result", (None, "true")),
        ("persona_ids", (None, str(persona))),
        ("comment", (None, extra)),
        ("attachments", ("notes.txt", b"bridge fixture", "text/plain")),
    ]
    reply = c.post("/api/v1/tasks", files=fields, headers={"Idempotency-Key": str(key)})
    assert reply.status_code == expected, reply.text
    return reply.json().get("id")


def wait(c, task_id, expected):
    end = time.monotonic() + 120
    while time.monotonic() < end:
        reply = c.get(f"/api/v1/tasks/{task_id}")
        reply.raise_for_status()
        row = reply.json()
        status = row["operation"]["state"]
        if status in {"done", "unknown", "failed", "held"}:
            assert status == expected, row
            return row
        time.sleep(1)
    raise AssertionError(f"Task did not reach {expected}")


def create_topic(editor):
    topic = (
        editor.post("/api/v1/topics", json={"title": "Ремонт моста"})
        .raise_for_status()
        .json()
    )
    version = topic["draft_version"]
    source = ClaimSource(url=SOURCE, quote=FACT, title="График работ")
    claim = Claim(text=FACT, status="verified", sources=[source])
    dossier = Dossier(summary=FACT, claims=[claim])
    path = f"/api/v1/topics/{topic['id']}"
    editor.put(
        f"{path}/versions/{version['id']}",
        json={
            "dossier": dossier.model_dump(mode="json"),
            "expected_revision": version["revision"],
        },
    ).raise_for_status()
    editor.post(
        f"{path}/activate", json={"version_id": version["id"]}
    ).raise_for_status()
    return topic, version


def smoke(mode):
    with closing(client(EMAILS[0])) as editor, closing(client(EMAILS[1])) as operator:
        with session_factory()() as db:
            persona = db.scalars(select(Persona)).one()
            pid, vid = persona.id, persona.active_version_id
        if mode == "success":
            topic, version = create_topic(editor)
            cards = (
                editor.get("/api/v1/personas?include_archived=true")
                .raise_for_status()
                .json()
            )
            assert [item["id"] for item in cards["items"]] == [str(pid)]
            assert editor.get("/api/v1/skills").status_code == 200
        else:
            topics = editor.get("/api/v1/topics").raise_for_status().json()
            topic = topics["items"][0]
        key = uuid4()
        task_id = start(operator, pid, key)
        assert start(operator, pid, key) == task_id
        start(operator, pid, key, extra="changed", expected=409)
        assert editor.get(f"/api/v1/tasks/{task_id}").status_code == 404
        row = wait(operator, task_id, "done" if mode == "success" else "unknown")
        op = row["operation"]["id"]
        with session_factory()() as db:
            attempts = db.scalars(
                select(PaidAttempt)
                .join(PaidStep)
                .where(PaidStep.operation_id == UUID(op))
            ).all()
            assert len(attempts) == 4 and all(
                item.send_consumed_at for item in attempts
            )
            saved = db.get(AnalysisTask, UUID(task_id))
            assert saved
            if mode == "success":
                assert (
                    row["analysis_status"]
                    == row["perspective_status"]
                    == row["output_status"]
                    == "done"
                )
                assert row["context"]["topic"]["topic_id"] == topic["id"]
                assert row["context"]["topic"]["version_id"] == version["id"]
                assert row["passports"][0]["version_id"] == str(vid)
                assert {m["role"] for m in row["materials"]} == {
                    "publication",
                    "supplement",
                }
                assert any(m["has_file"] for m in row["materials"])
                assert row["perspectives"]["skill"] == persona_analyst.SLUG
                assert (
                    row["output"]["confirmed"][0]["evidence"]["sources"][0]["url"]
                    == SOURCE
                )
                assert FACT in row["output"]["variants"][0][
                    "text"
                ] and LEGEND not in json.dumps(row["output"], ensure_ascii=False)
                assert (
                    row["output"]["variants"][0]["publication_status"]
                    == "editorial_review_required"
                )
                assert (
                    Decimal(row["confirmed_cost_rub"]) == Decimal("2")
                    and not row["cost_uncertain"]
                )
                assert saved.result["output"] == row["output"]
                for attempt in attempts:
                    assert db.scalars(
                        select(PaidReceipt).where(PaidReceipt.attempt_id == attempt.id)
                    ).one()
                assert db.scalar(
                    select(AuditEvent.id).where(
                        AuditEvent.action == "task.context_prepared",
                        AuditEvent.entity_id == str(task_id),
                    )
                )
            else:
                assert row["output"] is None and row["cost_uncertain"]
                assert Decimal(row["confirmed_cost_rub"]) == Decimal("1.5")
                assert sum(item.state == "unknown" for item in attempts) == 1
        # A second physical Celery delivery of the same operation must be ignored.
        app.send_task(
            "jobs.execute", args=[op], task_id=f"r5-redelivery-{mode}", retry=False
        )
        assert operator.get(f"/api/v1/tasks/{task_id}").json() == row
        print(f"R5 {mode} passed, task {task_id}, operation {op}", flush=True)


command = sys.argv[1]
if command == "seed":
    seed()
elif command == "sandbox-seed":
    seed("0016")
    with closing(client(EMAILS[0])) as editor:
        create_topic(editor)
elif command == "manifest":
    print(json.dumps(manifest(), sort_keys=True))
else:
    smoke(command)
