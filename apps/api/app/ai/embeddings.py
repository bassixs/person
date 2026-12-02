"""Адаптер эмбеддингов (E-037): OpenAI-совместимый `/embeddings` того же провайдера, что и LLM.

Без модели или ключа — `embeddings_configured() == False`, поиск работает только по словам,
интерфейс честно показывает «смысловой поиск не подключён». В тестах — `set_embedder_override`.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from functools import partial

from app.ai.paid_steps import PaidRequest, PaidStepStopped, current_paid_step, execute_paid_step
from app.config import get_settings
from app.errors import ApiError

BATCH = 64

Embedder = Callable[[Sequence[str]], list[list[float]]]
_override: Embedder | None = None


def set_embedder_override(fn: Embedder | None) -> None:
    global _override
    _override = fn


def embeddings_configured() -> bool:
    if _override is not None:
        return True
    s = get_settings()
    return bool(s.embedding_model and s.llm_base_url and s.llm_api_key)


def model_name() -> str:
    return "test-embedder" if _override is not None else (get_settings().embedding_model or "")


def dimensions() -> int:
    return get_settings().embedding_dimensions


def _normalize(v: list[float]) -> list[float]:
    scale = max(abs(x) for x in v)
    if scale == 0:
        raise PaidStepStopped("invalid_result")
    scaled = [x / scale for x in v]
    norm = math.hypot(*scaled)
    return [x / norm for x in scaled]


def _finite_number(value: object) -> bool:
    try:
        return type(value) in (float, int) and math.isfinite(value)  # type: ignore[arg-type]
    except OverflowError:
        return False


def _paid_vectors(payload: dict, count: int, dimensions: int) -> list[list[float]]:
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) != count:
        raise PaidStepStopped("invalid_result")
    by_index = {}
    for row in rows:
        if not isinstance(row, dict):
            raise PaidStepStopped("invalid_result")
        index, vector = row.get("index"), row.get("embedding")
        if (
            type(index) is not int
            or not 0 <= index < count
            or index in by_index
            or not isinstance(vector, list)
            or len(vector) != dimensions
            or any(not _finite_number(v) for v in vector)
        ):
            raise PaidStepStopped("invalid_result")
        by_index[index] = _normalize(vector)
    return [by_index[i] for i in range(count)]


def embed(texts: Sequence[str]) -> list[list[float]]:
    """Векторы единичной длины (косинусная близость = скалярное произведение)."""
    if not texts:
        return []
    context = current_paid_step()
    if _override is not None:
        if context is not None:
            raise PaidStepStopped("operation_failed")
        rows = [{"index": n, "embedding": v} for n, v in enumerate(_override(texts))]
        return _paid_vectors({"data": rows}, len(texts), dimensions())
    s = get_settings()
    if not embeddings_configured():
        raise ApiError(503, "embeddings_not_configured", "Смысловой поиск не подключён")
    assert s.llm_base_url and s.llm_api_key
    out: list[list[float]] = []
    if context is not None:
        for i in range(0, len(texts), BATCH):
            chunk = [t[:8000] for t in texts[i : i + BATCH]]
            out.extend(
                execute_paid_step(
                    context,
                    PaidRequest(
                        f"{s.llm_base_url.rstrip('/')}/embeddings",
                        s.llm_api_key.get_secret_value(),
                        {
                            "model": s.embedding_model,
                            "input": chunk,
                            "dimensions": s.embedding_dimensions,
                        },
                        s.llm_timeout_seconds,
                        "embeddings",
                        "1.0",
                        unit_suffix=str(i // BATCH),
                    ),
                    partial(_paid_vectors, count=len(chunk), dimensions=s.embedding_dimensions),
                )
            )
        return out

    raise ApiError(
        503, "paid_execution_required", "Смысловой поиск требует допуска к платной операции"
    )
