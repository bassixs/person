"""Итерация 4: мониторинг избранных тем (§10) — сбор, находки, пометки, идемпотентность, решения."""

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.ai.client import Completion, set_provider_override
from app.db import get_engine, session_factory
from app.knowledge import fetch as fetch_mod
from app.knowledge.fetch import FetchFailed, FetchResult
from app.models import Topic
from app.services import monitoring

pytestmark = pytest.mark.usefixtures("legacy_queue_inline")

CLAIM_ID = str(uuid.uuid4())
RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Новости района</title>
<item><title>Мост на Лесной откроют позже</title><link>https://example.org/n/1</link>
<description>Глава района сообщил: мост на Лесной откроют только 30 ноября из-за дождей.</description></item>
<item><title>Жители спрашивают про автобус</title><link>https://example.org/n/2</link>
<description>На встрече жители спросили, вернут ли маршрут 12 после ремонта.</description></item>
</channel></rss>""".encode()

FINDINGS = {
    "findings": [
        {
            "kind": "conflict",
            "circuit": "facts",
            "severity": "critical",
            "claim": "C1",
            "material": "M1",
            "text": "Открытие перенесено на 30 ноября",
            "rationale": "в досье 25 ноября",
            "quote": "мост на Лесной откроют только 30 ноября",
        },
        {
            "kind": "new_question",
            "circuit": "public",
            "severity": "normal",
            "material": "M2",
            "text": "Вернут ли маршрут 12 после ремонта?",
            "quote": "вернут ли маршрут 12 после ремонта",
        },
        {
            "kind": "new",
            "circuit": "facts",
            "severity": "critical",
            "material": "M1",
            "text": "Причина — дожди",
            "quote": "цитаты такой нет",
        },
        {
            "kind": "confirmation",
            "circuit": "facts",
            "severity": "normal",
            "material": "M1",
            "text": "Без привязки к утверждению",
            "quote": "",
        },
    ]
}


class ScriptedLLM:
    model = "scripted"

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def complete(self, messages):
        self.calls += 1
        r = self.replies.pop(0)
        return Completion(text=json.dumps(r, ensure_ascii=False), model=self.model, cost_rub=0.5)


@pytest.fixture
def net():
    def _set(body=RSS, fail=False):
        def f(url, mx):
            if fail:
                raise FetchFailed("Источник не ответил вовремя")
            return FetchResult(url, url, 200, "application/rss+xml", body, False, 20)

        fetch_mod.set_fetch_override(f)

    yield _set
    fetch_mod.set_fetch_override(None)
    set_provider_override(None)


def _active_topic(ed):
    t = ed.post("/api/v1/topics", json={"title": "Ремонт моста на Лесной"}).json()
    v = ed.get(f"/api/v1/topics/{t['id']}/versions/{t['draft_version']['id']}").json()
    d = dict(v["dossier"], summary="Мост закрыт на ремонт")
    d["claims"] = [
        {
            "id": CLAIM_ID,
            "text": "Работы завершатся 25 ноября",
            "status": "verified",
            "sources": [{"title": "Сайт", "url": "https://example.org/a"}],
        }
    ]
    assert (
        ed.put(
            f"/api/v1/topics/{t['id']}/versions/{v['id']}",
            json={"dossier": d, "expected_revision": v["revision"]},
        ).status_code
        == 200
    )
    assert (
        ed.post(f"/api/v1/topics/{t['id']}/activate", json={"version_id": v["id"]}).status_code
        == 200
    )
    src = ed.post(
        "/api/v1/sources",
        json={"name": "Новости района", "url": "https://example.org/rss", "access_method": "rss"},
    ).json()
    return t, src


def _enable(ed, tid, src, **kw):
    body = {"enabled": True, "source_ids": [src["id"]], "frequency": "daily", **kw}
    r = ed.put(f"/api/v1/topics/{tid}/monitoring", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _run(ed, tid):
    r = ed.post(f"/api/v1/topics/{tid}/monitoring/run")
    assert r.status_code == 202, r.text
    return ed.get(f"/api/v1/monitoring/runs/{r.json()['id']}").json()


def test_off_by_default_and_rules(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    t = ed.post("/api/v1/topics", json={"title": "Черновая тема"}).json()
    st = ed.get(f"/api/v1/topics/{t['id']}/monitoring").json()
    assert st["enabled"] is False and st["web_search_state"] == "unavailable"
    r = ed.put(f"/api/v1/topics/{t['id']}/monitoring", json={"enabled": True})
    assert r.status_code == 409  # сравнивать не с чем — тема не утверждена
    t2, src = _active_topic(ed)
    au = client_for("au@example.org", ["author"])
    assert (
        au.put(f"/api/v1/topics/{t2['id']}/monitoring", json={"enabled": True}).status_code == 403
    )
    assert au.get(f"/api/v1/topics/{t2['id']}/monitoring").status_code == 200
    st = _enable(ed, t2["id"], src)
    assert st["enabled"] is True and st["next_run_at"] is not None
    # Остальные темы не мониторятся.
    assert [x["title"] for x in ed.get("/api/v1/monitoring/overview").json()["topics"]] == [
        "Ремонт моста на Лесной"
    ]


def test_full_pipeline_and_idempotency(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    au = client_for("au@example.org", ["author"])
    t, src = _active_topic(ed)
    _enable(ed, t["id"], src)
    net()
    llm = ScriptedLLM(FINDINGS)
    set_provider_override(llm)

    assert monitoring.tick() == 1  # расписание подхватило тему
    runs = ed.get(f"/api/v1/topics/{t['id']}/monitoring/runs").json()
    run = runs[0]
    assert run["trigger"] == "schedule" and run["status"] == "done"
    assert (run["items_new"], run["findings_new"], run["cost_rub"]) == (2, 3, 0.5)
    assert any(e["name"] == "Веб-поиск" and not e["ok"] for e in run["log"])

    fs = {
        f["kind"]: f
        for f in ed.get("/api/v1/monitoring/findings", params={"topic_id": t["id"]}).json()
    }
    assert set(fs) == {"conflict", "new_question", "new"}  # подтверждение без утверждения отброшено
    assert fs["conflict"]["severity"] == "critical" and fs["conflict"]["auto_flagged"] is True
    assert (
        fs["new"]["severity"] == "important" and fs["new"]["quote_found"] is False
    )  # цитаты нет — не критично

    # Критическое противоречие: факт временно «спорный», версия не переписана, тема активна.
    d = ed.get(f"/api/v1/topics/{t['id']}").json()
    assert (
        d["status"] == "needs_update"
        and d["flags"][0]["flag"] == "disputed"
        and d["flags"][0]["origin"] == "monitoring"
    )
    assert d["draft_version"] is None

    # Материалы попали в базу знаний темы с источником.
    items = ed.get("/api/v1/knowledge", params={"topic_id": t["id"]}).json()
    assert items["total"] == 2 and items["items"][0]["source"]["name"] == "Новости района"

    # Уведомления — редактору (критичное + сводка), автору — нет.
    notes = ed.get("/api/v1/notifications").json()
    assert {n["kind"] for n in notes} == {"monitor_conflict", "monitor_digest"}
    assert au.get("/api/v1/notifications").json() == []
    assert ed.get("/api/v1/notifications/unread-count").json()["count"] == 2
    assert ed.post("/api/v1/notifications/read-all").json()["read"] == 2

    # Повтор того же содержимого: ни новых материалов, ни вызова ИИ, ни находок.
    calls = llm.calls
    run2 = _run(ed, t["id"])
    assert (run2["items_new"], run2["items_duplicate"], run2["findings_new"]) == (0, 2, 0)
    assert llm.calls == calls

    # Завершённый прогон неизменен.
    with pytest.raises(DBAPIError):
        with get_engine().begin() as c:
            c.execute(
                text("UPDATE monitor_runs SET findings_new = 0 WHERE id = :i"), {"i": run["id"]}
            )


def test_decisions_go_to_draft(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    t, src = _active_topic(ed)
    _enable(ed, t["id"], src)
    net()
    set_provider_override(ScriptedLLM(FINDINGS))
    _run(ed, t["id"])
    fs = {
        f["kind"]: f
        for f in ed.get("/api/v1/monitoring/findings", params={"topic_id": t["id"]}).json()
    }

    au = client_for("au@example.org", ["author"])
    assert (
        au.post(f"/api/v1/monitoring/findings/{fs['conflict']['id']}/accept", json={}).status_code
        == 403
    )

    r = ed.post(
        f"/api/v1/monitoring/findings/{fs['conflict']['id']}/accept",
        json={"note": "проверил у подрядчика"},
    )
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    assert (
        ed.post(f"/api/v1/monitoring/findings/{fs['conflict']['id']}/accept", json={}).status_code
        == 409
    )
    assert (
        ed.post(
            f"/api/v1/monitoring/findings/{fs['new_question']['id']}/accept",
            json={"text": "Вернут ли автобус № 12?"},
        ).status_code
        == 200
    )
    assert (
        ed.post(
            f"/api/v1/monitoring/findings/{fs['new']['id']}/reject",
            json={"note": "не подтверждено"},
        ).json()["status"]
        == "rejected"
    )

    d = ed.get(f"/api/v1/topics/{t['id']}").json()
    assert d["active_version"]["label"] == "1.0" and d["draft_version"]["label"] == "1.1"
    v = ed.get(f"/api/v1/topics/{t['id']}/versions/{d['draft_version']['id']}").json()
    claim = v["dossier"]["claims"][0]
    assert claim["status"] == "disputed" and len(claim["sources"]) == 2
    assert claim["sources"][1]["quote"] == "мост на Лесной откроют только 30 ноября"
    assert v["dossier"]["conflicts"] == ["Открытие перенесено на 30 ноября"]
    assert v["dossier"]["residents_questions"] == ["Вернут ли автобус № 12?"]
    # Активная версия не изменилась.
    av = ed.get(f"/api/v1/topics/{t['id']}/versions/{d['active_version']['id']}").json()
    assert av["dossier"]["claims"][0]["status"] == "verified"

    with pytest.raises(DBAPIError):
        with get_engine().begin() as c:
            c.execute(
                text("UPDATE monitor_findings SET text = 'x' WHERE id = :i"), {"i": fs["new"]["id"]}
            )


def test_source_failure_is_an_error_not_silence(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    t, src = _active_topic(ed)
    _enable(ed, t["id"], src)
    net(fail=True)
    run = _run(ed, t["id"])
    assert run["status"] == "failed" and "ошибка получения" in run["error"]
    assert (
        ed.get(f"/api/v1/sources/{src['id']}").json()["last_error"] == "Источник не ответил вовремя"
    )
    digest = [n for n in ed.get("/api/v1/notifications").json() if n["kind"] == "monitor_digest"]
    assert "Ошибки источников: 1" in digest[0]["body"]


def test_without_llm_materials_collected_partial(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    t, src = _active_topic(ed)
    _enable(ed, t["id"], src)
    net()
    run = _run(ed, t["id"])
    assert (
        run["status"] == "partial" and run["items_new"] == 2 and "ИИ не подключён" in run["error"]
    )


def test_budget_exhausted_skips(client_for, net, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "monitor_budget_limits_enabled", True)
    ed = client_for("ed@example.org", ["editor"])
    t, src = _active_topic(ed)
    _enable(ed, t["id"], src, monthly_budget_rub=0)
    net()
    run = _run(ed, t["id"])
    assert run["status"] == "skipped" and "бюджет" in run["error"]


def test_same_material_is_analyzed_for_each_topic(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    first, source1 = _active_topic(ed)
    second, source2 = _active_topic(ed)
    _enable(ed, first["id"], source1)
    _enable(ed, second["id"], source2)
    net()
    llm = ScriptedLLM(FINDINGS, FINDINGS)
    set_provider_override(llm)
    _run(ed, first["id"])
    run = _run(ed, second["id"])
    assert run["status"] == "done" and run["findings_new"] == 3
    assert llm.calls == 2
    items = ed.get("/api/v1/knowledge", params={"topic_id": second["id"]}).json()
    assert items["total"] == 2


def test_collected_materials_are_retried_after_llm_failure(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    _enable(ed, topic["id"], source)
    net()
    assert _run(ed, topic["id"])["status"] == "partial"
    llm = ScriptedLLM(FINDINGS)
    set_provider_override(llm)
    run = _run(ed, topic["id"])
    assert run["status"] == "done" and run["findings_new"] == 3
    assert run["items_new"] == 0 and run["items_duplicate"] == 2
    assert llm.calls == 1
    assert _run(ed, topic["id"])["findings_new"] == 0
    assert llm.calls == 1


def test_cannot_enable_without_sources_or_run_archived_topic(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    r = ed.put(f"/api/v1/topics/{topic['id']}/monitoring", json={"enabled": True})
    assert r.status_code == 422 and r.json()["error"]["code"] == "no_sources"
    _enable(ed, topic["id"], source)
    assert ed.post(f"/api/v1/topics/{topic['id']}/archive").status_code == 200
    assert ed.post(f"/api/v1/topics/{topic['id']}/monitoring/run").status_code == 409


def test_unexpected_failure_finishes_run(client_for, net, monkeypatch):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    _enable(ed, topic["id"], source)

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected parser failure")

    monkeypatch.setattr(monitoring, "_collect_source", broken)
    run = _run(ed, topic["id"])
    assert run["status"] == "failed" and run["finished_at"] is not None
    assert ed.get("/api/v1/notifications").json()


def test_old_feed_entries_do_not_hide_new_entries_after_limit(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    _enable(ed, topic["id"], source, max_items_per_run=1)
    net()
    llm = ScriptedLLM({"findings": []}, {"findings": []})
    set_provider_override(llm)
    assert _run(ed, topic["id"])["items_new"] == 1
    second = _run(ed, topic["id"])
    assert second["items_new"] == 1 and second["items_duplicate"] == 1
    assert llm.calls == 2
    third = _run(ed, topic["id"])
    assert third["items_new"] == 0 and third["items_duplicate"] == 2
    assert llm.calls == 2


def test_concurrent_starts_share_one_run(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    _enable(ed, topic["id"], source)
    ready = threading.Barrier(2)

    def start():
        with session_factory()() as db:
            t = db.get(Topic, uuid.UUID(topic["id"]))
            ready.wait(timeout=5)
            run = monitoring.create_run(db, t, "schedule", None)
            db.commit()
            return run.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert results[0] == results[1]
    assert len(ed.get(f"/api/v1/topics/{topic['id']}/monitoring/runs").json()) == 1


def test_changed_claim_cannot_be_overwritten_by_old_finding(client_for, net):
    ed = client_for("ed@example.org", ["editor"])
    topic, source = _active_topic(ed)
    _enable(ed, topic["id"], source)
    net()
    set_provider_override(ScriptedLLM(FINDINGS))
    _run(ed, topic["id"])
    conflict = next(
        f for f in ed.get("/api/v1/monitoring/findings").json() if f["kind"] == "conflict"
    )
    draft = ed.post(f"/api/v1/topics/{topic['id']}/versions").json()
    dossier = draft["dossier"]
    dossier["claims"][0]["text"] = "Срок завершения работ уточняется"
    assert (
        ed.put(
            f"/api/v1/topics/{topic['id']}/versions/{draft['id']}",
            json={"dossier": dossier, "expected_revision": draft["revision"]},
        ).status_code
        == 200
    )
    result = ed.post(f"/api/v1/monitoring/findings/{conflict['id']}/accept", json={})
    assert result.status_code == 409 and result.json()["error"]["code"] == "finding_stale"
    version = ed.get(f"/api/v1/topics/{topic['id']}/versions/{draft['id']}").json()
    assert version["dossier"]["claims"][0]["text"] == "Срок завершения работ уточняется"
