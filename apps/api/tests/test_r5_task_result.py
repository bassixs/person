"""R5.4 uses synthetic evidence and an E-040 transport that cannot leave the test process."""

import json
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select

from app import jobs
from app.ai import persona_analyst, task_editor
from app.ai.client import OpenAICompatibleProvider
from app.config import get_settings
from app.db import session_factory
from app.models import AnalysisTask, AuditEvent, PaidAttempt, PaidStep, TopicClaimFlag
from app.topic_dossier import Claim, ClaimSource, Dossier
from tests import test_r5_material_context as r5_fixtures
from tests.test_e040_analytics import due
from tests.test_r5_perspectives import LEGEND_MARKER, _passport

dispatched = r5_fixtures.dispatched
ORIGINAL = "График ремонта моста опубликован. Когда откроют проезд?"
FACT = "График ремонта моста опубликован"
SOURCE = "https://synthetic.invalid/bridge"
DISPUTED = "Мост откроют завтра"
HYPOTHESIS = "Мост закроют на три месяца"


@pytest.fixture(autouse=True)
def cleanup():
    yield
    with session_factory().begin() as db:
        db.execute(delete(AnalysisTask))


def _topic(editor, *, confirmed=True):
    source = ClaimSource(url=SOURCE, quote=FACT, title="График работ")
    known = Claim(text=FACT, status="verified", sources=[source])
    disputed = Claim(text=DISPUTED, status="disputed", sources=[source])
    topic, version = r5_fixtures._active(
        editor,
        Dossier(
            summary=FACT,
            claims=[*([known] if confirmed else []), disputed, Claim(text=HYPOTHESIS)],
        ),
    )
    return topic, version, known


def _start(api, topic, *, personas=(), key=None, prepare=True):
    fields = {
        "title": (None, "Ремонт моста"),
        "publication": (None, ORIGINAL),
        "topic_id": (None, str(topic)),
    }
    if prepare:
        fields["prepare_result"] = (None, "true")
    response = api.c.post(
        "/api/v1/tasks",
        files=[*fields.items(), *(("persona_ids", (None, str(item))) for item in personas)],
        headers={**api._h(), "Idempotency-Key": str(key or uuid4())},
    )
    assert response.status_code == 202, response.text
    return f"/api/v1/tasks/{response.json()['id']}"


