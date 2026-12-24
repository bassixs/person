"""Граница платной отправки E040. Порт передаёт исполнитель, хранилищем владеет 10."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from types import MappingProxyType
from typing import Any, Literal, Never, Protocol, TypedDict, TypeVar, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import job_queue
from app.config import get_settings
from app.db import session_factory
from app.job_queue import Execution, LeaseLost
from app.model_identity import matches_requested_model
from app.models import AiRun, BackgroundJob, PaidStep
from app.passport import FIELD_TYPES, TRAIT_KEYS

T = TypeVar("T")
Disposition = Literal["recorded", "already_recorded", "reconciliation_required"]
ReceiptOutcome = Literal["confirmed_result", "confirmed_error", "financial_only"]


FINISH_REASONS = frozenset(
    {"stop", "length", "content_filter", "tool_calls", "function_call", "other"}
)
RESULT_ISSUES = frozenset({"invalid_format", "invalid_json", "schema_violation", "length_limit"})


STRUCTURE_CODES = MappingProxyType(
    {
        "missing": "required",
        "extra_forbidden": "extra",
        "int_type": "integer_expected",
        "string_type": "string_expected",
        "list_type": "array_expected",
        "dict_type": "object_expected",
        "model_type": "object_expected",
        "literal_error": "invalid_choice",
        "enum": "invalid_choice",
        "string_too_short": "text_short",
        "string_too_long": "text_long",
        "string_pattern_mismatch": "text_pattern",
        "too_short": "items_min",
        "too_long": "items_max",
        "greater_than_equal": "number_range",
        "less_than_equal": "number_range",
    }
)
VALIDATION_CODES = MappingProxyType(
    {
        "structure": frozenset(STRUCTURE_CODES.values()) | {"value_type", "structure_other"},
        "domain": frozenset(
            {
                "section_missing",
                "section_extra",
                "trait_missing",
                "trait_extra",
                "field_locked",
                "field_unknown",
                "tags_expected",
                "text_expected",
                "unknown_nonnull",
                "known_null",
                "quote_forbidden",
                "path_required",
                "path_duplicate",
                "path_scope",
                "path_unknown",
                "portrait_count",
                "portrait_total",
                "conflict_count",
                "question_count",
                "narrative_length",
                "domain_other",
            }
        ),
    }
)


def _validation_paths() -> frozenset[str]:
    paths = {"$", "sections", "traits"}
    for section, fields in FIELD_TYPES.items():
        base = f"sections.{section}"
        paths.update((base, f"{base}.fields", f"{base}.narrative_hypothesis"))
        for field_name, field_type in fields.items():
            field_path = f"{base}.fields.{field_name}"
            paths.add(field_path)
            paths.update(f"{field_path}.{key}" for key in ("kind", "value", "quote"))
            if field_type == "tags":
                paths.add(f"{field_path}.value[]")
    for trait in TRAIT_KEYS:
        base = f"traits.{trait}"
        paths.add(base)
        paths.update(f"{base}.{key}" for key in ("value", "rationale", "paths", "paths[]"))
    for name in ("portrait_fragments", "questions", "conflicts"):
        paths.update((name, f"{name}[]"))
        paths.update(f"{name}[].{key}" for key in ("text", "paths", "paths[]"))
    paths.add("portrait_fragments[].kind")
    return frozenset(paths)


VALIDATION_PATHS = _validation_paths()


def validate_profile_issues(value: object) -> list[dict[str, str]] | None:
    """Copy an already normalized block or discard it in full, without inspecting raw errors."""
    if type(value) is not list or not 1 <= len(value) <= 5:
        return None
    clean: list[dict[str, str]] = []
    for item in value:
        if type(item) is not dict or len(item) != 3:
            return None
        if any(type(k) is not str or type(v) is not str for k, v in item.items()):
            return None
        if item.keys() != {"kind", "code", "path"}:
            return None
        kind, code, path = item["kind"], item["code"], item["path"]
        if kind not in VALIDATION_CODES or code not in VALIDATION_CODES[kind]:
            return None
        if len(path) > 128 or not path.isascii() or path not in VALIDATION_PATHS or item in clean:
            return None
        clean.append({"kind": kind, "code": code, "path": path})
    if len(json.dumps(clean, separators=(",", ":")).encode("utf-8")) > 1536:
        return None
    return clean


def is_profile_v2_step(stage: str, schema_version: object) -> bool:
    # V2 binds rules version 3 and the SHA-256 of the skill definition in the paid unit.
    return (
        stage == "persona-profile"
        and isinstance(schema_version, str)
        and re.fullmatch(r"[34]\.[0-9a-f]{64}", schema_version) is not None
    )


def _finish_reason(payload: dict[str, Any]) -> str | None:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    if not isinstance(reason, str) or not reason:
        return None
    return reason if reason in FINISH_REASONS else "other"


class StepState(TypedDict):
    state: str
    result_ref: str | None
    input_digest: str
    actual_model: str | None


class Reservation(TypedDict):
    status: Literal["reserved", "reused", "blocked", "lost_lease"]
    attempt_id: UUID | None
    client_request_id: UUID | None


class PaidStepStore(Protocol):
    def prepare(
        self,
        operation_id: UUID,
        token: UUID,
        stage: str,
        unit_key: str,
        input_digest: str,
        requested_model: str | None,
        provider: str,
        *,
        endpoint: str | None = None,
        instruction_version: str | None = None,
        schema_version: str | None = None,
    ) -> UUID: ...

    def load(self, step_id: UUID) -> StepState | None: ...

    def reserve(
        self,
        step_id: UUID,
        token: UUID,
        *,
        reuse_only: bool = False,
    ) -> Reservation: ...

    def confirm_send(
        self, operation_id: UUID, token: UUID, attempt_id: UUID, client_request_id: UUID
    ) -> bool: ...

    def record_receipt(
        self,
        attempt_id: UUID,
        outcome: ReceiptOutcome,
        evidence: dict[str, Any],
    ) -> Disposition: ...

    def mark_unknown(self, attempt_id: UUID, reason: str) -> Disposition: ...


class ResultRef(TypedDict):
    result_ref: str
    result_hash: str


class ResultStore(Protocol):
    """Protected artifacts. Read verifies the immutable reference and stored hash."""

    def store_result(self, attempt_id: UUID, payload: Any) -> ResultRef: ...

    def read_result(self, result_ref: str) -> Any: ...


@dataclass(frozen=True)
class PaidStepContext:
    operation_id: UUID
    token: UUID
    stage: str
    unit_key: str
    store: PaidStepStore
    results: ResultStore
    actor_id: UUID | None = None
    # A schema/normalizer change can invalidate reuse independently of a prompt version.
    schema_version: str = "1"


class PaidStepStopped(Exception):
    """Propagates past interactive retries and fallbacks to the operation executor."""

    def __init__(self, reason_code: str, *, retryable: bool = False) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.retryable = retryable


_current: ContextVar[PaidStepContext | None] = ContextVar("paid_step", default=None)


@contextmanager
def paid_step_scope(context: PaidStepContext) -> Iterator[None]:
    reset = _current.set(context)
    try:
        yield
    finally:
        _current.reset(reset)


def current_paid_step() -> PaidStepContext | None:
    return _current.get()


class _JobFence(Protocol):
    # E040-10B owns and implements this runtime boundary.
    def fence(self, db: Session, execution: Execution) -> BackgroundJob: ...


def _fence(db: Session, execution: Execution) -> BackgroundJob:
    # The worker imports the adapters to dispatch operations.
    from app import jobs

    return cast(_JobFence, jobs).fence(db, execution)


def background_execution(kind: str) -> Execution | None:
    execution = job_queue.current_execution.get()
    context = current_paid_step()
    if execution is None and context is None:
        settings = get_settings()
        if settings.app_env == "test" and not settings.queue_execution_enabled:
            return None  # Existing inline regression harness.
    if (
        execution is None
        or context is None
        or context.operation_id != execution.id
        or context.token != execution.token
        or context.stage != kind
    ):
        raise LeaseLost
    return execution


def fence_background(db: Session, execution: Execution | None, domain_id: UUID) -> None:
    if execution is not None:
        # The session may still hold the snapshot used to build the prompt.
        db.expire_all()
        job = _fence(db, execution)
        if job.domain_id != domain_id:
            raise LeaseLost


def complete_background(db: Session, execution: Execution | None) -> None:
    if execution is not None:
        job_queue.finish(db, execution.id, execution.token, "done")
    db.commit()


_domain_step: ContextVar[bool] = ContextVar("domain_paid_step", default=False)


@contextmanager
def paid_unit(stage: str, unit_key: str, *, schema_version: str = "1") -> Iterator[None]:
    """Use a stable unit for this step, retaining the job identity and one-use send port."""
    context = current_paid_step()
    if context is None:
        yield
        return
    token = _domain_step.set(True)
    try:
        with paid_step_scope(
            replace(context, stage=stage, unit_key=unit_key, schema_version=schema_version)
        ):
            yield
    finally:
        _domain_step.reset(token)


@dataclass(frozen=True)
class PaidRequest:
    url: str
    key: str = field(repr=False)
    body: dict[str, Any] = field(repr=False)
    timeout: float
    skill: str
    instruction_version: str
    unit_suffix: str | None = None
    entity_type: str | None = None
    entity_id: str | None = None


def _digest(value: Any) -> str:
    data = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _identifier(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,256}", value):
        return value
    return None


def _receipt_amount(response: httpx.Response, cost: Any) -> str | None:
    if not isinstance(cost, int | float) or isinstance(cost, bool):
        return None

    try:
        # JSON's binary float may already have erased digits or underflowed to zero.
        amount = (
            Decimal(cost)
            if isinstance(cost, int)
            else response.json(parse_float=Decimal)["usage"]["cost_rub"]
        )
        if not isinstance(amount, Decimal) or not amount.is_finite():
            return None
        if amount < 0 or (not amount.is_zero() and amount.adjusted() > 12):
            return None
        if amount.is_zero():
            return "0"
        # The ledger accepts at most 13 integer and 12 fractional digits. Trap
        # loss of any digit, including a positive amount underflowing to zero.
        with localcontext() as ctx:
            ctx.prec = 26
            ctx.traps[Inexact] = True
            amount = amount.quantize(Decimal("0.000000000001"))
    except (Inexact, InvalidOperation):
        return None
    return format(amount, "f").rstrip("0").rstrip(".")


def _usage(data: dict[str, Any], response: httpx.Response) -> dict[str, Any]:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    amount = _receipt_amount(response, usage.get("cost_rub"))
    values: dict[str, Any] = {}
    if amount is not None:
        values.update(amount=amount, currency="RUB", cost_kind="provider_reported")
    for key, alternate in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
    ):
        value = usage.get(key, usage.get(alternate))
        if type(value) is int and 0 <= value <= 2**31 - 1:
            values[key] = value
    return values


def _reuse(
    context: PaidStepContext,
    step_id: UUID,
    input_digest: str,
    decode: Callable[[dict[str, Any]], T],
) -> T:
    stored = context.store.load(step_id)
    if stored is None:
        raise PaidStepStopped("invalid_result")
    ref = stored["result_ref"]
    if stored["state"] != "confirmed_result" or stored["input_digest"] != input_digest or not ref:
        raise PaidStepStopped("invalid_result")
    payload = context.results.read_result(ref)
    if not isinstance(payload, dict) or _identifier(payload.get("model")) != stored["actual_model"]:
        raise PaidStepStopped("model_mismatch")
    return decode(payload)


def _unknown(context: PaidStepContext, attempt_id: UUID, reason: str) -> Never:
    context.store.mark_unknown(attempt_id, reason)
    raise PaidStepStopped("payment_outcome_unknown")


def _correlation_id(response: httpx.Response) -> str | None:
    # Only the gateway header in a recognised format, never IDs echoed in the body.
    value = response.headers.get("x-request-id") or response.headers.get("request-id")
    if value and re.fullmatch(
        r"(?:chat|resp|msg|emb|dec)-[A-Za-z0-9]{22}"
        r"|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}",
        value,
    ):
        return value
    return None


def _unclear_trace(
    response: httpx.Response, payload: dict[str, Any], body: str, request_id: str | None
) -> str:
    """Only bounded categories, never upstream messages, raw headers or response data."""
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    content_type = {
        "application/json": "json",
        "application/problem+json": "json",
        "text/html": "html",
        "text/plain": "text",
    }.get(media, "other" if media else "missing")
    error = payload.get("error")
    fields = [
        "provider_response_unclear",
        f"http_status={response.status_code}",
        f"body_kind={body}",
        f"content_type={content_type}",
        f"body_bytes={len(response.content)}",
    ]
    if isinstance(error, dict):
        for key in ("code", "type"):
            value = error.get(key)
            if isinstance(value, int) and 100 <= value <= 599:
                value = str(value)
            if not isinstance(value, str) or not (
                re.fullmatch(r"[1-5][0-9]{2}", value)
                or value
                in {
                    "rate_limit_exceeded",
                    "rate_limit_error",
                    "insufficient_quota",
                    "insufficient_balance",
                    "invalid_request_error",
                    "invalid_api_key",
                    "authentication_error",
                    "permission_error",
                    "model_not_found",
                    "context_length_exceeded",
                    "unsupported_parameter",
                    "invalid_parameter",
                    "provider_error",
                    "overloaded_error",
                    "server_error",
                    "api_error",
                    "service_unavailable",
                    "timeout",
                    "not_found",
                    "bad_gateway",
                }
            ):
                value = "other" if key in error else "missing"
            fields.append(f"error_{key}={value}")
    if request_id:
        fields.append(f"(provider_request_id={request_id})")
    return " ".join(fields)


def _trace(
    context: PaidStepContext,
    attempt_id: UUID,
    status: str,
    evidence: dict[str, Any],
    request: PaidRequest,
    started: float,
    *,
    trace_error: str | None = None,
) -> None:
    # The attempt UUID also keys the legacy trace, so retrying a local write cannot double count.
    latency = round((time.perf_counter() - started) * 1000)
    amount = evidence.get("amount")
    with session_factory().begin() as db:
        db.execute(
            insert(AiRun)
            .values(
                id=attempt_id,
                skill=request.skill,
                skill_version=request.instruction_version,
                model=evidence.get("actual_model"),
                status=status,
                entity_type=request.entity_type,
                entity_id=request.entity_id,
                prompt_tokens=evidence.get("prompt_tokens"),
                completion_tokens=evidence.get("completion_tokens"),
                attempts=1,
                latency_ms=latency,
                error=trace_error or evidence.get("error_code"),
                created_by_id=context.actor_id,
                cost_rub=float(amount) if amount is not None else None,
            )
            .on_conflict_do_nothing(index_elements=[AiRun.id])
        )
    evidence.update(ai_run_id=str(attempt_id), latency_ms=latency)


def _receipt(
    context: PaidStepContext,
    attempt_id: UUID,
    outcome: ReceiptOutcome,
    evidence: dict[str, Any],
    request: PaidRequest,
    started: float,
    *,
    trace_error: str | None = None,
) -> None:
    _trace(
        context,
        attempt_id,
        "ok" if outcome == "confirmed_result" else "error",
        evidence,
        request,
        started,
        trace_error=trace_error,
    )
    disposition = context.store.record_receipt(attempt_id, outcome, evidence)
    if disposition not in ("recorded", "already_recorded"):
        raise PaidStepStopped("payment_outcome_unknown")


def execute_paid_step(
    context: PaidStepContext,
    request: PaidRequest,
    decode: Callable[[dict[str, Any]], T],
) -> T:
    """Reserve once, perform one HTTP POST and persist the receipt before releasing a result."""
    endpoint = urlsplit(request.url)
    provider = endpoint.hostname
    model = request.body.get("model")
    if (
        endpoint.scheme != "https"
        or not provider
        or endpoint.username is not None
        or endpoint.query
        or endpoint.fragment
        or not isinstance(model, str)
        or not model.strip()
    ):
        raise PaidStepStopped("input_changed")
    unit = (
        context.unit_key
        if request.unit_suffix is None
        else f"{context.unit_key}/{request.unit_suffix}"
    )
    fingerprint = _digest(
        {
            "endpoint": request.url,
            "body": request.body,
            "skill": request.skill,
            "instruction_version": request.instruction_version,
            "schema_version": context.schema_version,
        }
    )
    store = context.store
    if _domain_step.get() or context.stage == "monitor":
        execution = job_queue.current_execution.get()
        if (
            execution is None
            or execution.id != context.operation_id
            or execution.token != context.token
        ):
            raise LeaseLost
        with session_factory()() as db:
            _fence(db, execution)
            changed = db.scalar(
                select(PaidStep.id)
                .where(
                    PaidStep.operation_id == execution.id,
                    PaidStep.stage == context.stage,
                    PaidStep.unit_key == unit,
                    PaidStep.input_digest != fingerprint,
                )
                .limit(1)
            )
            if changed is not None:
                raise PaidStepStopped("input_changed")
    try:
        step_id = store.prepare(
            context.operation_id,
            context.token,
            context.stage,
            unit,
            fingerprint,
            model,
            provider,
            endpoint=endpoint.path,
            instruction_version=request.instruction_version,
            schema_version=context.schema_version,
        )
        reservation = store.reserve(step_id, context.token)
    except LeaseLost:
        raise PaidStepStopped("lost_lease") from None
    except (SQLAlchemyError, TypeError):
        # A legacy, unreachable or ambiguous store cannot authorize a physical POST.
        raise PaidStepStopped("operation_failed") from None
    if reservation["status"] == "reused":
        return _reuse(context, step_id, fingerprint, decode)
    if reservation["status"] == "lost_lease":
        raise PaidStepStopped("lost_lease")
    if reservation["status"] == "blocked":
        stored = store.load(step_id)
        state = stored["state"] if stored is not None else None
        reason = (
            "payment_outcome_unknown"
            if state in ("possibly_sent", "unknown")
            else "operation_failed"
        )
        if reason == "operation_failed":
            code = reservation.get("reason_code")
            if isinstance(code, str) and code in {
                "ai_budget_exhausted",
                "ai_budget_uncertain",
                "ai_budget_not_configured",
            }:
                reason = code
        raise PaidStepStopped(reason)

    attempt_id = reservation["attempt_id"]
    client_request_id = reservation["client_request_id"]
    if reservation["status"] != "reserved" or attempt_id is None or client_request_id is None:
        raise PaidStepStopped("operation_failed")
    started = time.perf_counter()
    evidence: dict[str, Any] = {
        "provider": provider,
        "endpoint": endpoint.path,
        "requested_model": model,
        "instruction_version": request.instruction_version,
        "schema_version": context.schema_version,
    }
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0),
        follow_redirects=False,
        trust_env=False,
        timeout=request.timeout,
    ) as client:
        prepared = client.build_request(
            "POST",
            request.url,
            json=request.body,
            headers={
                "Authorization": f"Bearer {request.key}",
                "X-Client-Request-Id": str(client_request_id),
            },
        )
        try:
            allowed = store.confirm_send(
                context.operation_id, context.token, attempt_id, client_request_id
            )
        except LeaseLost:
            raise PaidStepStopped("lost_lease") from None
        except SQLAlchemyError:
            raise PaidStepStopped("operation_failed") from None
        if allowed is not True:
            # A lost confirmation can hide a committed permit. Leave recovery to the ledger.
            raise PaidStepStopped("lost_lease")
        try:
            response = client.send(prepared)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            evidence.update(
                error_code="connection_not_established",
                safe_to_retry=True,
            )
            _receipt(context, attempt_id, "confirmed_error", evidence, request, started)
            raise PaidStepStopped("connection_not_established", retryable=True) from None
        except httpx.RequestError:
            _unknown(context, attempt_id, "provider_response_lost")

    request_id = _identifier(
        response.headers.get("x-request-id") or response.headers.get("request-id")
    )
    reason = "provider_response_unclear"
    try:
        payload = response.json()
    except ValueError:
        payload = None
        body = "invalid_json" if response.content else "empty"
    else:
        body = "json_object" if isinstance(payload, dict) else "json_non_object"
    if request_id is None and isinstance(payload, dict):
        request_id = _identifier(payload.get("request_id"))
    if not isinstance(payload, dict):
        payload = {}
        unclear_body = True
    else:
        unclear_body = False
    usage_evidence = _usage(payload, response)
    usage = payload.get("usage")
    if isinstance(usage, dict):
        # Financial evidence is separate from the result. Invalid billing data,
        # including non-finite values, must not prevent storing a usable result.
        if "amount" not in usage_evidence:
            usage.pop("cost_rub", None)
        usage.pop("cost", None)  # No confirmed currency on this field.
    evidence.update(
        provider_request_id=request_id,
        provider_result_id=_identifier(payload.get("id")),
        actual_model=_identifier(payload.get("model")),
        responded_at=datetime.now(UTC).isoformat(),
        **usage_evidence,
    )
    if unclear_body or (
        response.status_code != 200
        and not (
            response.status_code in (400, 401, 403, 404, 405, 413, 415, 422)
            and isinstance(payload.get("error"), dict)
        )
    ):
        store.mark_unknown(attempt_id, reason)
        request_id = _correlation_id(response)
        evidence["provider_request_id"] = request_id
        evidence["provider_result_id"] = None
        if evidence.get("actual_model") != model:
            evidence["actual_model"] = None
        diagnostic = _unclear_trace(response, payload, body, request_id)
        if "amount" in evidence:
            _receipt(
                context,
                attempt_id,
                "financial_only",
                evidence,
                request,
                started,
                trace_error=diagnostic,
            )
        else:
            _trace(context, attempt_id, "error", evidence, request, started, trace_error=diagnostic)
        raise PaidStepStopped("payment_outcome_unknown")
    if response.status_code != 200:
        evidence.update(error_code="provider_rejected", safe_to_retry=False)
        _receipt(context, attempt_id, "confirmed_error", evidence, request, started)
        raise PaidStepStopped("provider_rejected")
    if endpoint.path.endswith("/chat/completions"):
        finish_reason = _finish_reason(payload)
        if finish_reason is not None:
            evidence["finish_reason"] = finish_reason
    try:
        result = decode(payload)
        if not matches_requested_model(model, evidence["actual_model"], provider, endpoint.path):
            raise PaidStepStopped("model_mismatch")
    except PaidStepStopped as exc:
        evidence.update(error_code=exc.reason_code, safe_to_retry=False)
        if exc.reason_code == "invalid_result":
            issue = getattr(exc, "result_issue", None)
            if isinstance(issue, str) and issue in RESULT_ISSUES:
                evidence["result_issue"] = issue
                if (
                    issue == "schema_violation"
                    and evidence.get("finish_reason") != "length"
                    and request.skill == "persona-profile"
                    and is_profile_v2_step(context.stage, context.schema_version)
                ):
                    issues = validate_profile_issues(getattr(exc, "validation_issues", None))
                    if issues is not None:
                        evidence["validation_issues"] = issues
        _receipt(context, attempt_id, "confirmed_error", evidence, request, started)
        raise
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        evidence.update(error_code="invalid_result", safe_to_retry=False)
        _receipt(context, attempt_id, "confirmed_error", evidence, request, started)
        raise PaidStepStopped("invalid_result") from None
    evidence.update(context.results.store_result(attempt_id, payload))
    _receipt(context, attempt_id, "confirmed_result", evidence, request, started)
    # The store must fence reuse too. A late receipt can account for spend, but does not grant ownership.
    if store.reserve(step_id, context.token, reuse_only=True)["status"] != "reused":
        raise PaidStepStopped("lost_lease")
    return result
