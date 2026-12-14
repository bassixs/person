"""Клиент LLM для навыков: OpenAI-compatible /chat/completions, строгий JSON, повторы, трасса.

Правила (CLAUDE.md, ТЗ §6):
- провайдер задаётся конфигурацией (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL); ключ не покидает сервер;
- без настройки — честная ошибка 503 «не подключено», никаких выдуманных результатов;
- ответ модели валидируется Pydantic-схемой навыка; при ошибке — повтор с указанием проблемы;
- каждый вызов пишется в ai_runs (успех и ошибка) отдельной транзакцией — трасса не теряется при откате.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError

from app.ai.paid_steps import (
    STRUCTURE_CODES,
    VALIDATION_CODES,
    VALIDATION_PATHS,
    PaidRequest,
    PaidStepStopped,
    current_paid_step,
    execute_paid_step,
    validate_profile_issues,
)
from app.config import get_settings
from app.db import session_factory
from app.errors import ApiError
from app.models import AiRun

T = TypeVar("T", bound=BaseModel)


@dataclass
class Completion:
    text: str
    model: str | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_rub: float | None = None


class LlmProvider(Protocol):
    model: str

    def complete(self, messages: list[dict[str, str]]) -> Completion: ...


class OpenAICompatibleProvider:
    def __init__(self, model: str | None = None) -> None:
        s = get_settings()
        assert s.llm_base_url and s.llm_api_key and s.llm_model
        self.base_url = s.llm_base_url.rstrip("/")
        self.key = s.llm_api_key.get_secret_value()
        self.model = model or s.llm_model
        self.timeout = s.llm_timeout_seconds
        self.json_mode = s.llm_json_mode
        self.max_tokens = s.llm_max_tokens

    def request_body(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        if self.json_mode:
            instruction = "Верни ответ одним JSON-объектом без Markdown и текста вне объекта."
            if messages and messages[0]["role"] == "system":
                messages = [
                    {**messages[0], "content": f"{messages[0]['content']}\n\n{instruction}"},
                    *messages[1:],
                ]
            else:
                messages = [{"role": "system", "content": instruction}, *messages]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.4,
            "max_tokens": self.max_tokens,
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def complete(self, messages: list[dict[str, str]]) -> Completion:
        raise ApiError(503, "paid_execution_required", "ИИ-операция требует финансового допуска")


def _completion(data: dict[str, Any]) -> Completion:
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        raise ValueError("Отсутствует текст ответа")
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("Некорректный формат usage")
    return Completion(
        text=content,
        model=data["model"] if isinstance(data.get("model"), str) else None,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        cost_rub=usage.get("cost_rub", usage.get("cost")),
    )


# Подмена провайдера в тестах (никогда не используется в рабочем коде).
_override: LlmProvider | None = None


def set_provider_override(provider: LlmProvider | None) -> None:
    global _override
    _override = provider


def llm_configured() -> bool:
    if _override is not None:
        return True
    s = get_settings()
    return bool(s.llm_base_url and s.llm_api_key and s.llm_model)


def get_provider(model: str | None = None) -> LlmProvider:
    if _override is not None:
        return _override
    if not llm_configured():
        raise ApiError(
            503,
            "llm_not_configured",
            "ИИ не подключён: задайте LLM-провайдера на сервере. "
            "Пока можно работать с паспортом вручную.",
        )
    return OpenAICompatibleProvider(model)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _parse_json(text: str) -> Any:
    cleaned = _FENCE.sub("", text.strip())
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("В ответе нет JSON-объекта")
    return json.loads(cleaned[start : end + 1])


@dataclass
class SkillCall:
    skill: str
    version: str
    system: str
    user: str
    actor_id: UUID | None
    entity_type: str
    entity_id: str
    model: str | None = None  # модель роли (E-028); None — основная
    require_model_match: bool = False
    max_attempts: int = 2
    trace: dict[str, Any] = field(default_factory=dict)


def _safe_path(loc: tuple[str | int, ...]) -> str:
    path = ""
    for part in loc:
        if isinstance(part, int):
            candidate = path + "[]"
        elif part.isascii() and part.isidentifier() and len(part) <= 128:
            candidate = f"{path}.{part}" if path else part
        else:
            break
        if candidate not in VALIDATION_PATHS:
            break
        path = candidate
    return path or "$"


def _profile_issues(exc: ValidationError) -> list[dict[str, str]] | None:
    issues: list[dict[str, str]] = []
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    # Evidence.value is a string/list union. Drop branch names and irrelevant
    # type mismatches when the matching branch reports a concrete constraint.
    union_types: dict[tuple[str | int, ...], set[str]] = {}
    for error in errors:
        loc = error["loc"]
        if len(loc) > 5 and loc[0] == "sections" and loc[2] == "fields" and loc[4] == "value":
            union_types.setdefault(loc[:5], set()).add(error["type"])
    for error in errors:
        loc, key = error["loc"], error["type"]
        kind = "structure"
        code = STRUCTURE_CODES.get(key, "structure_other")
        if key in VALIDATION_CODES["domain"] or key == "value_error":
            kind = "domain"
            code = "domain_other" if key == "value_error" else key
        elif len(loc) > 5 and loc[:5] in union_types:
            types = union_types[loc[:5]]
            if types == {"string_type", "list_type"}:
                code = "value_type"
            elif len(loc) == 6 and key in {"string_type", "list_type"}:
                continue
            loc = loc[:5] + loc[6:]
        issue = {"kind": kind, "code": code, "path": _safe_path(loc)}
        if issue not in issues:
            issues.append(issue)
            if len(issues) == 5:
                break
    return validate_profile_issues(issues)


class _InvalidResult(PaidStepStopped):
    """Expose only bounded diagnostics to the receipt writer."""

    validation_issues: list[dict[str, str]] | None = None

    def __init__(self, payload: dict[str, Any], issue: str) -> None:
        super().__init__("invalid_result")
        choices = payload.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        limited = isinstance(first, dict) and first.get("finish_reason") == "length"
        self.result_issue = "length_limit" if limited else issue


def run_skill(call: SkillCall, schema: type[T]) -> tuple[T, str]:
    """Вызывает модель и возвращает (валидированный результат, имя модели)."""
    provider = get_provider(call.model)
    messages = [
        {"role": "system", "content": call.system},
        {"role": "user", "content": call.user},
    ]
    context = current_paid_step()
    if context is not None:
        if not isinstance(provider, OpenAICompatibleProvider):
            raise PaidStepStopped("operation_failed")

        def decode(payload: dict[str, Any]) -> tuple[T, str]:
            try:
                completion = _completion(payload)
            except (KeyError, IndexError, TypeError, ValueError):
                raise _InvalidResult(payload, "invalid_format") from None
            if call.require_model_match and (not call.model or completion.model != call.model):
                raise PaidStepStopped("model_mismatch")
            try:
                parsed = _parse_json(completion.text)
            except ValueError:
                raise _InvalidResult(payload, "invalid_json") from None
            try:
                result = schema.model_validate(parsed)
            except ValidationError as exc:
                failure = _InvalidResult(payload, "schema_violation")
                if (
                    failure.result_issue == "schema_violation"
                    and getattr(schema, "profile_v2_diagnostics", False) is True
                ):
                    try:
                        failure.validation_issues = _profile_issues(exc)
                    except Exception:  # noqa: BLE001
                        # Optional diagnostics must never prevent settlement.
                        failure.validation_issues = None
                raise failure from None
            return result, completion.model or provider.model

        return execute_paid_step(
            context,
            PaidRequest(
                f"{provider.base_url}/chat/completions",
                provider.key,
                provider.request_body(messages),
                provider.timeout,
                call.skill,
                call.version,
                entity_type=call.entity_type,
                entity_id=call.entity_id,
            ),
            decode,
        )

    if isinstance(provider, OpenAICompatibleProvider):
        raise ApiError(503, "paid_execution_required", "ИИ-операция требует финансового допуска")

    started = time.perf_counter()
    prompt_tokens = completion_tokens = 0
    cost = 0.0
    last_error = ""
    attempts = 0
    model = None if call.require_model_match else provider.model
    for attempts in range(1, call.max_attempts + 1):
        try:
            c = provider.complete(messages)
        except httpx.HTTPError as e:
            last_error = f"Сетевая ошибка LLM: {type(e).__name__}"
            break
        except ApiError as e:
            last_error = e.message
            break
        model = c.model if call.require_model_match else c.model or provider.model
        prompt_tokens += c.prompt_tokens or 0
        completion_tokens += c.completion_tokens or 0
        cost += c.cost_rub or 0.0
        if call.require_model_match and (not model or model != call.model):
            last_error = "Провайдер не подтвердил запрошенную финальную модель."
            break
        try:
            result = schema.model_validate(_parse_json(c.text))
        except (ValueError, ValidationError) as e:
            last_error = str(e)[:1500]
            messages += [
                {"role": "assistant", "content": c.text[:4000]},
                {
                    "role": "user",
                    "content": "Ответ не прошёл проверку схемы:\n"
                    f"{last_error}\nВерни только исправленный JSON-объект, без пояснений.",
                },
            ]
            continue
        _record(call, "ok", model, prompt_tokens, completion_tokens, started, attempts, None, cost)
        return result, model or ""
    _record(
        call, "error", model, prompt_tokens, completion_tokens, started, attempts, last_error, cost
    )
    raise ApiError(
        502,
        "llm_failed",
        (
            f"Финальная проверка не завершена. {last_error}"
            if call.require_model_match
            else "ИИ не смог дать корректный ответ. Попробуйте ещё раз — паспорт не изменён."
        ),
        {"reason": last_error[:300]},
    )


def _record(
    call: SkillCall,
    status: str,
    model: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    started: float,
    attempts: int,
    error: str | None,
    cost: float = 0.0,
) -> None:
    with session_factory()() as db:
        db.add(
            AiRun(
                skill=call.skill,
                skill_version=call.version,
                model=model,
                status=status,
                entity_type=call.entity_type,
                entity_id=call.entity_id,
                prompt_tokens=prompt_tokens or None,
                completion_tokens=completion_tokens or None,
                latency_ms=round((time.perf_counter() - started) * 1000),
                attempts=max(attempts, 1),
                error=error,
                created_by_id=call.actor_id,
                cost_rub=round(cost, 4) if cost else None,
            )
        )
        db.commit()
