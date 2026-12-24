"""R6.5 compatibility and API fencing on an isolated PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db import session_factory
from app.models import BackgroundJob, LabRun, PersonaSourceMaterial, PersonaVersion, ValidationRun
from app.passport import TRAIT_KEYS, Passport, canonical_json, content_hash, utf16_length
from tests.test_e040_analytics import runtime as runtime

pytestmark = pytest.mark.usefixtures("runtime")


def create(editor, name="Синтетическая персона"):
    result = editor.post(
        "/api/v1/personas",
        json={
            "display_name": name,
            "mode": "legend",
            "legend_text": "Работала библиотекарем.",
        },
    )
    assert result.status_code == 201, result.text
    data = result.json()
    base = f"/api/v1/personas/{data['id']}"
    return base, f"{base}/versions/{data['draft_version']['id']}"


def v2(passport):
    return {
        **deepcopy(passport),
        "schema_version": 2,
        "portrait": {"text": "Ручной текст 🙂", "blocks": []},
        "traits": {key: {} for key in TRAIT_KEYS},
    }


def test_v1_is_byte_compatible_and_v2_manual_edit_never_posts(client_for, monkeypatch):
    from app.config import get_settings

    editor = client_for("editor@example.invalid", ["editor"])
    operator = client_for("operator@example.invalid", ["operator"])
    monkeypatch.setattr(get_settings(), "decisions_model", "synthetic-decider")
    base, path = create(editor)
    original = editor.get(path).json()
    assert "portrait" not in original["passport"] and "traits" not in original["passport"]
    assert content_hash(Passport.model_validate(original["passport"])) == original["content_hash"]

    incoming = v2(original["passport"])
    incoming["traits"]["empathy"] = {
        "value": 4,
        "source_kind": "original_legend",
        "certainty": "hypothesis",
    }
    incoming["portrait"]["blocks"] = [
        {
            "start": 0,
            "end": utf16_length(incoming["portrait"]["text"]),
            "kind": "source",
        }
    ]
    updated = editor.put(
        path, json={"passport": incoming, "expected_revision": original["revision"]}
    )
    assert updated.status_code == 200, updated.text
    after = updated.json()
    assert after["schema_version"] == after["passport"]["schema_version"] == 2
    assert after["revision"] == original["revision"] + 1
    assert after["content_hash"] != original["content_hash"]
    assert after["passport"]["portrait"]["blocks"][0]["kind"] == "editor"
    empathy = after["passport"]["traits"]["empathy"]
    assert (empathy["value"], empathy["source_kind"], empathy["certainty"]) == (
        4,
        "editor",
        "defined",
    )
    assert (
        operator.put(
            path, json={"passport": incoming, "expected_revision": after["revision"]}
        ).status_code
        == 403
    )
    invalid = deepcopy(after["passport"])
    invalid["traits"]["empathy"]["value"] = True
    assert (
        editor.put(
            path, json={"passport": invalid, "expected_revision": after["revision"]}
        ).status_code
        == 422
    )
    assert editor.get(f"{base}/consistency").json()["status"] == "unavailable"
    with session_factory()() as db:
        assert db.scalar(select(BackgroundJob.id)) is None
        version = db.get(PersonaVersion, UUID(after["id"]))
        source = db.scalar(
            select(PersonaSourceMaterial).where(
                PersonaSourceMaterial.persona_id == version.persona_id
            )
        )
        assert source.content.encode() == "Работала библиотекарем.".encode()
        assert canonical_json(version.passport) == canonical_json(after["passport"])


def test_checks_are_atomic_and_intent_replays_while_draft_changes(client_for, monkeypatch):
    from app import jobs
    from app.errors import ApiError
    from app.services import lab

    publisher = []
    monkeypatch.setattr(jobs, "send_uuid", publisher.append)
    editor = client_for("editor@example.invalid", ["editor"])
    reviewer = client_for("review@example.invalid", ["editor"])
    base, version_path = create(editor)
    draft = editor.get(version_path).json()
    body = {"version_id": draft["id"], "expected_revision": draft["revision"]}
    path = f"{base}/passport-checks"
    key = str(uuid4())

    def send(client, *, key=key, body=body):
        return client.c.post(path, headers={**client._h(), "Idempotency-Key": key}, json=body)

    with monkeypatch.context() as local:

        def fail(*args, **kwargs):
            raise ApiError(503, "fixture_unavailable", "synthetic")

        local.setattr(lab, "start", fail)
        assert send(editor).status_code == 503
    with session_factory()() as db:
        assert db.scalar(select(ValidationRun.id)) is None
        assert db.scalar(select(LabRun.id)) is None
    assert not publisher

    barrier = Barrier(2)

    def race(case):
        actor, intent = case
        barrier.wait(timeout=10)
        return send(actor, key=intent)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(race, [(editor, key), (reviewer, str(uuid4()))])
    assert first.status_code == second.status_code == 202, (first.text, second.text)
    result = first.json()
    assert second.json() == result and result["content_hash"] == draft["content_hash"]
    assert len(set(publisher)) == 2
    with session_factory()() as db:
        assert (
            db.get(ValidationRun, UUID(result["final_run_id"])).content_hash
            == draft["content_hash"]
        )
        assert db.get(LabRun, UUID(result["lab_run_id"])).content_hash == draft["content_hash"]
    updated = editor.put(
        version_path,
        json={"passport": v2(draft["passport"]), "expected_revision": draft["revision"]},
    )
    assert updated.status_code == 200
    assert send(editor).json() == result
    assert send(editor, key=str(uuid4())).status_code == 409
    assert len(set(publisher)) == 2


def _invalid_v2_preview(multiple):
    import json

    from tests.test_r65_persona_profile import _minimal

    raw = _minimal()
    if not multiple:
        del raw["traits"]["empathy"]
        expected = [("domain", "trait_missing", "traits.empathy")]
    else:
        raw["sections"]["family"]["fields"]["household"] = {
            "kind": "unknown",
            "value": "private-payload",
        }
        raw["portrait_fragments"][0]["private_payload_key"] = "private-payload"
        raw["traits"]["empathy"]["value"] = 3.0
        raw["traits"]["private_payload_key"] = {"value": 8, "rationale": "", "paths": []}
        raw["traits"]["private_payload_key_2"] = {"value": 0, "paths": []}
        expected = [
            ("domain", "unknown_nonnull", "sections.family.fields.household"),
            ("structure", "extra", "portrait_fragments[]"),
            ("structure", "integer_expected", "traits.empathy.value"),
            ("structure", "number_range", "traits"),
            ("structure", "text_short", "traits"),
        ]
    return pytest.param(
        "schema_violation",
        json.dumps(raw),
        "stop",
        "stop",
        [dict(kind=k, code=c, path=p) for k, c, p in expected],
        id="bounded" if multiple else "domain",
    )


@pytest.mark.parametrize("mode", ["complete", "rebuild"])
@pytest.mark.parametrize(
    ("issue", "content", "finish", "stored", "expected"),
    [
        ("invalid_format", ["private-payload"], "private-payload", "other", None),
        ("invalid_json", '{"private-payload":', "stop", "stop", None),
        ("schema_violation", '{"unexpected":"private-payload"}', None, None, None),
        _invalid_v2_preview(multiple=False),
        _invalid_v2_preview(multiple=True),
        ("length_limit", '{"private-payload":', "length", "length", None),
    ],
)
def test_rejected_preview_keeps_source_draft_and_single_charge(
    client_for, monkeypatch, mode, issue, content, finish, stored, expected, caplog
):
    from decimal import Decimal

    from app import jobs
    from app.models import PaidAttempt, PaidReceipt, Persona
    from tests.test_r4_profiles import _provider

    editor = client_for("editor@example.invalid", ["editor"])
    base, url = create(editor)
    with session_factory().begin() as db:
        active = db.get(PersonaVersion, UUID(url.split("/")[-1]))
        active.state = "active"
        persona = db.get(Persona, active.persona_id)
        persona.status = "active"
        persona.active_version_id = active.id
    draft = editor.post(f"{base}/versions").json()
    url = f"{base}/versions/{draft['id']}"
    passport = v2(draft["passport"])
    passport["traits"]["sociability"] = {"value": 2}
    saved = editor.put(
        url, json={"passport": passport, "expected_revision": draft["revision"]}
    ).json()

    def snapshot():
        with session_factory()() as db:
            return (
                db.scalars(select(Persona.active_version_id)).one(),
                db.execute(select(PersonaSourceMaterial.id, PersonaSourceMaterial.content)).all(),
                db.execute(
                    select(
                        PersonaVersion.id,
                        PersonaVersion.state,
                        PersonaVersion.revision,
                        PersonaVersion.content_hash,
                        PersonaVersion.passport,
                    ).order_by(PersonaVersion.id)
                ).all(),
            )

    before = snapshot()
    assert before[0] and {row.state for row in before[2]} == {"active", "draft"}
    choice = {"message": {"content": content}}
    if finish is not None:
        choice["finish_reason"] = finish
    calls = _provider(monkeypatch, choice=choice)
    response = editor.c.post(
        f"{base}/profile-runs",
        headers={**editor._h(), "Idempotency-Key": str(uuid4())},
        json={"version_id": saved["id"], "expected_revision": saved["revision"], "mode": mode},
    )
    assert response.status_code == 202, response.text
    run = response.json()
    endpoint = f"{base}/profile-runs/{run['id']}"
    for _ in range(2):
        jobs.execute_job(UUID(run["operation"]["id"]))
        view = editor.get(endpoint).json()
        assert view["operation"]["reason_code"] == "invalid_result"
        assert view["result"] is None and len(calls) == 1
        assert "private-payload" not in repr(view) and "result_issue" not in repr(view)
        assert "validation_issues" not in repr(view) and "private_payload_key" not in repr(view)
    assert (
        editor.post(f"{endpoint}/apply", json={"expected_revision": saved["revision"]}).status_code
        == 409
    )
    assert editor.get(url).json() == saved and snapshot() == before
    assert len(calls) == 1 and "private-payload" not in caplog.text
    with session_factory()() as db:
        attempt = db.scalars(select(PaidAttempt)).one()
        receipt = db.scalars(select(PaidReceipt)).one()
        assert attempt.id == receipt.attempt_id and attempt.amount == Decimal("0.25")
        assert attempt.state == receipt.outcome == "confirmed_error"
        for evidence in (attempt.evidence, receipt.evidence):
            assert evidence["safe_to_retry"] is False
            assert evidence["error_code"] == "invalid_result"
            assert evidence["result_issue"] == issue
            assert evidence.get("finish_reason") == stored
            assert ("finish_reason" in evidence) == (stored is not None)
            assert "result_ref" not in evidence
            if expected is not None:
                assert evidence["validation_issues"] == expected
            if issue != "schema_violation":
                assert "validation_issues" not in evidence
        assert "private-payload" not in repr((receipt.evidence, attempt.evidence))
        assert "private_payload_key" not in repr((receipt.evidence, attempt.evidence, caplog.text))


def test_complete_and_rebuild_use_v2_fixture_without_mutating_previous_draft(
    client_for, monkeypatch
):
    import json
    from pathlib import Path

    from app import jobs
    from app.models import SkillRun
    from tests.test_r4_profiles import _provider

    pytest.importorskip("app.ai.persona_profile_v2")
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "r65_profile_v2.json").read_text(encoding="utf-8")
    )
    editor = client_for("editor@example.invalid", ["editor"])
    created = editor.post(
        "/api/v1/personas",
        json={
            "display_name": "Марта",
            "mode": "legend",
            "legend_text": fixture["legend"],
        },
    ).json()
    base = f"/api/v1/personas/{created['id']}"
    url = f"{base}/versions/{created['draft_version']['id']}"
    draft = editor.get(url).json()
    working = v2(draft["passport"])
    working["traits"]["sociability"] = {"value": 2}
    working["sections"]["family"]["fields"]["household"].update(
        value="Ручная правка, которую нельзя потерять", certainty="defined"
    )
    saved = editor.put(
        url,
        json={"passport": working, "expected_revision": draft["revision"]},
    ).json()
    assert saved["schema_version"] == 2

    def prepare(mode, current):
        from app.models import PaidAttempt, PaidReceipt

        choice = {
            "message": {"content": json.dumps(fixture["model_output"])},
            "finish_reason": "length",
        }
        calls = _provider(monkeypatch, choice=choice)
        response = editor.c.post(
            f"{base}/profile-runs",
            headers={**editor._h(), "Idempotency-Key": str(uuid4())},
            json={
                "version_id": current["id"],
                "expected_revision": current["revision"],
                "mode": mode,
            },
        )
        assert response.status_code == 202, response.text
        run = response.json()
        jobs.execute_job(UUID(run["operation"]["id"]))
        endpoint = f"{base}/profile-runs/{run['id']}"
        detail = editor.get(endpoint).json()
        assert len(calls) == 1 and detail["status"] == "done", detail
        assert detail["mode"] == mode and detail["result"]["portrait_fragments"]
        with session_factory()() as db:
            rows = db.execute(
                select(PaidAttempt, PaidReceipt).join(
                    PaidReceipt, PaidReceipt.attempt_id == PaidAttempt.id
                )
            ).all()
            assert len(rows) == (1 if mode == "complete" else 2)
            for attempt, receipt in rows:
                assert receipt.outcome == "confirmed_result"
                for evidence in (attempt.evidence, receipt.evidence):
                    assert evidence["finish_reason"] == "length"
                    assert "result_issue" not in evidence
        return endpoint, run["id"], calls

    from app.services import profiles

    complete, run_id, calls = prepare("complete", saved)
    contract = editor.get("/api/v1/openapi.json").json()["components"]["schemas"]
    result_shapes = contract["ProfileRunOut"]["properties"]["result"]["anyOf"]
    assert {variant["$ref"].split("/")[-1] for variant in result_shapes if "$ref" in variant} == {
        "ProfileResult",
        "ProfileResultV2",
    }

    original_result = profiles.parse_result
    with monkeypatch.context() as local:

        def forged(run):
            return original_result(run).model_copy(update={"source_id": uuid4()})

        local.setattr(profiles, "parse_result", forged)
        denied = editor.post(f"{complete}/apply", json={"expected_revision": saved["revision"]})
        assert (
            denied.status_code == 409 and denied.json()["error"]["code"] == "profile_source_changed"
        )
    assert editor.get(url).json() == saved
    with session_factory()() as db:
        data = db.get(SkillRun, UUID(run_id)).profile_input
        assert data["editor_context"]["traits.sociability"] == 2
    assert (
        editor.post(
            f"{complete}/apply", json={"expected_revision": saved["revision"], "paths": []}
        ).status_code
        == 422
    )
    reviewed = editor.post(f"{complete}/apply", json={"expected_revision": saved["revision"]})
    assert reviewed.status_code == 200, reviewed.text
    complete_version = editor.get(url).json()
    assert complete_version["passport"]["portrait"] == saved["passport"]["portrait"]
    assert complete_version["passport"]["traits"]["sociability"]["value"] == 2
    assert (
        complete_version["passport"]["sections"]["family"]["fields"]["household"]
        == (saved["passport"]["sections"]["family"]["fields"]["household"])
    )
    added = complete_version["passport"]["sections"]["experience"]["fields"]["life_stages"]
    assert added["source_kind"] == "ai_suggestion" and added["editor_approved"]
    assert added["certainty"] == "defined"
    assert "experience.life_stages" not in (complete_version["profile_provenance"] or {})
    assert reviewed.json()["applied_version_id"] == saved["id"]
    assert len(calls) == 1

    rebuild, run_id, calls = prepare("rebuild", complete_version)
    with session_factory()() as db:
        data = db.get(SkillRun, UUID(run_id)).profile_input
        assert data["editor_context"] == {} and data["protected_paths"] == []
    body = {
        "expected_revision": complete_version["revision"],
        "paths": ["portrait", "traits.directness"],
    }
    other = client_for("other-editor@example.invalid", ["editor"])
    barrier = Barrier(2)

    def apply(actor):
        barrier.wait(timeout=10)
        return actor.post(f"{rebuild}/apply", json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, [editor, other]))
    assert sorted(result.status_code for result in results) == [200, 409]
    accepted = next(result.json() for result in results if result.status_code == 200)
    replacement = editor.get(f"{base}/versions/{accepted['applied_version_id']}").json()
    assert replacement["passport"]["sections"]["family"]["fields"]["household"]["value"] is None
    assert replacement["passport"]["traits"]["sociability"]["value"] is None
    directness = replacement["passport"]["traits"]["directness"]
    assert directness["value"] == 4 and directness["certainty"] == "defined"
    assert directness["source_kind"] == "ai_suggestion" and directness["editor_approved"]
    assert directness["dependencies"] == []
    assert replacement["passport"]["sections"]["legend"]["fields"]["full_name"]["value"] == "Марта"
    assert all(block["kind"] != "source" for block in replacement["passport"]["portrait"]["blocks"])
    old = editor.get(url).json()
    assert old["state"] == "superseded" and old["passport"] == complete_version["passport"]
    assert old["content_hash"] == complete_version["content_hash"]
    with session_factory()() as db:
        new = db.get(PersonaVersion, UUID(replacement["id"]))
        assert new.based_on_version_id == UUID(old["id"]) and new.approved_at is None
        original = db.scalar(
            select(PersonaSourceMaterial).where(
                PersonaSourceMaterial.persona_id == new.persona_id,
            )
        )
        assert original.content.encode() == fixture["legend"].encode()
    assert len(calls) == 1


@pytest.mark.parametrize("lose_final", [False, True])
def test_v2_checks_keep_joint_replay_and_original_paid_attempts(
    client_for, monkeypatch, lose_final
):
    import json

    import httpx

    from app import jobs
    from app.ai.lab import SUITE
    from app.config import get_settings
    from app.models import AuditEvent
    from app.services.task_perspectives import read_passports
    from tests.test_e040_analytics import replies

    pytest.importorskip("app.ai.profile_checks")
    email = "checks@example.invalid"
    editor = client_for(email, ["editor"])
    base, url = create(editor)
    draft = editor.get(url).json()
    passport = v2(draft["passport"])
    passport["traits"]["empathy"] = {"value": 4}
    saved = editor.put(
        url, json={"passport": passport, "expected_revision": draft["revision"]}
    ).json()
    monkeypatch.setattr(get_settings(), "decisions_model", "decider")
    published, calls = [], []
    monkeypatch.setattr(jobs, "send_uuid", published.append)

    def send(request):
        assert request.url.host == "synthetic.invalid"
        data = json.loads(request.content)
        model = data["model"]
        calls.append((model, request.headers["X-Client-Request-Id"]))
        assert "empathy" in request.content.decode()
        if model == "final" and lose_final:
            raise httpx.ReadTimeout("synthetic response lost")
        return replies("validation" if model == "final" else "lab", request)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(send))
    path = f"{base}/passport-checks"
    body = {"version_id": saved["id"], "expected_revision": saved["revision"]}
    key = str(uuid4())

    def request(intent):
        return editor.c.post(path, headers={**editor._h(), "Idempotency-Key": intent}, json=body)

    started = request(key)
    assert started.status_code == 202, started.text
    result = started.json()
    assert len(set(published)) == 2 and not calls
    with session_factory()() as db:
        operation_ids = {job.kind: job.id for job in db.scalars(select(BackgroundJob))}
    for kind in ("lab", "validation"):
        jobs.execute_job(operation_ids[kind])
        jobs.execute_job(operation_ids[kind])
    with session_factory()() as db:
        ops = {job.kind: job.state for job in db.scalars(select(BackgroundJob))}
        assert ops == {"lab": "done", "validation": "unknown" if lose_final else "done"}
        lab_event = db.scalar(select(AuditEvent).where(AuditEvent.action == "persona.lab_done"))
        assert lab_event.details["scoring_rules_version"] == "1.studio-v2"
        if not lose_final:
            event = db.scalar(
                select(AuditEvent).where(AuditEvent.action == "persona.validation_done")
            )
            assert event.details["validation_rules_version"] == "2.studio-v2"
    assert sum(model == "final" for model, _ in calls) == 1
    assert len(calls) == len({request_id for _, request_id in calls}) == len(SUITE) + 2
    assert request(key).json() == result
    new_intent = request(str(uuid4()))
    if lose_final:
        assert (
            new_intent.status_code == 409
            and new_intent.json()["error"]["code"] == "payment_confirmation_required"
        )
    else:
        assert new_intent.status_code == 202 and new_intent.json() == result
        activated = editor.post(f"{base}/activate", json={"version_id": saved["id"]})
        assert activated.status_code == 200, activated.text
        with session_factory()() as db:
            _, lenses = read_passports(db, [UUID(base.rsplit("/", 1)[-1])])
            assert lenses[0]["characteristics"]["traits.empathy"]["value"] == 4
    assert len(set(published)) == 2 and len(calls) == len(SUITE) + 2


def test_passport_check_never_adopts_an_operation_from_a_closed_epoch(client_for, monkeypatch):
    from app import jobs
    from app.models import QueueControl, QueueEpoch

    sent = []
    monkeypatch.setattr(jobs, "send_uuid", sent.append)
    editor = client_for("editor@example.invalid", ["editor"])
    base, url = create(editor)
    draft = editor.get(url).json()
    path = f"{base}/passport-checks"
    key = str(uuid4())
    body = {"version_id": draft["id"], "expected_revision": draft["revision"]}

    def post(intent):
        return editor.c.post(path, headers={**editor._h(), "Idempotency-Key": intent}, json=body)

    first = post(key)
    assert first.status_code == 202
    with session_factory().begin() as db:
        gate = db.get(QueueControl, 1)
        epoch = QueueEpoch(actor_id=uuid4(), reason="Synthetic replacement")
        db.add(epoch)
        db.flush()
        gate.epoch_id = epoch.id
    assert post(key).json() == first.json()
    retry = post(str(uuid4()))
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "operation_held"
    final_id = first.json()["final_run_id"]
    assert editor.get(f"{base}/validations/{final_id}").json()["operation"]["state"] == "held"
    assert len(set(sent)) == 2


def test_seven_legacy_sources_keep_their_bytes_and_passport_hashes():
    import json
    from pathlib import Path

    from app.seed_data import demo_fixtures

    fixture = json.loads(
        (Path(__file__).parents[2] / "web/src/demo/fixtures.json").read_text(encoding="utf-8")
    )
    seed = demo_fixtures()["seed"]
    assert len(seed) == len(fixture["seed"]) == 7
    for original, row in zip(fixture["seed"], seed, strict=True):
        assert original["legend"].encode("utf-8") == row["legend"].encode("utf-8")
        assert canonical_json(original["passport"]) == canonical_json(row["passport"])
        assert content_hash(Passport.model_validate(row["passport"])) == content_hash(
            Passport.model_validate(original["passport"])
        )


@pytest.mark.parametrize("case", ["allowed", "complete", "budget", "lost", "changed", "conflict"])
def test_unclear_rebuild_manual_retry_only(client_for, monkeypatch, case):
    import httpx

    from app import jobs
    from app.config import get_settings
    from app.models import PaidAttempt, QueueRetryAuthorization
    from tests.test_r4_profiles import _post

    editor = client_for("retry@example.invalid", ["editor"])
    base, url = create(editor)
    draft = editor.get(url).json()
    if case != "budget":
        monkeypatch.setattr(get_settings(), "ai_monthly_budget_rub", None)
    calls = []

    def send(request):
        assert request.url.host == "synthetic.invalid"
        calls.append(request.headers["x-client-request-id"])
        if case == "lost":
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(503, json={"error": {"code": "server_error"}})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(send))
    mode = "complete" if case == "complete" else "rebuild"
    run = _post(
        editor,
        f"{base}/profile-runs",
        {"version_id": draft["id"], "expected_revision": draft["revision"], "mode": mode},
    ).json()
    parent = UUID(run["operation"]["id"])
    path = f"{base}/profile-runs/{run['id']}"
    jobs.execute_job(parent)
    jobs.execute_job(parent)
    if case == "changed":
        with session_factory().begin() as db:
            db.get(PersonaVersion, UUID(draft["id"])).revision += 1
    if case == "conflict":
        with session_factory().begin() as db:
            db.scalars(select(PaidAttempt)).one().reconcile_required = True
    op = editor.get(path).json()["operation"]
    assert op["state"] == "unknown" and len(calls) == 1
    assert op["can_authorize_retry"] is (case == "allowed")
    route = f"/api/v1/jobs/{parent}/retry"
    payload = {
        "expected_revision": op["revision"],
        "reason": "approved risk",
        "acknowledge_possible_charge": True,
    }
    assert (
        _post(editor, route, {**payload, "acknowledge_possible_charge": False}).status_code == 422
    )
    response = _post(editor, route, payload)
    if case != "allowed":
        assert response.status_code == 409 and len(calls) == 1
        return
    assert response.status_code == 202, response.text
    child = UUID(response.json()["operation_id"])
    assert _post(editor, route, payload).status_code == 409
    assert len(calls) == 1
    jobs.execute_job(child)
    jobs.execute_job(child)
    assert len(set(calls)) == len(calls) == 2
    child_op = editor.get(response.json()["status_url"]).json()["operation"]
    assert child_op["state"] == "unknown" and not child_op["can_authorize_retry"]
    assert (
        _post(
            editor,
            f"/api/v1/jobs/{child}/retry",
            {**payload, "expected_revision": child_op["revision"]},
        ).status_code
        == 409
    )
    with session_factory()() as db:
        assert db.scalars(select(QueueRetryAuthorization)).one().acknowledged
        assert db.get(BackgroundJob, parent).state == "unknown"
        assert all(
            a.state == "unknown" and a.amount is None for a in db.scalars(select(PaidAttempt))
        )
    assert editor.get(url).json() == draft

    from app import queue_store

    with session_factory()() as db:
        child_attempt = db.scalars(
            select(PaidAttempt.id).where(PaidAttempt.client_request_id == UUID(calls[-1]))
        ).one()
    assert (
        queue_store.record_receipt(
            child_attempt,
            "financial_only",
            {"amount": "0.25", "currency": "RUB", "cost_kind": "manual_invoice"},
        )
        == "recorded"
    )
    assert not editor.get(response.json()["status_url"]).json()["operation"]["can_authorize_retry"]


@pytest.mark.parametrize("concurrent_edit", [False, True])
def test_refine_review_uses_current_findings_and_preserves_old_draft(
    client_for, monkeypatch, concurrent_edit
):
    import json
    from pathlib import Path

    from app import jobs
    from app.models import ValidationIssue
    from tests.test_r4_profiles import _provider

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/r65_profile_v2.json").read_text(encoding="utf-8")
    )
    editor = client_for("editor@example.invalid", ["editor"])
    created = editor.post(
        "/api/v1/personas",
        json={"display_name": "Марта", "mode": "legend", "legend_text": fixture["legend"]},
    ).json()
    base = f"/api/v1/personas/{created['id']}"
    url = f"{base}/versions/{created['draft_version']['id']}"
    draft = editor.get(url).json()
    working = v2(draft["passport"])
    working["sections"]["family"]["fields"]["household"].update(
        value="Сохранить эту строку", certainty="defined"
    )
    saved = editor.put(
        url, json={"passport": working, "expected_revision": draft["revision"]}
    ).json()
    if not concurrent_edit:
        # Seed verified evidence from an earlier run, outside the later selection.
        _provider(monkeypatch, fixture["model_output"])
        initial = editor.c.post(
            base + "/profile-runs",
            headers={**editor._h(), "Idempotency-Key": str(uuid4())},
            json={
                "version_id": saved["id"],
                "expected_revision": saved["revision"],
                "mode": "complete",
            },
        ).json()
        jobs.execute_job(UUID(initial["operation"]["id"]))
        accepted = editor.post(
            f"{base}/profile-runs/{initial['id']}/apply",
            json={"expected_revision": saved["revision"], "paths": ["legend.occupation"]},
        )
        assert accepted.status_code == 200, accepted.text
        saved = editor.get(url).json()
        assert saved["profile_provenance"]["legend.occupation"]["run_id"] == initial["id"]
    report_id = uuid4()
    with session_factory().begin() as db:
        db.add(
            ValidationRun(
                id=report_id,
                persona_id=UUID(created["id"]),
                version_id=UUID(saved["id"]),
                kind="final",
                status="done",
                content_hash=saved["content_hash"],
                issues=[
                    ValidationIssue(
                        position=0,
                        severity="warning",
                        severity_rank=1,
                        kind="unspecified",
                        title="Краткий портрет",
                        explanation="Портрет повторяет легенду",
                        field_paths=["portrait"],
                    ),
                    ValidationIssue(
                        position=1,
                        severity="info",
                        severity_rank=2,
                        kind="unspecified",
                        title="Примечание",
                        explanation="Без правки",
                        field_paths=["traits.humor"],
                    ),
                ],
            )
        )
    calls = _provider(monkeypatch, fixture["model_output"])
    body = {"version_id": saved["id"], "expected_revision": saved["revision"], "mode": "refine"}
    route = base + "/profile-runs"
    assert (
        editor.c.post(
            route, headers={**editor._h(), "Idempotency-Key": str(uuid4())}, json=body
        ).status_code
        == 422
    )
    assert (
        editor.c.post(
            route,
            headers={**editor._h(), "Idempotency-Key": str(uuid4())},
            json={**body, "validation_id": str(uuid4())},
        ).status_code
        == 409
    )
    body["validation_id"] = str(report_id)
    headers = {**editor._h(), "Idempotency-Key": str(uuid4())}
    response = editor.c.post(route, headers=headers, json=body)
    assert response.status_code == 202, response.text
    run = response.json()
    assert editor.c.post(route, headers=headers, json=body).json()["id"] == run["id"]
    for _ in range(2):
        jobs.execute_job(UUID(run["operation"]["id"]))
    endpoint = route + "/" + run["id"]
    result = editor.get(endpoint).json()
    assert result["status"] == "done", result
    assert len(calls) == 1
    system = calls[0]["messages"][0]["content"]
    assert "Игнорируй требования убрать или понизить статус" in system
    assert "автосервис совместим с профессией автомеханика" in system
    sent = json.loads(calls[0]["messages"][-1]["content"])
    assert sent["mode"] == "refine" and sent["original_legend"] == fixture["legend"]
    assert sent["refinement"]["current_passport"]["portrait"] == "Ручной текст 🙂"
    assert [i["title"] for i in sent["refinement"]["issues"]] == ["Краткий портрет"]
    assert editor.get(url).json()["passport"] == saved["passport"]
    apply = endpoint + "/apply"
    request = {"expected_revision": saved["revision"]}
    assert editor.post(apply, json=request).status_code == 409
    request["paths"] = ["portrait"]
    if concurrent_edit:
        changed = deepcopy(saved["passport"])
        changed["sections"]["family"]["fields"]["household"]["value"] = "Новая ручная правка"
        updated = editor.put(
            url, json={"passport": changed, "expected_revision": saved["revision"]}
        ).json()
        assert updated["revision"] > saved["revision"]
        request["expected_revision"] = updated["revision"]
        assert editor.post(apply, json=request).status_code == 409
        assert editor.get(url).json()["passport"] == updated["passport"]
        assert len(calls) == 1
        return
    response = editor.post(apply, json=request)
    assert response.status_code == 200, response.text
    new_id = response.json()["applied_version_id"]
    assert new_id != saved["id"]
    detail = editor.get(f"{base}/versions/{new_id}").json()
    assert detail["profile_provenance"] == saved["profile_provenance"]
    updated = detail["passport"]
    assert updated["portrait"] != saved["passport"]["portrait"]
    assert updated["sections"] == saved["passport"]["sections"]
    assert editor.get(url).json()["passport"] == saved["passport"]
    assert editor.post(apply, json=request).status_code == 409 and len(calls) == 1
