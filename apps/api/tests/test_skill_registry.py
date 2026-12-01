import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai import skill_registry as registry
from app.ai.paid_steps import PaidStepContext, PaidStepStopped, current_paid_step, paid_step_scope
from app.config import get_settings
from app.job_queue import Execution, current_execution


def test_catalog_extends_topic_researcher_and_versions_are_immutable():
    assert registry.CATALOG[0].slug == registry.researcher.SKILL
    state = registry.RegistryState()
    first = registry.SkillDefinition(
        instruction="Собери карточку",
        input_schema=registry.InputSchema(max_materials=2),
    )
    draft = state.save_draft(first, expected_revision=0)
    with pytest.raises(ValueError, match="Черновик уже изменён"):
        draft.save_draft(first, expected_revision=0)
    published = draft.publish(expected_revision=1)
    assert published.publish(expected_revision=1) is published
    active = published.activate("r1", expected_active=registry.BUILTIN.label)
    edit = active.save_draft(registry.SkillDefinition(instruction="Уточни"), expected_revision=1)
    assert edit.published[1].definition is first
    with pytest.raises(ValidationError, match="frozen"):
        edit.published[1].definition.instruction = "Переписано"
    with pytest.raises(ValueError, match="Активная версия"):
        edit.rollback(expected_active=registry.BUILTIN.label)
    assert edit.rollback(expected_active="r1").active == registry.BUILTIN.label


def test_schemas_accept_limits_and_reject_code_or_external_references():
    schema = registry.InputSchema(max_materials=2)
    assert schema.json_schema()["properties"]["materials"]["maxItems"] == 2
    assert (
        registry.OutputSchema(max_summary_chars=50).json_schema()["properties"]["summary"][
            "maxLength"
        ]
        == 50
    )
    structural = registry.OutputSchema.model_validate({"required_sections": ["gaps"]})
    assert structural.json_schema()["required"] == ["summary", "gaps"]
    with pytest.raises(ValidationError, match="отсутствуют разделы"):
        registry._card_model(structural, {}).model_validate({"summary": "Материал"})
    with pytest.raises(ValidationError, match="Минимум материалов"):
        registry.InputSchema(min_materials=2, max_materials=1)
    with pytest.raises(ValidationError):
        registry.OutputSchema.model_validate({"required_sections": [{"$ref": "file:///bad"}]})
    for extra in ("code", "$ref", "model"):
        with pytest.raises(ValidationError, match="Extra inputs"):
            registry.SkillDefinition.model_validate({"instruction": "Текст", extra: "something"})


@pytest.fixture
def claimed(monkeypatch):
    execution = Execution(uuid4(), uuid4(), 1, 3)
    ctx = PaidStepContext(execution.id, execution.token, "understanding", "domain", None, None)
    monkeypatch.setattr(get_settings(), "llm_model_check", "simulated-reviewer")
    reset = current_execution.set(execution)
    try:
        with paid_step_scope(ctx):
            yield ctx
    finally:
        current_execution.reset(reset)


@pytest.fixture
def material():
    return registry.Material(id=uuid4(), title="Расписание", text="Автобус 12 идёт по Садовой.")


def test_draft_preview_pins_model_and_downgrades_unverified_sources(claimed, monkeypatch, material):
    calls = []

    def complete(call, schema):
        calls.append(call)
        scoped = current_paid_step()
        assert scoped.operation_id == claimed.operation_id
        assert scoped.token == claimed.token and scoped.unit_key == "registry-card"
        assert call.require_model_match and call.model == "simulated-reviewer"
        return schema.model_validate(
            {
                "summary": "Объезд",
                "known_facts": [
                    {
                        "text": "Маршрут по Садовой",
                        "refs": [{"material": "M1", "quote": material.text}],
                    },
                    {
                        "text": "Маршрут отменён",
                        "refs": [{"material": "M2", "quote": material.text}],
                    },
                    {
                        "text": "Маршрут изменён",
                        "refs": [{"material": "M1", "quote": "Вымышленная цитата"}],
                    },
                ],
                "unverified_claims": [{"text": "Дата неизвестна"}],
            }
        ), call.model

    monkeypatch.setattr(registry, "run_skill", complete)
    snapshot = registry.RunSnapshot.from_draft(
        registry.Draft(revision=1, definition=registry.SkillDefinition(instruction="Изучи отчёт.")),
        "simulated-reviewer",
    )
    # Restore a snapshot as the worker does after the draft has been queued.
    snapshot = registry.RunSnapshot.model_validate_json(snapshot.model_dump_json())
    result = registry.run_snapshot(
        snapshot, registry.PreviewInput(title="Тема", materials=(material,)), run_id=uuid4()
    )
    assert len(calls) == 1
    assert "недоверенные данные" in calls[0].system and "Изучи отчёт." in calls[0].system
    assert result.version == snapshot.version and result.draft_revision == 1
    assert result.definition_digest == snapshot.definition.digest()
    assert result.model == "simulated-reviewer"
    assert result.sources[0].material_id == material.id
    assert [fact.text for fact in result.card.known_facts] == ["Маршрут по Садовой"]
    assert {item.text for item in result.card.unverified_claims} == {
        "Дата неизвестна",
        "Маршрут отменён",
        "Маршрут изменён",
    }


def test_run_rejects_missing_queue_context(material, monkeypatch):
    def unexpected(*args):
        pytest.fail("Запуск модели без контекста очереди")

    monkeypatch.setattr(registry, "run_skill", unexpected)
    snapshot = registry.RunSnapshot.from_version(registry.BUILTIN, "simulated-reviewer")
    with pytest.raises(PaidStepStopped, match="lost_lease"):
        registry.run_snapshot(
            snapshot, registry.PreviewInput(title="Тема", materials=(material,)), run_id=uuid4()
        )


def test_stale_model_and_invalid_inputs_stop_before_provider(claimed, monkeypatch, material):
    def unexpected(*args):
        pytest.fail("Ошибка входа должна обнаружиться перед вызовом модели")

    monkeypatch.setattr(registry, "run_skill", unexpected)
    draft = registry.Draft(
        revision=1,
        definition=registry.SkillDefinition(
            instruction="Карточка",
            input_schema=registry.InputSchema(max_total_chars=3),
        ),
    )
    for model in ("simulated-reviewer", "changed"):
        snapshot = registry.RunSnapshot.from_draft(draft, model)
        with pytest.raises(PaidStepStopped, match="input_changed"):
            registry.run_snapshot(
                snapshot, registry.PreviewInput(title="Тема", materials=(material,)), run_id=uuid4()
            )


def test_effective_output_limits_reject_model_response(claimed, monkeypatch, material):
    def complete(call, model):
        return model.model_validate(json.loads('{"summary":"слишком длинно"}')), call.model

    monkeypatch.setattr(registry, "run_skill", complete)
    state = registry.RegistryState().save_draft(
        registry.SkillDefinition(
            instruction="Кратко", output_schema=registry.OutputSchema(max_summary_chars=3)
        ),
        expected_revision=0,
    )
    snapshot = registry.RunSnapshot.from_draft(state.draft, "simulated-reviewer")
    with pytest.raises(ValidationError, match="Резюме превышает"):
        registry.run_snapshot(
            snapshot, registry.PreviewInput(title="Тема", materials=(material,)), run_id=uuid4()
        )
