"""Decisions API AITUNNEL (`POST {base}/decisions`): вероятностные ответы на заданные вопросы.

Модель не пишет текст, а оценивает «да/нет», выбор или шкалу. Дёшево и быстро (E-028), но без
объяснений — поэтому используется только как подсказка («светофор», судейство), а решения,
блокирующие активацию, опираются на полный отчёт LLM.
"""

from __future__ import annotations

import time
from typing import Any, Protocol
from uuid import UUID

import httpx

from app.ai.paid_steps import PaidRequest, PaidStepStopped, current_paid_step, execute_paid_step
from app.config import get_settings
from app.db import session_factory
from app.models import AiRun


class DecisionsUnavailable(Exception):
    """Decisions не настроен или провайдер ответил ошибкой — подсказки просто нет."""


class DecisionsProvider(Protocol):
    model: str

    def decide(
        self, state: Any, questions: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Возвращает (answers, usage)."""
        ...


class AitunnelDecisions:
    def __init__(self) -> None:
        s = get_settings()
        assert s.llm_base_url and s.llm_api_key and s.decisions_model
        self.url = s.llm_base_url.rstrip("/") + "/decisions"
        self.key = s.llm_api_key.get_secret_value()
        self.model = s.decisions_model

    def decide(
        self, state: Any, questions: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        r = httpx.post(
            self.url,
            headers={"Authorization": f"Bearer {self.key}"},
            json={"model": self.model, "state": state, "questions": questions},
            timeout=30,
        )
        if r.status_code != 200:
            raise DecisionsUnavailable(f"HTTP {r.status_code}")
        d = r.json()
        if not isinstance(d, dict):
            raise DecisionsUnavailable("Некорректный формат ответа Decisions")
        usage = d.get("usage")
        return d.get("answers", {}), usage if isinstance(usage, dict) else {}


_override: DecisionsProvider | None = None


def set_decisions_override(provider: DecisionsProvider | None) -> None:
    global _override
    _override = provider


def decisions_configured() -> bool:
    if _override is not None:
        return True
    s = get_settings()
    return bool(s.llm_base_url and s.llm_api_key and s.decisions_model)


def _is_probability(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1


def _validate_answers(answers: Any, questions: dict[str, Any]) -> None:
    for key, question in questions.items():
        answer = answers.get(key) if isinstance(answers, dict) else None
        kind = question["type"]
        if not isinstance(answer, dict) or answer.get("type", kind) != kind:
            raise DecisionsUnavailable(f"Нет корректного ответа Decisions на вопрос {key}")
        if kind == "choice":
            choice = answer.get("choice")
            if not isinstance(choice, str) or choice not in question["criteria"]:
                raise DecisionsUnavailable(f"Недопустимый вариант Decisions для {key}")
        if kind == "noul" and not _is_probability(answer.get("noul")):
            raise DecisionsUnavailable(f"Недопустимая вероятность Decisions для {key}")
        if answer.get("confidence") is not None and not _is_probability(answer["confidence"]):
            raise DecisionsUnavailable(f"Недопустимая уверенность Decisions для {key}")


def decide(
    skill: str,
    state: Any,
    questions: dict[str, Any],
    *,
    actor_id: UUID | None,
    entity_type: str,
    entity_id: str,
) -> tuple[dict[str, Any], str]:
    if not decisions_configured():
        raise DecisionsUnavailable("Decisions не настроен")
    provider: DecisionsProvider = _override or AitunnelDecisions()
    context = current_paid_step()
    if context is not None:
        if not isinstance(provider, AitunnelDecisions):
            raise PaidStepStopped("operation_failed")

        def decode(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
            answers = payload.get("answers")
            if not isinstance(answers, dict):
                raise PaidStepStopped("invalid_result")
            try:
                _validate_answers(answers, questions)
            except DecisionsUnavailable:
                raise PaidStepStopped("invalid_result") from None
            model = payload.get("model")
            return answers, model if isinstance(model, str) and model else provider.model

        return execute_paid_step(
            context,
            PaidRequest(
                provider.url,
                provider.key,
                {"model": provider.model, "state": state, "questions": questions},
                30,
                skill,
                "1.0",
                entity_type=entity_type,
                entity_id=entity_id,
            ),
            decode,
        )

    started = time.perf_counter()
    error: str | None = None
    usage: dict[str, Any] = {}
    try:
        answers, usage = provider.decide(state, questions)
        _validate_answers(answers, questions)
        return answers, provider.model
    except (httpx.HTTPError, ValueError, DecisionsUnavailable) as e:
        error = str(e) or type(e).__name__
        raise DecisionsUnavailable(error) from e
    finally:
        with session_factory()() as db:
            db.add(
                AiRun(
                    skill=skill,
                    skill_version="1.0",
                    model=provider.model,
                    status="error" if error else "ok",
                    entity_type=entity_type,
                    entity_id=entity_id,
                    prompt_tokens=usage.get("input_tokens"),
                    completion_tokens=usage.get("output_tokens"),
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    attempts=1,
                    error=error,
                    created_by_id=actor_id,
                    cost_rub=usage.get("cost_rub"),
                )
            )
            db.commit()
