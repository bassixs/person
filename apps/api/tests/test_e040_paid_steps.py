"""E040-30A: deterministic contract tests with a ledger and a separate HTTP counter."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from multiprocessing import get_context
from multiprocessing.managers import BaseManager
from threading import Event, Lock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.ai import client, decisions, embeddings
from app.ai.paid_steps import (
    PaidRequest,
    PaidStepContext,
    PaidStepStopped,
    execute_paid_step,
    paid_step_scope,
    validate_profile_issues,
)
from app.ai.validator import ValidationOut
from app.config import get_settings
from app.db import session_factory
from app.job_queue import LeaseLost
from app.models import AiRun


class Crash(BaseException):
    pass


class Ledger:
    """Shared store across executions. Reserve commits before returning the send right."""

    def __init__(self):
        self.token = uuid4()
        self.steps = {}
        self.rows = {}
        self.attempts = {}
        self.receipts = []
        self.unknown_reasons = []
        self.artifacts = {}
        self.lock = Lock()
        self.break_reserve = False
        self.break_receipt = False
        self.expired = False
        self.confirmations = []
        self.reservation_tokens = {}
        self.consumed = set()
        self.request_meta = {}
        self.confirm_fault = None

    def prepare(
        self,
        operation_id,
        token,
        stage,
        unit_key,
        input_digest,
        requested_model,
        provider,
        **request_meta,
    ):
        key = (operation_id, stage, unit_key, input_digest)
        with self.lock:
            if token != self.token:
                raise LeaseLost
            if key not in self.steps:
                self.steps[key] = uuid4()
                self.rows[self.steps[key]] = {
                    "state": "prepared",
                    "result_ref": None,
                    "input_digest": input_digest,
                    "actual_model": None,
                    "attempt_count": 0,
                }
            step_id = self.steps[key]
            self.request_meta[step_id] = request_meta
            return step_id

    def load(self, step_id):
        with self.lock:
            return dict(self.rows[step_id])

    def reserve(self, step_id, token, *, reuse_only=False):
        with self.lock:
            if token != self.token:
                return {"status": "lost_lease", "attempt_id": None, "client_request_id": None}
            row = self.rows[step_id]
            if row["state"] == "confirmed_result":
                return {"status": "reused", "attempt_id": None, "client_request_id": None}
            if reuse_only or row["state"] != "prepared" or row["attempt_count"] >= 3:
                return {"status": "blocked", "attempt_id": None, "client_request_id": None}
            row["state"] = "possibly_sent"
            row["attempt_count"] += 1
            attempt_id = uuid4()
            self.attempts[attempt_id] = step_id
            self.reservation_tokens[attempt_id] = token
            if self.break_reserve:
                raise Crash
            return {"status": "reserved", "attempt_id": attempt_id, "client_request_id": attempt_id}

    def confirm_send(self, operation_id, token, attempt_id, client_request_id):
        with self.lock:
            self.confirmations.append(attempt_id)
            if self.confirm_fault == "store_unavailable":
                raise OperationalError(None, None, OSError("synthetic"))
            if token != self.token or self.expired or attempt_id in self.consumed:
                return False
            if self.reservation_tokens[attempt_id] != token or client_request_id != attempt_id:
                return False
            step_id = self.attempts[attempt_id]
            if self.rows[step_id]["state"] != "possibly_sent":
                return False
            if not any(
                key[0] == operation_id and value == step_id for key, value in self.steps.items()
            ):
                return False
            self.consumed.add(attempt_id)
            if self.confirm_fault == "commit_unknown":
                return False
            return True

    def record_receipt(self, attempt_id, outcome, evidence):
        with self.lock:
            if self.break_receipt:
                raise Crash
            row = self.rows[self.attempts[attempt_id]]
            self.receipts.append((attempt_id, outcome, evidence))
            if row["state"] != "unknown":
                row.update(
                    state="prepared" if evidence.get("safe_to_retry") else outcome,
                    result_ref=evidence.get("result_ref"),
                    actual_model=evidence.get("actual_model"),
                )
            return "recorded"

    def mark_unknown(self, attempt_id, reason):
        with self.lock:
            self.rows[self.attempts[attempt_id]]["state"] = "unknown"
            self.unknown_reasons.append(reason)
            return "recorded"

    def current_token(self):
        return self.token

    def recover(self):
        with self.lock:
            self.token = uuid4()
            for row in self.rows.values():
                if row["state"] == "possibly_sent":
                    row["state"] = "unknown"

    def store_result(self, attempt_id, payload):
        ref = f"pg:{attempt_id}"
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        self.artifacts[ref] = (digest, payload)
        return {"result_ref": ref, "result_hash": digest}

    def read_result(self, result_ref):
        digest, data = self.artifacts[result_ref]
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(encoded.encode()).hexdigest() == digest
        return data


@pytest.fixture
def bench(monkeypatch):
    settings = get_settings()
    for key, value in {
        "llm_base_url": "https://synthetic.invalid/v1",
        "llm_api_key": SecretStr("fixture-only"),
        "llm_model": "main",
        "llm_model_final": "final",
        "decisions_model": "decider",
        "embedding_model": "vectors",
        "embedding_dimensions": 2,
    }.items():
        monkeypatch.setattr(settings, key, value)
    ledger = Ledger()
    return ledger, PaidStepContext(uuid4(), ledger.token, "validation", "final", ledger, ledger)


def register_transport(monkeypatch, send):
    def make_transport(*, retries):
        assert retries == 0
        return httpx.MockTransport(send)

    monkeypatch.setattr(httpx, "HTTPTransport", make_transport)


def check(context):
    with paid_step_scope(context):
        return client.run_skill(
            client.SkillCall(
                "persona-validator",
                "1.0",
                "Синтетический вход",
                "Паспорт",
                None,
                "persona",
                "fixture",
                model="final",
                require_model_match=True,
            ),
            ValidationOut,
        )


def answer(text='{"issues":[]}', model="final", usage=None):
    return httpx.Response(
        200,
        headers={"x-request-id": "provider-request"},
        json={
            "id": "provider-result",
            "model": model,
            "choices": [{"message": {"content": text}}],
            "usage": usage,
        },
    )


@pytest.mark.parametrize(
    ("issue", "finish", "expected"),
    [
        ("invalid_format", "content_filter", "content_filter"),
        ("invalid_json", "stop", "stop"),
        ("schema_violation", "tool_calls", "tool_calls"),
        ("length_limit", "length", "length"),
        (None, "function_call", "function_call"),
        ("private-data", "private-data", "other"),
        ([], {}, None),
        ("", "", None),
    ],
)
def test_safe_result_diagnostics(bench, monkeypatch, issue, finish, expected):
    ledger, context = bench
    calls = []

    def send(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": "final",
                "choices": [{"finish_reason": finish}, {"finish_reason": "length"}],
                "usage": {"cost_rub": 0.25},
            },
        )

    def decode(payload):
        class Rejected(PaidStepStopped):
            result_issue = issue

        error = PaidStepStopped if issue is None else Rejected
        raise error("invalid_result")

    register_transport(monkeypatch, send)
    request = PaidRequest(
        "https://synthetic.invalid/v1/chat/completions",
        "key",
        {"model": "final"},
        5,
        "fixture",
        "1",
    )
    with pytest.raises(PaidStepStopped, match="^invalid_result$"):
        execute_paid_step(context, request, decode)
    with pytest.raises(PaidStepStopped):
        execute_paid_step(context, request, decode)
    assert len(calls) == len(ledger.receipts) == 1 and not ledger.artifacts
    _, outcome, evidence = ledger.receipts[0]
    assert outcome == "confirmed_error" and evidence["safe_to_retry"] is False
    assert evidence["error_code"] == "invalid_result" and evidence["amount"] == "0.25"
    assert "private-data" not in repr(evidence)
    if expected is None:
        assert "finish_reason" not in evidence
    else:
        assert evidence["finish_reason"] == expected
    if issue and issue != "private-data":
        assert evidence["result_issue"] == issue
    else:
        assert "result_issue" not in evidence


@pytest.mark.parametrize("choices", [None, [], {}, [None], [42], [{}], "length"])
def test_malformed_choices_have_no_finish_reason(choices):
    from app.ai.paid_steps import _finish_reason

    assert _finish_reason({"choices": choices}) is None


PROFILE_ISSUES = [
    {"kind": "structure", "code": "integer_expected", "path": "traits.empathy.value"},
    {"kind": "domain", "code": "path_duplicate", "path": "questions[].paths"},
    {"kind": "domain", "code": "field_locked", "path": "sections.legend.fields.full_name"},
    {"kind": "structure", "code": "extra", "path": "portrait_fragments[]"},
    {"kind": "domain", "code": "section_extra", "path": "sections"},
]


def test_profile_issues_are_closed_and_detached():
    clean = validate_profile_issues(PROFILE_ISSUES)
    assert clean == PROFILE_ISSUES and clean[0] is not PROFILE_ISSUES[0]
    assert len(json.dumps(clean).encode()) <= 1536
    for path in (
        "$",
        "sections.family",
        "sections.family.fields",
        "traits",
        "traits.humor.paths[]",
        "sections.family.fields.close_people.value[]",
        "conflicts[].text",
        "sections.experience.narrative_hypothesis",
        "portrait_fragments[].kind",
    ):
        block = [dict(clean[0], path=path)]
        assert validate_profile_issues(block) == block
    for path in (
        "sections.family.fields.full_name",
        "traits.household",
        "questions[].kind",
        "sections.legend.fields.household.value",
        "traits.empathy.paths[0]",
        "portrait_fragments[0].text",
        "traits.empathy.value[]",
        "questions[].paths.secret",
        "sections.family.fields.household.value[]",
        "traits.empathy.value\n",
        "x" * 129,
    ):
        assert validate_profile_issues([dict(clean[0], path=path)]) is None


@pytest.mark.parametrize(
    ("block", "issue", "reason", "version", "accepted"),
    [
        (PROFILE_ISSUES, "schema_violation", "invalid_result", "3", True),
        (PROFILE_ISSUES, "schema_violation", "invalid_result", "2", False),
        (PROFILE_ISSUES, "schema_violation", "model_mismatch", "3", False),
        (PROFILE_ISSUES, "length_limit", "invalid_result", "3", False),
        (PROFILE_ISSUES, "invalid_json", "invalid_result", "3", False),
        (
            [PROFILE_ISSUES[0], dict(PROFILE_ISSUES[1], msg="private-marker")],
            "schema_violation",
            "invalid_result",
            "3",
            False,
        ),
        ([PROFILE_ISSUES[0]] * 2, "schema_violation", "invalid_result", "3", False),
        (
            PROFILE_ISSUES + [dict(PROFILE_ISSUES[0], path="$")],
            "schema_violation",
            "invalid_result",
            "3",
            False,
        ),
        ([], "schema_violation", "invalid_result", "3", False),
        ([{"input": "private-marker"}], "schema_violation", "invalid_result", "3", False),
    ],
)
def test_synthetic_profile_decoder_keeps_receipt(
    bench, monkeypatch, caplog, block, issue, reason, version, accepted
):
    ledger, context = bench
    context = replace(
        context,
        stage="persona-profile",
        unit_key="profile",
        schema_version=version + "." + "a" * 64,
    )
    calls = []

    def send(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": "final",
                "usage": {"cost_rub": 0.25},
                "choices": [
                    {
                        "finish_reason": "length" if issue == "length_limit" else "stop",
                        "message": {"content": "private-marker"},
                    }
                ],
            },
        )

    def decode(payload):
        class Rejected(PaidStepStopped):
            result_issue = issue
            validation_issues = block

        raise Rejected(reason)

    register_transport(monkeypatch, send)
    request = PaidRequest(
        "https://synthetic.invalid/v1/chat/completions",
        "key",
        {"model": "final"},
        5,
        "persona-profile",
        "r2",
    )
    with pytest.raises(PaidStepStopped, match=reason):
        execute_paid_step(context, request, decode)
    with pytest.raises(PaidStepStopped):
        execute_paid_step(context, request, decode)
    assert len(calls) == len(ledger.receipts) == 1 and not ledger.artifacts
    attempt, outcome, evidence = ledger.receipts[0]
    assert outcome == "confirmed_error" and evidence["safe_to_retry"] is False
    assert evidence["amount"] == "0.25" and evidence["error_code"] == reason
    assert evidence.get("result_issue") == (issue if reason == "invalid_result" else None)
    if accepted:
        assert evidence["validation_issues"] == PROFILE_ISSUES
    else:
        assert "validation_issues" not in evidence
    assert "private-marker" not in repr(evidence) + caplog.text
    with session_factory()() as db:
        trace = db.get(AiRun, attempt)
        assert trace.error == reason and trace.cost_rub == 0.25


def test_reuse_and_provider_receipt(bench, monkeypatch):
    ledger, context = bench
    requests = []

    def send(request):
        requests.append(request)
        assert next(iter(ledger.rows.values()))["state"] == "possibly_sent"
        payload = answer(usage={"cost_rub": 0, "prompt_tokens": 7}).json()
        payload["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, headers={"x-request-id": "provider-request"}, json=payload)

    register_transport(monkeypatch, send)
    assert check(context)[1] == "final"
    assert check(context)[1] == "final"
    assert len(requests) == len(ledger.receipts) == 1
    attempt, outcome, evidence = ledger.receipts[0]
    assert requests[0].headers["x-client-request-id"] == str(attempt)
    assert outcome == "confirmed_result"
    assert evidence["provider_request_id"] == "provider-request"
    assert evidence["provider_result_id"] == "provider-result"
    assert evidence["actual_model"] == evidence["requested_model"] == "final"
    assert evidence["amount"] == "0" and evidence["currency"] == "RUB"
    assert evidence["prompt_tokens"] == 7 and evidence["result_hash"]
    assert evidence["finish_reason"] == "length" and "result_issue" not in evidence
    assert "fixture-only" not in repr(evidence) and "Паспорт" not in repr(evidence)
    with session_factory()() as db:
        trace = db.get(AiRun, attempt)
        assert trace is not None and trace.cost_rub == 0 and trace.entity_id == "fixture"
        assert trace.model == "final" and evidence["ai_run_id"] == str(attempt)


@pytest.mark.parametrize(
    "failure, expected", [("lost", 1), ("after_send", 1), ("before_send", 0), ("before_commit", 1)]
)
def test_unknown_never_resends(bench, monkeypatch, failure, expected):
    ledger, context = bench
    count = 0

    def send(request):
        nonlocal count
        count += 1
        if failure == "lost":
            raise httpx.ReadTimeout("dropped response")
        if failure == "after_send":
            raise Crash
        return answer()

    register_transport(monkeypatch, send)
    ledger.break_reserve = failure == "before_send"
    ledger.break_receipt = failure == "before_commit"
    with pytest.raises(PaidStepStopped if failure == "lost" else Crash):
        check(context)
    assert count == expected
    for _ in range(4):
        ledger.recover()
        with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
            check(replace(context, token=ledger.token))
        assert count == expected
    assert not ledger.receipts


def test_concurrent_delivery_and_late_receipt(bench, monkeypatch):
    ledger, context = bench
    entered, release = Event(), Event()
    count = 0

    def send(request):
        nonlocal count
        count += 1
        entered.set()
        assert release.wait(5)
        return answer(usage={"cost_rub": 1.25})

    register_transport(monkeypatch, send)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(check, context)
        try:
            assert entered.wait(5)
            with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                check(context)
            ledger.recover()
            with pytest.raises(PaidStepStopped, match="lost_lease"):
                check(context)
            assert count == 1
        finally:
            release.set()
        with pytest.raises(PaidStepStopped, match="lost_lease"):
            pending.result(timeout=5)
    assert len(ledger.receipts) == count == 1
    assert ledger.receipts[0][2]["amount"] == "1.25"
    with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
        check(replace(context, token=ledger.token))
    assert count == 1


@pytest.mark.parametrize(
    "outcome, code",
    [
        ("invalid_json", "invalid_result"),
        ("critical_bad_path", "invalid_result"),
        ("wrong_model", "model_mismatch"),
        ("missing_model", "model_mismatch"),
        ("403", "provider_rejected"),
        ("503", "payment_outcome_unknown"),
        ("307", "payment_outcome_unknown"),
    ],
)
def test_nested_chat_retries_do_not_send(bench, monkeypatch, outcome, code):
    ledger, context = bench
    count = 0

    def send(request):
        nonlocal count
        count += 1
        if outcome.isdigit():
            return httpx.Response(
                int(outcome),
                json={"error": {}},
                headers={
                    "location": "https://synthetic.invalid/elsewhere",
                    "x-request-id": "chat-0000000000000000000001",
                },
            )
        if outcome == "wrong_model":
            return answer(model="other", usage={"cost_rub": 2})
        if outcome == "missing_model":
            return answer(model=None)
        if outcome == "critical_bad_path":
            return answer(
                json.dumps(
                    {
                        "issues": [
                            {
                                "severity": "critical",
                                "kind": "contradiction",
                                "title": "Synthetic",
                                "explanation": "Synthetic",
                                "field_paths": ["unknown.field"],
                            }
                        ]
                    }
                )
            )
        return answer(text="invalid json")

    register_transport(monkeypatch, send)
    with pytest.raises(PaidStepStopped, match=code):
        check(context)
    with pytest.raises(PaidStepStopped):
        check(context)
    assert count == 1
    if code != "payment_outcome_unknown":
        _, status, evidence = ledger.receipts[0]
        assert status == "confirmed_error" and evidence["safe_to_retry"] is False
        assert evidence.get("amount") == ("2" if outcome == "wrong_model" else None)
    else:
        assert ledger.unknown_reasons == ["provider_response_unclear"]
        with session_factory()() as db:
            trace = db.scalar(select(AiRun).where(AiRun.id.in_(list(ledger.attempts))))
            assert (
                trace
                and trace.error
                == f"provider_response_unclear http_status={outcome} body_kind=json_object "
                "content_type=json body_bytes=12 error_code=missing error_type=missing "
                "(provider_request_id=chat-0000000000000000000001)"
            )
            assert trace.cost_rub is None


def test_safe_connect_errors_spend_at_most_three_reservations(bench, monkeypatch):
    ledger, context = bench
    connects = 0

    def send(request):
        nonlocal connects
        connects += 1
        raise httpx.ConnectTimeout("unreachable before sending data")

    register_transport(monkeypatch, send)
    for _ in range(3):
        with pytest.raises(PaidStepStopped) as caught:
            check(context)
        assert caught.value.retryable
    with pytest.raises(PaidStepStopped) as caught:
        check(context)
    assert not caught.value.retryable
    assert connects == len(ledger.receipts) == 3
    assert all(evidence.get("amount") is None for _, _, evidence in ledger.receipts)


def test_decisions_empty_stops_instead_of_fallback(bench, monkeypatch):
    ledger, context = bench
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json={"answers": {}, "usage": {"cost_rub": 0.2}})

    register_transport(monkeypatch, send)
    with paid_step_scope(replace(context, stage="decisions", unit_key="case-a")):
        with pytest.raises(PaidStepStopped, match="invalid_result"):
            decisions.decide(
                "judge",
                {},
                {"a": {"type": "noul"}},
                actor_id=None,
                entity_type="persona",
                entity_id="fixture",
            )
    assert len(requests) == 1
    assert ledger.receipts[0][2]["amount"] == "0.2"


def test_embeddings_stop_at_unknown_batch_after_reusing_first(bench, monkeypatch):
    ledger, context = bench
    requests = []
    monkeypatch.setattr(embeddings, "BATCH", 1)

    def send(request):
        requests.append(request)
        if len(requests) == 2:
            return httpx.Response(429, json={"error": {}})
        return httpx.Response(
            200, json={"model": "vectors", "data": [{"index": 0, "embedding": [1.0, 0.0]}]}
        )

    register_transport(monkeypatch, send)
    for _ in range(2):
        with paid_step_scope(replace(context, stage="index", unit_key="document")):
            with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                embeddings.embed(["one", "two", "three"])
    assert [json.loads(r.content)["input"] for r in requests] == [["one"], ["two"]]
    assert len(ledger.receipts) == 1


class LedgerManager(BaseManager):
    pass


LedgerManager.register("ledger", Ledger)


def _crashing_worker(context, counter):
    def send(request):
        with counter.get_lock():
            counter.value += 1
        os._exit(73)

    httpx.HTTPTransport = lambda *, retries: httpx.MockTransport(send)
    execute_paid_step(
        context,
        PaidRequest(
            "https://synthetic.invalid/v1/chat/completions",
            "fixture",
            {"model": "final"},
            5,
            "validator",
            "1",
        ),
        lambda payload: payload,
    )


def test_process_exit_after_send_and_repeated_delivery(monkeypatch):
    mp = get_context("spawn")
    counter = mp.Value("i", 0)
    with LedgerManager(ctx=mp) as manager:
        ledger = manager.ledger()
        context = PaidStepContext(
            uuid4(),
            ledger.current_token(),
            "validation",
            "final",
            ledger,
            ledger,
        )
        worker = mp.Process(target=_crashing_worker, args=(context, counter))
        worker.start()
        try:
            worker.join(20)
            assert worker.exitcode == 73
            assert counter.value == 1

            def unexpected(request):
                with counter.get_lock():
                    counter.value += 1
                raise AssertionError("delivery sent again")

            register_transport(monkeypatch, unexpected)
            request = PaidRequest(
                "https://synthetic.invalid/v1/chat/completions",
                "fixture",
                {"model": "final"},
                5,
                "validator",
                "1",
            )
            for _ in range(3):
                ledger.recover()
                with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                    execute_paid_step(
                        replace(context, token=ledger.current_token()),
                        request,
                        lambda payload: payload,
                    )
            assert counter.value == 1
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)


def invoke_adapter(adapter, context):
    if adapter == "llm":
        return check(context)
    with paid_step_scope(context):
        if adapter == "decisions":
            return decisions.decide(
                "signal",
                {},
                {"a": {"type": "noul"}},
                actor_id=None,
                entity_type="persona",
                entity_id="fixture",
            )
        return embeddings.embed(["synthetic"])


def provider_reply(adapter):
    if adapter == "llm":
        return answer(usage={"cost_rub": 1.25})
    payload = (
        {"model": "decider", "answers": {"a": {"noul": 0.1}}}
        if adapter == "decisions"
        else {"model": "vectors", "data": [{"index": 0, "embedding": [1.0, 0.0]}]}
    )
    return httpx.Response(200, json={**payload, "usage": {"cost_rub": 1.25}})


@pytest.mark.parametrize("adapter", ["llm", "decisions", "embeddings"])
@pytest.mark.parametrize(
    "fault, reason",
    [
        ("client_expiry", "lost_lease"),
        ("build_token_lost", "lost_lease"),
        ("store_unavailable", "operation_failed"),
        ("commit_unknown", "lost_lease"),
    ],
)
def test_h01_rejected_at_last_gate(bench, monkeypatch, adapter, fault, reason):
    ledger, context = bench
    calls = []
    built = []
    build = httpx.Client.build_request

    def send(request):
        calls.append(request)
        return provider_reply(adapter)

    def transport(*, retries):
        assert retries == 0
        if fault == "client_expiry":
            ledger.expired = True
        return httpx.MockTransport(send)

    def build_request(self, *args, **kwargs):
        result = build(self, *args, **kwargs)
        if fault == "build_token_lost":
            ledger.token = uuid4()
        built.append(result)
        return result

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    monkeypatch.setattr(httpx.Client, "build_request", build_request)
    ledger.confirm_fault = fault
    with pytest.raises(PaidStepStopped, match=reason) as stopped:
        invoke_adapter(adapter, context)
    assert not stopped.value.retryable
    assert len(calls) == 0
    assert len(built) == len(ledger.confirmations) == 1
    assert built[0].headers["x-client-request-id"] == str(ledger.confirmations[0])
    assert built[0].read()
    assert not ledger.receipts
    assert next(iter(ledger.rows.values()))["state"] == "possibly_sent"
    assert bool(ledger.consumed) == (fault == "commit_unknown")
    assert next(iter(ledger.request_meta.values())) == {
        "endpoint": built[0].url.path,
        "instruction_version": "1.0",
        "schema_version": "1",
    }
    ledger.recover()
    with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
        invoke_adapter(adapter, replace(context, token=ledger.token))
    assert len(calls) == 0


@pytest.mark.parametrize("adapter", ["llm", "decisions", "embeddings"])
@pytest.mark.parametrize("outcome", ["success", "late_receipt", "lost_response", "post_check_gap"])
def test_h01_one_dispatch_and_recovery(bench, monkeypatch, adapter, outcome):
    ledger, context = bench
    calls = []
    send_prepared = httpx.Client.send

    def send(client, request, **kwargs):
        if outcome == "post_check_gap":
            # Model suspension after the DB committed, before the first transport action.
            assert len(ledger.consumed) == 1
            ledger.recover()
        return send_prepared(client, request, **kwargs)

    def provider(request):
        calls.append(request)
        assert str(ledger.confirmations[0]) == request.headers["x-client-request-id"]
        assert len(ledger.confirmations) == len(ledger.consumed) == 1
        if outcome == "late_receipt":
            ledger.recover()
        if outcome in ("lost_response", "post_check_gap"):
            raise httpx.ReadTimeout("synthetic")
        return provider_reply(adapter)

    register_transport(monkeypatch, provider)
    monkeypatch.setattr(httpx.Client, "send", send)
    if outcome == "success":
        invoke_adapter(adapter, context)
        invoke_adapter(adapter, context)
        assert len(ledger.receipts) == 1
    else:
        reason = "lost_lease" if outcome == "late_receipt" else "payment_outcome_unknown"
        with pytest.raises(PaidStepStopped, match=reason):
            invoke_adapter(adapter, context)
        ledger.recover()
        for _ in range(3):
            with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                invoke_adapter(adapter, replace(context, token=ledger.token))
        if outcome == "late_receipt":
            _, state, evidence = ledger.receipts[0]
            assert state == "confirmed_result" and evidence["amount"] == "1.25"
        else:
            assert not ledger.receipts
    assert len(calls) == 1


@pytest.mark.parametrize("adapter", ["llm", "decisions", "embeddings"])
def test_h01_concurrent_delivery(bench, monkeypatch, adapter):
    ledger, context = bench
    entered, release = Event(), Event()
    calls = []

    def provider(request):
        calls.append(request)
        assert len(ledger.consumed) == 1
        entered.set()
        assert release.wait(10)
        return provider_reply(adapter)

    register_transport(monkeypatch, provider)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(invoke_adapter, adapter, context)
        try:
            assert entered.wait(10)
            with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                invoke_adapter(adapter, context)
        finally:
            release.set()
        first.result(timeout=10)
    assert len(calls) == len(ledger.confirmations) == len(ledger.receipts) == 1


@pytest.mark.parametrize(
    ("host", "actual", "allowed"),
    [
        ("api.aitunnel.ru", "pplx-decider-v1.2-20261016", True),
        ("api.aitunnel.ru", "pplx-decider-v1.2-20261017", False),
        ("synthetic.invalid", "pplx-decider-v1.2-20261016", False),
    ],
)
def test_pinned_decisions_response_identity(bench, monkeypatch, host, actual, allowed):
    ledger, context = bench
    alias = "pplx-decider-v1.2"
    monkeypatch.setattr(get_settings(), "llm_base_url", f"https://{host}/v1")
    monkeypatch.setattr(get_settings(), "decisions_model", alias)
    sends = []

    def send(request):
        sends.append(request)
        assert json.loads(request.content)["model"] == alias
        return httpx.Response(
            200,
            json={"model": actual, "answers": {"q": {"noul": 1}}, "usage": {"cost_rub": 0.01}},
        )

    register_transport(monkeypatch, send)

    def call():
        with paid_step_scope(replace(context, stage="decisions")):
            return decisions.decide(
                "judge",
                {},
                {"q": {"type": "noul"}},
                actor_id=None,
                entity_type="persona",
                entity_id="fixture",
            )

    if allowed:
        assert call()[1] == call()[1] == actual
    else:
        with pytest.raises(PaidStepStopped, match="model_mismatch"):
            call()
    assert len(sends) == 1
    evidence = ledger.receipts[0][2]
    assert (evidence["requested_model"], evidence["actual_model"]) == (alias, actual)


@pytest.mark.parametrize(
    "status,body,media,expected,amount",
    [
        (
            502,
            b"<html>SECRET",
            "text/html; x=SECRET",
            "body_kind=invalid_json content_type=html",
            None,
        ),
        (200, b"null", "application/json", "body_kind=json_non_object", None),
        (204, b"", "application/SECRET", "body_kind=empty content_type=other", None),
        (
            429,
            b'{"error":{"code":429,"type":"rate_limit_error","message":"SECRET"}}',
            "application/json",
            "error_code=429 error_type=rate_limit_error",
            None,
        ),
        (
            503,
            b'{"model":"SECRET","id":"chat-SECRET0000000000000000","request_id":"req_SECRETtoken","error":{"code":["SECRET"],"type":"SECRET"},"usage":{"cost_rub":0.12}}',
            "application/json",
            "error_code=other error_type=other",
            "0.12",
        ),
    ],
)
def test_unclear_http_trace_without_request_id(
    bench, monkeypatch, status, body, media, expected, amount
):
    ledger, context = bench
    sent = []

    def send(request):
        sent.append(request.method)
        return httpx.Response(
            status,
            content=body,
            headers={"content-type": media, "x-request-id": "req_sk-SECRET-unsafe"},
        )

    register_transport(monkeypatch, send)
    with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
        check(context)
    with pytest.raises(PaidStepStopped):
        check(context)
    assert sent == ["POST"]
    assert ledger.unknown_reasons == ["provider_response_unclear"]
    with session_factory()() as db:
        trace = db.scalar(select(AiRun).where(AiRun.id.in_(list(ledger.attempts))))
        assert trace and trace.error and expected in trace.error
        assert f"http_status={status}" in trace.error and "SECRET" not in trace.error
        assert trace.cost_rub == (float(amount) if amount else None)
    if amount is None:
        assert not ledger.receipts
    else:
        ((attempt, outcome, evidence),) = ledger.receipts
        assert outcome == "financial_only" and evidence["amount"] == amount
        assert "http_status" not in str(evidence) and "SECRET" not in str(evidence)


def test_unclear_correlation_header_only():
    from app.ai.paid_steps import _correlation_id

    valid = "chat-035F194XEgO4GZl7oWGhsk"
    assert _correlation_id(httpx.Response(502, headers={"x-request-id": valid})) == valid
    assert _correlation_id(httpx.Response(502, json={"request_id": valid})) is None
    for bad in ("req_PRIVATEtoken", "req_sk-SECRET-unsafe", "sk-SECRET-unsafe", "chat-SECRET"):
        assert _correlation_id(httpx.Response(502, headers={"request-id": bad})) is None
