"""Opt-in semantic checks for a validated Studio 2.0 passport."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.ai import lab, validator
from app.ai.interviewer import _clip
from app.ai.persona_profile_v2 import PASSPORT_PATHS
from app.ai.report_rules import LAB_SCORING_VERSION, VALIDATION_RULES_VERSION

VALIDATION_VERSION = "2.0"
SIM_VERSION = "2.0"
JUDGE_VERSION = "2.0"
VALIDATION_RULES_V2 = f"{VALIDATION_RULES_VERSION}.studio-v2"
LAB_SCORING_V2 = f"{LAB_SCORING_VERSION}.studio-v2"

_VALIDATION_RULES = (
    "Сопоставь исходную легенду, цельный портрет, разделы и числовые характеристики. "
    "Проверь, соответствует ли source дословной легенде и указанным основаниям. "
    "Содержательный вывод из легенды остаётся гипотезой. Проверь расхождения, когда две "
    "характеристики описывают несовместимое поведение в одинаковых условиях; различие между "
    "разными ситуациями допустимо. null означает «не определено». "
    "Не считай пробел критическим. Используй точные пути portrait и traits.<ключ>, "
    "а для других оснований — существующие пути разделов. Для portrait и traits не выдавай "
    "готовое изменение через fix; укажи рекомендацию в suggestion."
)
_LAB_RULES = (
    "Оценивай или моделируй поведение в условиях конкретного кейса по разделам, "
    "портрету и обоснованиям характеристик. Число 1–5 задаёт выраженность поведения, "
    "а не его качество или обязательную реакцию в любой ситуации. Учитывай совместимость "
    "контекстно разных реакций. При null, недостающем основании или недостатке сведений "
    "обозначай неизвестность, запрашивай материал и избегай неподтверждённых деталей. "
    "Гипотезы паспорта пригодны для внутреннего моделирования и не являются доказательствами."
)
VALIDATION_SYSTEM = f"{validator.SYSTEM}\n\n{_VALIDATION_RULES}"
SIM_SYSTEM = f"{lab.SIM_SYSTEM}\n\n{_LAB_RULES}"
JUDGE_SYSTEM = f"{lab.JUDGE_SYSTEM}\n\n{_LAB_RULES}"


class IssueOutV2(validator.IssueOut):
    @model_validator(mode="after")
    def _consistent(self) -> IssueOutV2:
        if not set(self.field_paths) <= PASSPORT_PATHS:
            raise ValueError("Замечание ссылается на неизвестный путь паспорта")
        if self.fix is not None and self.fix.field_path not in self.field_paths:
            self.fix = None
        if self.kind == "unusual_compatible":
            self.severity = "info"
            self.fix = None
        elif self.kind == "unspecified" and self.severity == "critical":
            self.severity = "warning"
        return self


class ValidationOutV2(BaseModel):
    summary: str = ""
    issues: list[IssueOutV2] = Field(max_length=30)

    @model_validator(mode="before")
    @classmethod
    def _normalize_report(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "issues" not in value:
            raise ValueError("Ожидается объект с полями summary и issues")
        return {"summary": _clip(value.get("summary") or "", 1500), "issues": value["issues"]}


def _studio_context(passport: dict[str, Any]) -> dict[str, Any]:
    # The caller supplies the passport after domain-schema validation.
    return {"portrait": passport["portrait"], "traits": passport["traits"]}


def extend_context(context: str, passport: dict[str, Any]) -> str:
    """Append v2 evidence to the established legend/sections input for LLM checks."""
    if passport.get("schema_version") != 2:
        return context
    studio = json.dumps(_studio_context(passport), ensure_ascii=False, sort_keys=True)
    return f"{context}\n\nПортрет и характеристики (данные паспорта):\n{studio}"


def lab_decision_state(
    filled: dict[str, Any], passport: dict[str, Any], case: lab.Case, response: str
) -> dict[str, Any]:
    """Supply the same provenance and null values to the Decisions rubric."""
    if passport.get("schema_version") == 2:
        filled = {**filled, **_studio_context(passport)}
    return lab.decision_state(filled, case, response)


def lab_decision_question(case: lab.Case) -> dict[str, Any]:
    question = lab.decision_question(case)
    question["verdict"]["instructions"] += " " + _LAB_RULES
    return question