def _transport(monkeypatch, mode, *, after_selection=None, captured_editor=None):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_json_mode", True)
    monkeypatch.setattr(settings, "llm_base_url", "https://synthetic.invalid/v1")
    monkeypatch.setattr(settings, "llm_model", "fixture")
    monkeypatch.setattr(settings, "llm_model_check", "fixture")
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic"))
    sent, connections = [], []

    def send(request):
        assert request.url.host == "synthetic.invalid"
        data = json.loads(request.content)
        assert data["model"] == "fixture"
        assert data["response_format"] == {"type": "json_object"}
        assert data["messages"][0]["role"] == "system"
        assert "Верни ответ одним JSON-объектом" in data["messages"][0]["content"]
        with session_factory()() as db:
            attempt = db.scalar(
                select(PaidAttempt).where(
                    PaidAttempt.client_request_id == UUID(request.headers["X-Client-Request-Id"])
                )
            )
            assert attempt is not None and attempt.send_consumed_at is not None
        content = data["messages"][1]["content"]
        if "analytical_lenses" not in content:
            assert LEGEND_MARKER not in content
        assert "Внутренний разбор доступности" not in content
        payload = json.loads(content) if content.startswith("{") else {}
        if "analytical_lenses" in payload:
            assert LEGEND_MARKER not in repr(payload["event_evidence"])
            assert LEGEND_MARKER in repr(payload["analytical_lenses"])
            stage, cost = "perspectives", 0.4
            output = {
                "perspectives": [
                    {
                        "persona": "P1",
                        "attention": [
                            {
                                "focus": "access",
                                "evidence": ["E1"],
                                "gap": True,
                                "basis": ["character.traits"],
                                "analysis": "Внутренний разбор доступности с учётом привычек.",
                                "quote": payload["event_evidence"][0]["text"].split("\n", 1)[1][
                                    :80
                                ],
                                "question": "Как изменятся условия проезда для местных жителей?",
                            },
                        ],
                    },
                ]
            }
        elif "records_to_verify" in payload:
            stage, cost = "verify", 0.3
            assert payload["original_excerpts"] == {"M1": ORIGINAL}
            assert payload["truncated_excerpts"] == []
            assert payload["approved_topic"] == {
                "title": "Светофор у моста",
                "selected_explicitly": True,
            }
            assert payload["allowed_source_ids"] == {"judgements[].ref": ["C1"]}
            schema = payload["response_schema"]
            assert schema["$defs"]["Judgement"]["properties"]["ref"]["enum"] == ["C1"]
            assert schema["properties"]["judgements"]["minItems"] == 1
            assert schema["properties"]["judgements"]["maxItems"] == 1
            assert payload["records_to_verify"]["C1"]["text"] == FACT
            assert payload["records_to_verify"]["C1"]["sources"][0]["url"] == SOURCE
            assert any(DISPUTED in caveat for caveat in payload["context_caveats"])
            assert "analytical_lenses" not in payload
            if mode == "connect_once" and not connections:
                connections.append(stage)
                raise httpx.ConnectTimeout("Synthetic failure before send")
            output = {
                "judgements": [
                    {"ref": "C1", "verdict": "conflict" if mode == "conflict" else "supported"},
                ]
            }
            if mode == "incomplete":
                output = {"judgements": []}
            if mode == "wrong_ref":
                output["judgements"][0]["ref"] = "M1"
            if mode == "duplicate_ref":
                output["judgements"] *= 2
        elif "confirmed_records" in payload:
            stage, cost = "edit", 0.2
            assert DISPUTED not in content and HYPOTHESIS not in content
            assert "analytical_lenses" not in payload
            refs = list(payload["confirmed_records"])
            assert refs == ["C1"]
            assert payload["allowed_source_ids"] == {"summary": ["M1"], "variants[].claims": refs}
            schema = payload["response_schema"]
            assert schema["properties"]["summary"]["items"]["enum"] == ["M1"]
            assert (
                schema["$defs"]["VariantSelection"]["properties"]["claims"]["items"]["enum"] == refs
            )
            output = {
                "summary": ["M1"],
                "question_focuses": ["timing"],
                "gap_focuses": ["timing"],
                "variants": [{"style": style, "claims": refs} for style in ("brief", "detailed")]
                if refs
                else [],
            }
            if captured_editor is not None:
                output = captured_editor
            if mode == "invented":
                output["variants"][0]["claims"] = ["C9"]
            if after_selection is not None:
                after_selection()
        else:
            stage, cost = "card", 0.1
            output = {"summary": "Материал о ремонте моста"}
        sent.append(stage)
        if stage == "verify" and mode == "lost":
            raise httpx.ReadTimeout("Synthetic lost answer")
        return httpx.Response(
            200,
            json={
                "id": f"test-{stage}",
                "model": "unexpected" if stage == "verify" and mode == "mismatch" else "fixture",
                "choices": [{"message": {"content": json.dumps(output)}}],
                "usage": {} if stage == "verify" and mode == "unknown_cost" else {"cost_rub": cost},
            },
        )

    def transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    return sent


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("system", [True, False])
def test_json_mode_contract_preserves_caller_messages(monkeypatch, enabled, system):
    _transport(monkeypatch, "success")
    monkeypatch.setattr(get_settings(), "llm_json_mode", enabled)
    user = {"role": "user", "content": "Входные данные"}
    messages = [{"role": "system", "content": "Инструкция навыка"}, user] if system else [user]
    original = [message.copy() for message in messages]
    request = OpenAICompatibleProvider().request_body(messages)
    assert messages == original
    assert request["messages"][-1] == user
    if enabled:
        assert request["response_format"] == {"type": "json_object"}
        assert "Верни ответ одним JSON-объектом" in request["messages"][0]["content"]
        if system:
            assert request["messages"][0]["content"].startswith("Инструкция навыка")
    else:
        assert "response_format" not in request
        assert request["messages"] == original


