"""Итерация 2: проверка целостности паспорта, «светофор», барьер активации по content_hash.

Модель и Decisions подменяются сценарными ответами; API, БД, триггеры и фоновые задачи — настоящие
(в тестах фоновые задачи выполняются сразу).
"""

import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import jobs
from app.ai.client import Completion, set_provider_override
from app.ai.decisions import set_decisions_override
from app.config import get_settings, model_for
from app.db import get_engine
from tests.test_e040_analytics import runtime as runtime

pytestmark = pytest.mark.usefixtures("legacy_queue_inline")

CRITICAL = {
    "summary": "Есть взаимоисключающие сведения о профессии.",
    "issues": [
        {
            "severity": "critical",
            "kind": "contradiction",
            "title": "Профессия противоречит компетенциям",
            "explanation": "В паспорте указано, что человек никогда не ремонтировал авто, но он ежедневно ремонтирует машины.",
            "field_paths": ["legend.occupation", "competence.knowledge_areas"],
            "suggestion": "Уберите профессиональную формулировку из компетенций.",
            "fix": {
                "field_path": "competence.knowledge_areas",
                "value": ["ремонт своей машины как хобби"],
            },
        },
        {
            "severity": "critical",
            "kind": "unusual_compatible",
            "title": "Вспыльчив дома, сдержан на работе",
            "explanation": "Совместимые черты.",
            "field_paths": ["character.traits"],
        },
        {
            "severity": "warning",
            "kind": "unspecified",
            "title": "Неясно, где живёт",
            "explanation": "География не указана, а в быту упоминается дача.",
            "field_paths": ["legend.geography"],
            "fix": {"field_path": "legend.full_name", "value": "взлом имени"},
        },
    ],
}
CLEAN = {"summary": "Противоречий нет.", "issues": []}


class ScriptedLLM:
    model = "scripted-check-model"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages):
        self.calls.append(messages)
        r = self.replies.pop(0)
        return Completion(
            text=r if isinstance(r, str) else json.dumps(r, ensure_ascii=False),
            model=self.model,
            cost_rub=1.5,
        )


class ScriptedDecisions:
    model = "scripted-decider"

    def __init__(self, severity="none", p=0.05):
        self.severity, self.p, self.calls = severity, p, []

    def decide(self, state, questions):
        self.calls.append(state)
        return {
            "conflict": {"type": "noul", "noul": self.p},
            "severity": {"type": "choice", "choice": self.severity},
        }, {"cost_rub": 0.001}


