"""Адаптер эмбеддингов (E-037): OpenAI-совместимый `/embeddings` того же провайдера, что и LLM.

Без модели или ключа — `embeddings_configured() == False`, поиск работает только по словам,
интерфейс честно показывает «смысловой поиск не подключён». В тестах — `set_embedder_override`.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from functools import partial

import httpx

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
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _paid_vectors(payload: dict, count: int, dimensions: int) -> list[list[float]]:
    rows = payload["data"]
    if not isinstance(rows, list) or len(rows) != count:
        raise PaidStepStopped("invalid_result")
    by_index = {}
    for row in rows:
        index, vector = row["index"], row["embedding"]
        if (
            type(index) is not int
            or not 0 <= index < count
            or index in by_index
            or not isinstance(vector, list)
            or len(vector) != dimensions
            or any(type(v) not in (float, int) or not math.isfinite(v) for v in vector)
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
        return [_normalize(v) for v in _override(texts)]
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

    with httpx.Client(timeout=s.llm_timeout_seconds) as client:
        for i in range(0, len(texts), BATCH):
            chunk = [t[:8000] for t in texts[i : i + BATCH]]
            for attempt in range(3):
                r = client.post(
                    f"{s.llm_base_url.rstrip('/')}/embeddings",
                    headers={"Authorization": f"Bearer {s.llm_api_key.get_secret_value()}"},
                    json={
                        "model": s.embedding_model,
                        "input": chunk,
                        "dimensions": s.embedding_dimensions,
                    },
                )
                if r.status_code == 200:
                    break
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise ApiError(
                    502, "embeddings_failed", f"Провайдер эмбеддингов ответил {r.status_code}"
                )
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            vecs = [d["embedding"] for d in data]
            if any(len(v) != s.embedding_dimensions for v in vecs):
                raise ApiError(502, "embeddings_failed", "Размер вектора не совпадает с настройкой")
            out += [_normalize(v) for v in vecs]
    return out