@pytest.mark.parametrize("mode", ["success", "connect_once", "unknown_cost"])
def test_checked_result_versions_authorship_cost_and_replay(
    client_for, dispatched, monkeypatch, mode
):
    editor = client_for("editor@example.invalid", ["editor"])
    operator = client_for("operator@example.invalid", ["operator"])
    topic, version, claim = _topic(editor)
    persona, _ = _passport("Доступ")
    calls = _transport(monkeypatch, mode)
    key = uuid4()
    path = _start(operator, topic, personas=[persona], key=key)
    assert _start(operator, topic, personas=[persona], key=key) == path
    assert editor.get(path).status_code == 404
    assert not calls and len(dispatched) == 1
    operation = dispatched[0]
    jobs.execute_job(operation)
    if mode == "connect_once":
        assert operator.get(path).json()["operation"]["state"] == "retry"
        assert calls == ["card", "perspectives", "edit"]
        due(operation)
        jobs.execute_job(operation)
    response = operator.get(path).json()
    assert response["operation"]["state"] == "done", response
    assert response["output_status"] == "done"
    assert Decimal(response["confirmed_cost_rub"]) == Decimal(
        ".7" if mode == "unknown_cost" else "1"
    )
    assert response["cost_uncertain"] is (mode == "unknown_cost")
    output = response["output"]
    assert response["context_freshness"] == "current"
    assert response["context"]["topic"]["version_id"] == str(version)
    assert response["perspectives"]["skill"] == persona_analyst.SLUG
    assert output["short_understanding"][0]["text"] == ORIGINAL
    assert persona_analyst.QUESTIONS["access"] in output["questions"]
    assert persona_analyst.GAPS["access"] in output["gaps"]
    assert output["input_digest"] and output["context_digest"]
    assert [(row["skill"], row["version"], row["model"]) for row in output["skills"]] == [
        (task_editor.EDITOR, "1.0", "fixture"),
        (task_editor.CHECKER, "1.0", "fixture"),
    ]
    assert all(row["definition_digest"] for row in output["skills"])
    assert output["confirmed"][0]["evidence"]["claim_id"] == str(claim.id)
    assert output["confirmed"][0]["evidence"]["sources"][0]["url"] == SOURCE
    assert {variant["style"] for variant in output["variants"]} == {"brief", "detailed"}
    for variant in output["variants"]:
        assert variant["confirmed_refs"] == ["C1"] and FACT in variant["text"]
        assert variant["public_author"] is None and variant["generated_by"] == "ai"
        assert variant["publication_status"] == "editorial_review_required"
        assert all(text not in variant["text"] for text in [DISPUTED, HYPOTHESIS, LEGEND_MARKER])
    assert {"source_conflict", "unverified_information"} <= {
        warning["code"] for warning in output["warnings"]
    }
    with session_factory()() as db:
        attempts = db.scalars(
            select(PaidAttempt).join(PaidStep).where(PaidStep.operation_id == operation)
        ).all()
        assert len(attempts) == (5 if mode == "connect_once" else 4)
        assert sum(item.state == "confirmed_result" for item in attempts) == 4
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "task.context_prepared"))
        assert event.details["output_status"] == "done"
    jobs.execute_job(operation)
    assert operator.get(path).json() == response
    assert calls == ["card", "perspectives", "edit", "verify"]

    with session_factory().begin() as db:
        db.add(
            TopicClaimFlag(
                topic_id=topic,
                version_id=version,
                claim_id=claim.id,
                flag="disputed",
                reason="Синтетическое изменение подтверждения",
            )
        )
    current = operator.get(path).json()
    assert current["output"] is None and current["output_status"] == "context_no_longer_current"
    assert current["context"]["confirmed"] == []
    assert current["context_freshness"] == "stale"
    assert current["perspectives"] is None
    assert current["perspective_status"] == "context_no_longer_current"
    with session_factory()() as db:
        row = db.get(AnalysisTask, UUID(response["id"]))
        assert row.result["output"] == output
        assert row.result["context"]["confirmed"] == response["context"]["confirmed"]
        assert row.result["perspectives"] == response["perspectives"]
    assert len(calls) == 4