@pytest.fixture
def ai(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_base_url", "https://synthetic.invalid")
    monkeypatch.setattr(get_settings(), "llm_model_final", ScriptedLLM.model)
    holder = {}

    def _set(*replies, decisions=None):
        holder["llm"] = ScriptedLLM(*replies)
        set_provider_override(holder["llm"])
        set_decisions_override(decisions)
        return holder["llm"]

    yield _set
    set_provider_override(None)
    set_decisions_override(None)


def _persona(api):
    r = api.post(
        "/api/v1/personas",
        json={"display_name": "Пётр Проверкин", "short_context": "", "mode": "manual"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _draft(api, pid):
    d = api.get(f"/api/v1/personas/{pid}").json()
    return api.get(f"/api/v1/personas/{pid}/versions/{d['draft_version']['id']}").json()


def _blockers(api, pid):
    v = _draft(api, pid)
    return {
        b["code"]
        for b in api.get(
            f"/api/v1/personas/{pid}/activation-check", params={"version_id": v["id"]}
        ).json()["blockers"]
    }


def _run(api, pid, kind):
    r = api.post(f"/api/v1/personas/{pid}/validations", json={"kind": kind})
    assert r.status_code == 202, r.text
    return api.get(f"/api/v1/personas/{pid}/validations/{r.json()['id']}").json()


def test_without_llm_check_is_unavailable(client_for):
    api = client_for("ed@example.org", ["editor"])
    p = _persona(api)
    r = api.post(f"/api/v1/personas/{p['id']}/validations", json={"kind": "check"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "llm_not_configured"
    assert api.get(f"/api/v1/personas/{p['id']}/consistency").json()["status"] == "unavailable"


def test_check_report_is_stored_and_classified(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    p = _persona(api)
    llm = ai(CRITICAL)
    run = _run(api, p["id"], "check")
    assert run["status"] == "done" and run["is_current"] is True
    assert run["model"] == "scripted-check-model"
    # «Необычное, но совместимое» не бывает проблемой — сервер приводит его к info.
    kinds = {(i["kind"], i["severity"]) for i in run["issues"]}
    assert ("unusual_compatible", "info") in kinds and ("contradiction", "critical") in kinds
    assert (run["critical_count"], run["warning_count"], run["info_count"]) == (1, 0, 2)
    # Исправление имени отброшено, сама находка сохранена.
    geo = next(i for i in run["issues"] if i["kind"] == "unspecified")
    assert geo["fix_field_path"] is None
    # В модель ушёл паспорт как данные.
    assert "<passport>" in llm.calls[0][1]["content"]
    # Обычная проверка не открывает активацию — нужна финальная.
    assert "validation_missing" in _blockers(api, p["id"])


def test_activation_barrier_follows_final_run_and_content_hash(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    p = _persona(api)
    ai(CLEAN, CRITICAL, CLEAN)
    assert _run(api, p["id"], "final")["critical_count"] == 0
    final = _run(api, p["id"], "final")
    assert _blockers(api, p["id"]) >= {"validation_critical", "lab_missing"}
    assert "validation_missing" not in _blockers(api, p["id"])

    # Исправление из отчёта становится обычным предложением; принимает редактор.
    issue = next(i for i in final["issues"] if i["severity"] == "critical")
    r = api.post(
        f"/api/v1/personas/{p['id']}/validations/{final['id']}/issues/{issue['id']}/propose"
    )
    assert r.status_code == 201, r.text
    pr = r.json()
    assert pr["origin"] == "validation" and pr["field_path"] == "competence.knowledge_areas"
    again = api.post(
        f"/api/v1/personas/{p['id']}/validations/{final['id']}/issues/{issue['id']}/propose"
    ).json()
    assert again["id"] == pr["id"]  # повторное нажатие не плодит дубли
    v = _draft(api, p["id"])
    assert (
        api.post(
            f"/api/v1/personas/{p['id']}/proposals/{pr['id']}/accept",
            json={"expected_revision": v["revision"]},
        ).status_code
        == 200
    )

    # Паспорт изменился → старая финальная проверка не действует.
    runs = api.get(f"/api/v1/personas/{p['id']}/validations").json()
    assert runs[0]["is_current"] is False
    assert "validation_missing" in _blockers(api, p["id"])

    _run(api, p["id"], "final")  # CLEAN
    assert _blockers(api, p["id"]) == {"lab_missing"}  # остаётся только лаборатория
    r = api.post(
        f"/api/v1/personas/{p['id']}/activate", json={"version_id": _draft(api, p["id"])["id"]}
    )
    assert r.status_code == 409 and {b["code"] for b in r.json()["error"]["details"]} == {
        "lab_missing"
    }


def test_integrity_uses_main_and_rejects_outdated_fixes(client_for, ai, monkeypatch):
    api = client_for("ed@example.org", ["editor"])
    from unittest.mock import patch

    from app.services import validation

    root = "/api/v1/personas/" + _persona(api)["id"]
    ai(CRITICAL)
    monkeypatch.setattr(get_settings(), "llm_model", "claude-sonnet-5.5")
    monkeypatch.setattr(get_settings(), "llm_model_check", "gpt-6-luna-pro")
    with patch.object(validation, "run_skill", wraps=validation.run_skill) as invoke:
        run = api.post(root + "/validations", json={"kind": "check"}).json()
    assert invoke.call_args.args[0].model == "claude-sonnet-5.5"
    assert model_for("check") == "gpt-6-luna-pro"
    path = root + "/validations/" + run["id"]
    report = api.get(path).json()
    issue = next(i for i in report["issues"] if i["severity"] == "critical")
    version = api.get(root + "/versions/" + report["version_id"]).json()
    version["passport"]["sections"]["legend"]["narrative"] = "Изменено вручную"
    saved = api.put(
        root + "/versions/" + version["id"],
        json={"expected_revision": version["revision"], "passport": version["passport"]},
    )
    assert saved.status_code == 200
    rejected = api.post(path + "/issues/" + issue["id"] + "/propose")
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "run_outdated"


@pytest.mark.usefixtures("runtime")
def test_integrity_transport_requests_main_once(client_for, monkeypatch):
    api = client_for("ed@example.org", ["editor"])
    root = "/api/v1/personas/" + _persona(api)["id"] + "/validations"
    monkeypatch.delenv("E040_LEGACY_TEST_INLINE", raising=False)
    monkeypatch.setattr(get_settings(), "llm_model", "claude-sonnet-5.5")
    sent = []

    def receive(request):
        assert request.url.host == "synthetic.invalid"
        sent.append(json.loads(request.content)["model"])
        return httpx.Response(
            200,
            json={
                "model": sent[-1],
                "choices": [{"message": {"content": '{"issues":[]}'}}],
                "usage": {"cost_rub": 1},
            },
        )

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(receive))
    run = api.post(root, json={"kind": "check"}).json()
    assert run["model"] == "claude-sonnet-5.5"
    for _ in range(2):
        jobs.execute_job(UUID(run["operation"]["id"]))
    assert api.get(root + "/" + run["id"]).json()["status"] == "done"
    assert sent == ["claude-sonnet-5.5"] and model_for("check") == "reviewer"


def test_integrity_proposal_obsolete_after_other_field_change(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    root = f"/api/v1/personas/{pid}"
    ai(CRITICAL)
    report = _run(api, pid, "check")
    issue = next(i for i in report["issues"] if i["severity"] == "critical")
    created = api.post(f"{root}/validations/{report['id']}/issues/{issue['id']}/propose")
    assert created.status_code == 201
    version = _draft(api, pid)
    version["passport"]["sections"]["legend"]["narrative"] = "Изменено вручную"
    saved = api.put(
        root + "/versions/" + version["id"],
        json={"expected_revision": version["revision"], "passport": version["passport"]},
    )
    assert saved.status_code == 200
    rejected = api.post(
        f"{root}/proposals/{created.json()['id']}/accept",
        json={"expected_revision": saved.json()["revision"]},
    )
    assert rejected.status_code == 409
    assert _draft(api, pid)["passport"] == saved.json()["passport"]


def test_failed_model_marks_run_failed(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    p = _persona(api)
    ai("не json", "опять не json")
    run = _run(api, p["id"], "check")
    assert run["status"] == "failed" and run["error"]
    assert run["issues"] == []


def test_traffic_light_per_content_hash(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    p = _persona(api)
    dec = ScriptedDecisions(severity="critical", p=0.95)
    ai(decisions=dec)
    from app.services.validation import compute_signal

    before = _draft(api, p["id"])
    assert api.get(f"/api/v1/personas/{p['id']}/consistency").json()["status"] == "unavailable"
    assert dec.calls == []
    compute_signal(UUID(before["id"]), before["content_hash"], None)
    s = api.get(f"/api/v1/personas/{p['id']}/consistency").json()
    assert s["status"] == "ready" and s["level"] == "red" and s["model"] == "scripted-decider"
    assert s["content_hash"] == _draft(api, p["id"])["content_hash"]
    # Светофор не блокирует и не открывает активацию.
    assert "validation_missing" in _blockers(api, p["id"])

    dec.severity, dec.p = "none", 0.02
    v = _draft(api, p["id"])
    passport = v["passport"]
    passport["sections"]["legend"]["fields"]["age_range"] = {
        "value": "около 40 лет",
        "certainty": "hypothesis",
        "source_kind": "editor",
        "editor_approved": True,
        "dependencies": [],
    }
    assert (
        api.put(
            f"/api/v1/personas/{p['id']}/versions/{v['id']}",
            json={"passport": passport, "expected_revision": v["revision"]},
        ).status_code
        == 200
    )
    assert api.get(f"/api/v1/personas/{p['id']}/consistency").json()["status"] == "unavailable"
    assert len(dec.calls) == 1
    updated = _draft(api, p["id"])
    compute_signal(UUID(updated["id"]), updated["content_hash"], None)
    s2 = api.get(f"/api/v1/personas/{p['id']}/consistency").json()
    assert s2["level"] == "green" and s2["content_hash"] != s["content_hash"]
    assert "legend.age_range" in dec.calls[-1]["persona_passport"]


def test_rights_and_db_guard(client_for, ai):
    editor = client_for("ed@example.org", ["editor"])
    p = _persona(editor)
    ai(CRITICAL)
    run = _run(editor, p["id"], "check")

    admin = client_for("adm@example.org", ["admin"])
    assert admin.get(f"/api/v1/personas/{p['id']}/validations").status_code == 200
    assert (
        admin.post(f"/api/v1/personas/{p['id']}/validations", json={"kind": "final"}).status_code
        == 403
    )
    operator = client_for("op@example.org", ["operator"])
    assert operator.get(f"/api/v1/personas/{p['id']}/validations").status_code == 403

    with pytest.raises(DBAPIError):
        with get_engine().begin() as c:
            c.execute(
                text("UPDATE persona_validation_runs SET critical_count = 0 WHERE id = :i"),
                {"i": run["id"]},
            )
    with pytest.raises(DBAPIError):
        with get_engine().begin() as c:
            c.execute(
                text("UPDATE persona_validation_issues SET severity = 'info' WHERE run_id = :i"),
                {"i": run["id"]},
            )


def test_invalid_critical_cannot_complete_final_check(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    invalid = {"issues": [{**CRITICAL["issues"][0], "field_paths": ["legend.nonexistent"]}]}
    llm = ai(invalid, invalid)
    run = _run(api, pid, "final")
    assert len(llm.calls) == 2
    assert run["status"] == "failed" and run["error"]
    assert "validation_missing" in _blockers(api, pid)

    ai(invalid, CLEAN)
    retry = _run(api, pid, "final")
    assert retry["status"] == "done" and retry["issues"] == []
    assert "validation_missing" not in _blockers(api, pid)


@pytest.mark.parametrize(
    "answers",
    [
        {},
        {"severity": {"choice": "none"}},
        {"conflict": {"noul": 0.1}},
        {"conflict": {"noul": -0.1}, "severity": {"choice": "none"}},
        {"conflict": {"noul": True}, "severity": {"choice": "none"}},
        {"conflict": {"noul": 0.1}, "severity": {"choice": "unknown"}},
        {"conflict": "bad", "severity": {"choice": "none"}},
    ],
)
def test_invalid_decisions_records_error_signal(client_for, ai, answers):
    class InvalidDecisions:
        model = "scripted-invalid-decider"

        def decide(self, state, questions):
            return answers, {}

    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    ai(decisions=InvalidDecisions())
    from app.services.validation import compute_signal

    draft = _draft(api, pid)
    compute_signal(UUID(draft["id"]), draft["content_hash"], None)
    signal = api.get(f"/api/v1/personas/{pid}/consistency").json()
    assert signal["level"] == "error"
    assert signal["severity"] is None and signal["p_conflict"] is None
    with get_engine().connect() as conn:
        status = conn.scalar(text("SELECT status FROM ai_runs WHERE skill = 'consistency-signal'"))
    assert status == "error"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_final_setting_never_calls_main(client_for, ai, monkeypatch, value):
    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    llm = ai()
    monkeypatch.setattr(get_settings(), "llm_model", "main")
    monkeypatch.setattr(get_settings(), "llm_model_final", value)
    response = api.post(f"/api/v1/personas/{pid}/validations", json={"kind": "final"})
    assert response.status_code == 503
    assert "LLM_MODEL_FINAL" in response.json()["error"]["message"]
    assert not llm.calls and "validation_missing" in _blockers(api, pid)


@pytest.mark.parametrize(
    "outcome, reported, expected_error",
    [
        (200, "required", None),
        (200, "main", "model_mismatch"),
        (200, None, "model_mismatch"),
        (404, None, "provider_rejected"),
        (500, None, "payment_outcome_unknown"),
        ("timeout", None, "payment_outcome_unknown"),
        ("bad-json", None, "payment_outcome_unknown"),
    ],
)
@pytest.mark.usefixtures("runtime")
def test_required_model_at_provider_boundary(
    client_for, monkeypatch, outcome, reported, expected_error
):
    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    settings = get_settings()
    monkeypatch.delenv("E040_LEGACY_TEST_INLINE", raising=False)
    monkeypatch.setattr(settings, "llm_model_final", "required")
    requested = []

    def receive(request):
        assert request.url.host == "synthetic.invalid"
        requested.append(json.loads(request.content)["model"])
        if outcome == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if outcome == "bad-json":
            return httpx.Response(200, content=b"invalid")
        payload = {"choices": [{"message": {"content": '{"issues":[]}'}}]}
        if reported:
            payload["model"] = reported
        if outcome != 200:
            payload = {"error": {"message": "synthetic provider rejection"}}
        return httpx.Response(outcome, json=payload)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(receive))
    path = f"/api/v1/personas/{pid}/validations"
    started = api.post(path, json={"kind": "final"})
    assert started.status_code == 202, started.text
    operation_id = UUID(started.json()["operation"]["id"])
    jobs.execute_job(operation_id)
    jobs.execute_job(operation_id)
    run = api.get(f"{path}/{started.json()['id']}").json()
    assert requested == ["required"]
    if expected_error:
        assert run["operation"]["reason_code"] == expected_error
        assert run["operation"]["state"] == (
            "unknown" if expected_error == "payment_outcome_unknown" else "failed"
        )
        assert "validation_missing" in _blockers(api, pid)
    else:
        assert run["status"] == "done" and run["model"] == reported
        assert "validation_missing" not in _blockers(api, pid)
    with get_engine().connect() as conn:
        trace = conn.execute(text("SELECT status, model FROM ai_runs")).one_or_none()
        if outcome == "timeout":
            assert trace is None
        elif expected_error == "payment_outcome_unknown":
            assert trace == ("error", None)
            error, cost = conn.execute(text("SELECT error, cost_rub FROM ai_runs")).one()
            status = 200 if outcome == "bad-json" else outcome
            assert error.startswith(f"provider_response_unclear http_status={status} ")
            assert "synthetic provider rejection" not in error
            assert cost is None
        else:
            assert trace == ("error" if expected_error else "ok", reported)
        assert conn.execute(text("SELECT count(*) FROM queue_paid_attempts")).scalar_one() == 1


def test_nonfinal_roles_keep_main_fallback(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_model", "main")
    monkeypatch.setattr(settings, "llm_model_check", None)
    assert model_for("interview") == model_for("check") == "main"
    monkeypatch.setattr(settings, "llm_model_check", "check")
    assert model_for("check") == "check" and model_for("interview") == "main"


def test_apply_selected_report_fixes_atomically(client_for, ai):
    api = client_for("ed@example.org", ["editor"])
    pid = _persona(api)["id"]
    root = f"/api/v1/personas/{pid}"

    def report(suffix):
        return {
            "issues": [
                {
                    **CRITICAL["issues"][0],
                    "title": key,
                    "field_paths": ["legend." + key],
                    "fix": {"field_path": "legend." + key, "value": key + suffix},
                }
                for key in ("occupation", "geography", "life_situation")
            ]
        }

    llm = ai(report("1"), report("2"))
    first = _run(api, pid, "check")
    for item in first["issues"]:
        if item["title"] != "occupation":
            continue
        pr = api.post(f"{root}/validations/{first['id']}/issues/{item['id']}/propose").json()
        saved = api.post(
            f"{root}/proposals/{pr['id']}/accept",
            json={"expected_revision": _draft(api, pid)["revision"]},
        )
        assert saved.status_code == 200
        break
    second = _run(api, pid, "check")
    other = next(i for i in second["issues"] if i["title"] == "geography")
    pr = api.post(f"{root}/validations/{second['id']}/issues/{other['id']}/propose").json()
    assert (
        api.post(
            f"{root}/proposals/{pr['id']}/accept",
            json={"expected_revision": _draft(api, pid)["revision"]},
        ).status_code
        == 200
    )
    last = ai(report("3"))
    run = _run(api, pid, "check")
    path = f"{root}/validations/{run['id']}/apply-fixes"
    before = _draft(api, pid)
    ids = {i["title"]: i["id"] for i in run["issues"]}
    body = {"issue_ids": list(ids.values()), "expected_revision": before["revision"]}
    assert api.post(path, json=body).status_code == 409
    assert _draft(api, pid)["passport"] == before["passport"]
    assert all(
        not i["proposal_id"] for i in api.get(f"{root}/validations/{run['id']}").json()["issues"]
    )
    body["issue_ids"] = [ids["occupation"], ids["geography"]]
    assert api.post(path, json={**body, "expected_revision": 999}).status_code == 409
    response = api.post(path, json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"revision": before["revision"] + 1, "applied": 2}
    assert api.post(path, json=body).status_code == 409
    draft = _draft(api, pid)
    for key in ("occupation", "geography"):
        field = draft["passport"]["sections"]["legend"]["fields"][key]
        assert field["value"] == key + "3"
        assert field["source_kind"] == "ai_suggestion" and field["certainty"] == "defined"
    assert len(llm.calls) == 2
    assert len(last.calls) == 1


@pytest.mark.parametrize("studio", [False, True])
def test_fictional_biography_does_not_require_legend_coverage(studio):
    from app.ai import profile_checks, validator

    system = profile_checks.VALIDATION_SYSTEM if studio else validator.SYSTEM
    assert "Отсутствие детали в легенде само по себе" in system
    assert "Калугой" in system and "автомеханика" in system
    schema = profile_checks.ValidationOutV2 if studio else validator.ValidationOut
    report = schema.model_validate(
        {
            "issues": [
                dict(
                    kind="unspecified",
                    severity="warning",
                    title="Калуга",
                    explanation="Город не указан в легенде",
                    field_paths=["legend.geography"],
                    fix={"field_path": "legend.geography", "value": "Неизвестно"},
                ),
                dict(
                    kind="unspecified",
                    severity="warning",
                    title="Автомеханик",
                    explanation="Указан только автосервис",
                    field_paths=["legend.occupation"],
                ),
                dict(
                    kind="contradiction",
                    severity="critical",
                    title="Брак",
                    explanation="Разведён и никогда не состоял в браке",
                    field_paths=["family.family_status"],
                ),
                dict(
                    kind="contradiction",
                    severity="critical",
                    title="Стаж",
                    explanation="В 37 лет имеет 30 лет профессионального стажа",
                    field_paths=["legend.age_range", "experience.work_history"],
                ),
            ]
        }
    )
    assert [(i.severity, i.fix) for i in report.issues[:2]] == [("info", None), ("info", None)]
    assert [i.severity for i in report.issues[2:]] == ["critical", "critical"]