@pytest.mark.parametrize(
    ("mode", "state", "count"),
    [
        ("invented", "failed", 2),
        ("incomplete", "failed", 3),
        ("mismatch", "failed", 3),
        ("lost", "unknown", 3),
        ("conflict", "done", 3),
        ("wrong_ref", "failed", 3),
        ("duplicate_ref", "failed", 3),
        ("no_evidence", "done", 1),
        ("legacy", "done", 1),
    ],
)
def test_unverified_records_never_make_an_explanation(
    client_for, dispatched, monkeypatch, mode, state, count
):
    editor = client_for("editor@example.invalid", ["editor"])
    topic, _, _ = _topic(editor, confirmed=mode != "no_evidence")
    calls = _transport(monkeypatch, mode)
    path = _start(editor, topic, prepare=mode != "legacy")
    operation = dispatched[0]
    jobs.execute_job(operation)
    result = editor.get(path).json()
    assert result["operation"]["state"] == state, result
    assert len(calls) == count
    if mode in {"conflict", "no_evidence"}:
        assert result["output_status"] == "insufficient_evidence"
        assert result["output"]["confirmed"] == result["output"]["variants"] == []
    else:
        assert result["output"] is result["output_status"] is None
    if mode == "lost":
        assert Decimal(result["confirmed_cost_rub"]) == Decimal(".3")
        assert result["cost_uncertain"]
    jobs.execute_job(operation)
    assert len(calls) == count


@pytest.mark.parametrize(("scenario", "has_confirmed"), [("1", True), ("3", True), ("4", False)])
def test_captured_editor_responses_never_create_unverified_drafts(
    client_for, dispatched, monkeypatch, scenario, has_confirmed
):
    source = Path(__file__).with_name("fixtures") / "r63_editor_responses.json"
    captured = json.loads(source.read_text(encoding="utf-8"))[scenario]
    editor = client_for("editor@example.invalid", ["editor"])
    topic, _, _ = _topic(editor, confirmed=has_confirmed)
    calls = _transport(monkeypatch, "captured", captured_editor=captured)
    path = _start(editor, topic)
    jobs.execute_job(dispatched[0])
    task = editor.get(path).json()
    if has_confirmed:
        assert calls == ["card", "edit"]
        assert task["operation"]["reason_code"] == "invalid_result"
        assert task["output"] is None
    else:
        assert calls == ["card"]
        assert task["operation"]["state"] == "done"
        assert task["output_status"] == "insufficient_evidence"
        assert task["output"]["confirmed"] == task["output"]["variants"] == []
        assert persona_analyst.QUESTIONS["responsibility"] in task["output"]["questions"]


def test_changed_claim_blocks_checker_before_transport(client_for, dispatched, monkeypatch):
    editor = client_for("editor@example.invalid", ["editor"])
    topic, version, claim = _topic(editor)

    def withdraw():
        with session_factory().begin() as db:
            db.add(
                TopicClaimFlag(
                    topic_id=topic,
                    version_id=version,
                    claim_id=claim.id,
                    flag="disputed",
                    reason="Синтетическое расхождение во время выполнения",
                )
            )

    calls = _transport(monkeypatch, "success", after_selection=withdraw)
    path = _start(editor, topic)
    operation = dispatched[0]
    jobs.execute_job(operation)
    result = editor.get(path).json()
    assert result["operation"]["state"] == "failed"
    assert result["operation"]["reason_code"] == "input_changed"
    assert result["output"] is None
    jobs.execute_job(operation)
    assert calls == ["card", "edit"]


def test_task_result_skills_are_in_existing_catalog(client_for):
    editor = client_for("editor@example.invalid", ["editor"])
    catalog = editor.get("/api/v1/skills?input_kind=task_result").json()
    assert {item["slug"] for item in catalog} == {task_editor.EDITOR, task_editor.CHECKER}
    for item in catalog:
        detail = editor.get(f"/api/v1/skills/{item['slug']}").json()
        assert detail["active"] == "1.0"
        assert detail["published"][0]["definition_digest"]


def test_financial_receipt_allows_audited_release_without_replay(
    client_for, dispatched, monkeypatch, make_user
):
    from app import queue_store
    from app.models import BackgroundJob, QueueControl, QueueScope
    from scripts import queue_cutover

    editor = client_for("editor@example.invalid", ["editor"])
    topic, _, _ = _topic(editor)
    calls = _transport(monkeypatch, "lost")
    key = uuid4()
    path = _start(editor, topic, key=key)
    operation = dispatched[0]
    jobs.execute_job(operation)
    auditor = make_user("auditor@example.invalid", ["admin"]).id
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        gate.mode = "closed"
        attempt_id = db.scalar(
            select(PaidAttempt.id)
            .join(PaidStep)
            .where(PaidStep.operation_id == operation, PaidAttempt.state == "unknown")
        )
        assert attempt_id
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", False)
    with pytest.raises(ValueError):
        with session_factory().begin() as db:
            queue_cutover.resolve_unknown(db, auditor, operation, "synthetic invoice")
    assert (
        queue_store.record_receipt(
            attempt_id,
            "financial_only",
            {
                "amount": "0.2",
                "currency": "RUB",
                "cost_kind": "manual_invoice",
            },
        )
        == "recorded"
    )
    fields = {
        "title": (None, "Ремонт моста"),
        "publication": (None, ORIGINAL),
        "topic_id": (None, str(topic)),
        "prepare_result": (None, "true"),
    }
    with session_factory().begin() as db:
        db.get(QueueControl, 1).mode = "open"
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", True)
    assert _start(editor, topic, key=key) == path
    pending = editor.c.post(
        "/api/v1/tasks",
        files=fields,
        headers={**editor._h(), "Idempotency-Key": str(uuid4())},
    )
    assert pending.status_code == 409
    assert pending.json()["error"]["code"] == "payment_confirmation_required"
    with session_factory().begin() as db:
        db.get(QueueControl, 1).mode = "closed"
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", False)
    with session_factory().begin() as db:
        queue_cutover.resolve_unknown(db, auditor, operation, "synthetic invoice")
        row = db.get(BackgroundJob, operation)
        assert db.get(QueueScope, (row.kind, row.scope_key)).blocked_operation_id is None
        revision = row.revision
    with session_factory().begin() as db:
        assert db.scalar(
            select(AuditEvent.id).where(
                AuditEvent.entity_id == str(operation),
                AuditEvent.action == "queue.release_obsolete",
            )
        )
        queue_cutover.resolve_unknown(db, auditor, operation, "synthetic invoice")
        assert db.get(BackgroundJob, operation).revision == revision
    with session_factory().begin() as db:
        db.get(QueueControl, 1).mode = "open"
    monkeypatch.setattr(get_settings(), "queue_execution_enabled", True)
    jobs.execute_job(operation)
    assert _start(editor, topic, key=key) == path
    result = editor.get(path).json()
    assert result["operation"]["reason_code"] == "task_result_unrecoverable"
    assert result["operation"]["state"] == "unknown" and not result["cost_uncertain"]
    assert Decimal(result["confirmed_cost_rub"]) > 0
    assert len(calls) == 3 and dispatched == [operation]


def test_archived_topic_does_not_leak_historical_claims(client_for, dispatched):
    editor = client_for("editor@example.invalid", ["editor"])
    operator = client_for("operator@example.invalid", ["operator"])
    topic, _, _ = _topic(editor)
    path = _start(operator, topic, prepare=False)
    jobs.execute_job(dispatched[0])
    before = operator.get(path).json()
    assert before["context_freshness"] == "current"
    assert before["context"]["confirmed"]
    assert editor.post(f"/api/v1/topics/{topic}/archive").status_code == 200
    after = operator.get(path).json()
    assert after["context_freshness"] == "stale"
    assert after["context"]["topic"] is None
    assert after["context"]["confirmed"] == []
    assert after["context"]["hypotheses"] == after["context"]["contradictions"] == []
    with session_factory()() as db:
        assert db.get(AnalysisTask, UUID(before["id"])).result["context"] == before["context"]


def test_role_change_hides_knowledge_in_historical_snapshot(client_for, dispatched):
    owner = client_for("editor@example.invalid", ["editor"])
    admin = client_for("admin@example.invalid", ["admin"])
    topic, _, _ = _topic(owner)
    knowledge = owner.post(
        "/api/v1/knowledge/texts", json={"title": "Проезд по мосту", "text": ORIGINAL}
    )
    assert knowledge.status_code == 201
    path = _start(owner, topic, prepare=False)
    jobs.execute_job(dispatched[-1])
    before = owner.get(path).json()
    assert before["context_freshness"] == "current" and before["context"]["knowledge"]
    owner_id = owner.get("/api/v1/auth/me").json()["id"]
    assert admin.patch(f"/api/v1/users/{owner_id}", json={"roles": ["operator"]}).status_code == 200
    after = owner.get(path).json()
    assert after["context_freshness"] == "stale"
    assert after["context"]["knowledge"] == after["context"]["confirmed"] == []
    with session_factory()() as db:
        assert db.get(AnalysisTask, UUID(before["id"])).result["context"] == before["context"]
