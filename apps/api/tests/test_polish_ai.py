"""POLISH-30 regressions without an external provider."""

import gzip
import io
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from threading import Event
from uuid import uuid4

import httpcore
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError

from app import queue_store
from app.ai import decisions, embeddings, paid_steps
from app.ai.client import SkillCall, run_skill
from app.ai.interviewer import RoundOut
from app.ai.paid_steps import PaidStepStopped
from app.ai.persona_profile import _schema
from app.ai.pricing import VerifiedTariff, upper_price
from app.ai.skill_registry import OutputSchema
from app.config import get_settings
from app.errors import ApiError
from app.knowledge import extract, fetch
from app.services import field_suggestions
from tests import test_interviews_proposals as interview_tests
from tests.test_field_suggestions import OPTIONS, ask
from tests.test_interviews_proposals import PROCESS, ROUND1, _draft, _persona


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Анна работала библиотекарем.", "source"),
        ("Анна не работала библиотекарем.", "unknown"),
        ("По слухам, Анна работала библиотекарем.", "hypothesis"),
        ("Анна работала библиотекарем. Это лишь слух.", "hypothesis"),
        ("Анна работала библиотекарем. В другой записи: не работала библиотекарем.", "unknown"),
        ("Она работала библиотекарем. Дата переезда неизвестна.", "source"),
        ("Она работала библиотекарем.", "unknown"),
    ],
)
def test_profile_preserves_evidence_strength(source, expected):
    value = "библиотекарем" if expected != "unknown" or "не работала" in source else "библио"
    result = _schema(("legend",), source, OutputSchema()).model_validate(
        {
            "sections": {
                "legend": {
                    "fields": {
                        "occupation": {"kind": "source", "value": value, "quote": value},
                    }
                }
            },
            "conflicts": [],
            "questions": [],
        }
    )
    field = result.sections["legend"].fields["occupation"]
    assert field.kind == expected
    assert (field.quote is not None) == (expected == "source")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [None],
        [{"index": -1, "embedding": [1, 0]}],
        [{"index": True, "embedding": [1, 0]}],
        [{"index": 0, "embedding": [0, 0]}],
        [{"index": 0, "embedding": [1]}],
        [{"index": 0, "embedding": [float("inf"), 0]}],
        [{"index": 0, "embedding": [float("nan"), 0]}],
        [{"index": 0, "embedding": [10**400, 0]}],
        [{"index": 0, "embedding": [True, 1]}],
    ],
)
def test_embeddings_invalid_provider_data(rows):
    with pytest.raises(PaidStepStopped, match="invalid_result"):
        embeddings._paid_vectors({"data": rows}, 1, 2)


def test_embeddings_finite_normalization_and_duplicate_index():
    vecs = [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1e300, 1e300]}]
    assert embeddings._paid_vectors({"data": vecs}, 2, 2)[0] == pytest.approx(
        [0.7071, 0.7071], abs=1e-4
    )
    vecs[0]["index"] = 0
    with pytest.raises(PaidStepStopped, match="invalid_result"):
        embeddings._paid_vectors({"data": vecs}, 2, 2)


def test_malformed_embedding_keeps_lexical_hits(client_for):
    api = client_for("polish-search@example.invalid", ["editor"])
    material = api.post("/api/v1/knowledge/texts", json={"title": "Сводка", "text": "Ремонт моста"})
    assert material.status_code == 201
    embeddings.set_embedder_override(lambda _: [[1.0, float("nan")]])
    try:
        result = api.get("/api/v1/knowledge/search", params={"q": "мост"}).json()
    finally:
        embeddings.set_embedder_override(None)
    assert result["semantic"] is False
    assert result["hits"][0]["item"]["id"] == material.json()["id"]


def test_direct_provider_calls_have_no_transport_without_paid_context(monkeypatch):
    cfg = get_settings()
    for name, value in {
        "llm_base_url": "https://synthetic.invalid/v1",
        "llm_api_key": SecretStr("fake"),
        "llm_model": "simulation",
        "decisions_model": "decision",
        "embedding_model": "vector",
    }.items():
        monkeypatch.setattr(cfg, name, value)
    sent = []

    def send(request):
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(send))
    with pytest.raises(ApiError, match="финансового допуска"):
        run_skill(SkillCall("test", "1", "test", "test", None, "test", "test"), RoundOut)
    with pytest.raises(ApiError, match="допуска"):
        embeddings.embed(["запрос"])
    with pytest.raises(decisions.DecisionsUnavailable, match="финансового допуска"):
        decisions.decide("test", {}, {}, actor_id=None, entity_type="test", entity_id="test")
    assert len(sent) == 0


llm = interview_tests.llm


@pytest.mark.usefixtures("legacy_queue_inline")
def test_interview_concurrent_start_and_round_and_invalid_answers(client_for, llm):
    api = client_for("polish-interview@example.invalid", ["editor"])
    peer = client_for("polish-peer@example.invalid", ["editor"])
    persona = _persona(api)
    fake = llm(ROUND1, PROCESS)
    url = f"/api/v1/personas/{persona['id']}/interviews"

    def both(f):
        gate, first = Event(), Event()

        def send(client):
            first.set()
            assert gate.wait(5)
            return f(client)

        with ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.submit(send, api), pool.submit(send, peer)
            assert first.wait(5)
            gate.set()
            return one.result(timeout=10), two.result(timeout=10)

    started = both(lambda client: client.post(url))
    assert [r.status_code for r in started] == [201, 201]
    a, b = [r.json() for r in started]
    assert a["id"] == b["id"] and len(fake.calls) == 1
    round_url = f"{url}/{a['id']}/rounds"
    answers = [
        {"question_id": q["id"], "kind": "answered", "text": "Ответ"} for q in a["questions"]
    ]
    for extra in (answers[0], {**answers[0], "question_id": str(uuid4())}):
        rejected = api.post(round_url, json={"answers": [*answers, extra], "finish": False})
        assert rejected.status_code == 422 and len(fake.calls) == 1
    processed = both(
        lambda client: client.post(round_url, json={"answers": answers, "finish": False})
    )
    assert sorted(response.status_code for response in processed) in ([200, 422], [200, 409])
    assert len(fake.calls) == 2


@pytest.mark.usefixtures("legacy_queue_inline")
def test_reading_matching_suggestions_has_no_generation(client_for, monkeypatch, llm):
    api = client_for("polish-suggestions@example.invalid", ["editor"])
    persona = _persona(api)
    version = _draft(api, persona["id"])
    provider = llm(OPTIONS)
    generate = field_suggestions.suggest

    with monkeypatch.context() as patch:
        patch.setattr(field_suggestions, "suggest", lambda *args: generate(*args, generate=False))
        assert ask(api, persona, version).json()["proposals"] == []
    created = ask(api, persona, version).json()["proposals"]
    assert created and len(provider.calls) == 1
    with monkeypatch.context() as patch:
        patch.setattr(field_suggestions, "suggest", lambda *args: generate(*args, generate=False))
        assert ask(api, persona, version).json()["proposals"] == created
    assert len(provider.calls) == 1


def test_archive_unpacked_limit_rejects_before_parser(monkeypatch):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as doc:
        doc.writestr("word/document.xml", b" " * 2048)
    monkeypatch.setattr(extract, "MAX_ARCHIVE_BYTES", 512)
    with pytest.raises(extract.UnsupportedFormat, match="распаковки"):
        extract.extract(buffer.getvalue(), "test.docx")


def test_fetch_deadline_and_wire_limit(monkeypatch):
    blocked, released = Event(), Event()

    def resolve(*_):
        blocked.set()
        released.wait(2)
        return ["8.8.8.8"]

    monkeypatch.setattr(fetch, "resolve_public_all", resolve)
    try:
        with pytest.raises(fetch.FetchFailed, match="вовремя"):
            fetch._resolve_with_deadline("example.invalid", 80, time.monotonic() + 0.05)
    finally:
        released.set()
    assert blocked.is_set()

    def reply(_):
        return httpx.Response(200, stream=httpx.ByteStream(b"0123456789"))

    monkeypatch.setattr(
        fetch, "_client", lambda _: httpx.Client(transport=httpx.MockTransport(reply))
    )
    result = fetch.fetch("https://example.invalid", max_bytes=4)
    assert result.body == b"0123" and result.truncated

    compressed = gzip.compress(b"a" * 1000)

    def zipped(_):
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(compressed)
        )

    monkeypatch.setattr(
        fetch, "_client", lambda _: httpx.Client(transport=httpx.MockTransport(zipped))
    )
    result = fetch.fetch("https://example.invalid", max_bytes=64)
    assert result.body == b"a" * 64 and result.truncated


def test_fetch_uses_validated_address_in_public_transport(monkeypatch):
    byte_stream = httpcore.MockStream([b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntext"])
    connections = []

    def connect(_self, host, port, timeout, local_address, socket_options):
        assert timeout > 0
        connections.append((host, port))
        return byte_stream

    monkeypatch.setattr(fetch, "resolve_public_all", lambda host, port: ["8.8.8.8"])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    assert fetch.fetch("http://example.invalid", max_bytes=8).body == b"text"
    assert connections == [("8.8.8.8", 80)]


def test_tariff_conservative_rounding_and_unknown():
    tariff = VerifiedTariff(
        "synthetic.invalid",
        "/v1/chat/completions",
        "exact",
        "test-1",
        "test document",
        1000,
        100,
        Decimal("3"),
        Decimal("10"),
        Decimal("0.0000000000001"),
    )
    match = dict(
        provider=tariff.provider,
        endpoint=tariff.endpoint,
        model=tariff.model,
        requested_output_tokens=20,
    )
    assert upper_price(tariff, **match) == Decimal("0.004000000001")
    assert upper_price(tariff, **{**match, "model": "alias"}) is None
    assert upper_price(tariff, **{**match, "requested_output_tokens": 101}) is None
    assert upper_price(replace(tariff, fixed_rub=Decimal("NaN")), **match) is None
    assert upper_price(None, **match) is None


@dataclass(frozen=True)
class Quote:
    upper_rub: Decimal
    tariff_version: str


class Port:
    def __init__(self, mode):
        self.mode = mode
        self.step, self.attempt, self.request = [uuid4() for _ in range(3)]
        self.confirmed = False
        self.sent = False
        self.unknown = False
        self.payload = None
        self.quote = None

    def prepare(self, operation_id, token, stage, unit, digest, model, provider, **kwargs):
        self.digest = digest
        assert model == "exact" and provider == "synthetic.invalid"
        return self.step

    def reserve(self, step, token, *, quote=None):
        assert step == self.step
        if self.mode == "ambiguous":
            raise SQLAlchemyError("synthetic commit lost")
        if self.confirmed:
            return dict(status="reused", attempt_id=None, client_request_id=None)
        if self.mode == "closed":
            return dict(status="lost_lease", attempt_id=None, client_request_id=None)
        if self.mode == "budget" or quote is None or self.unknown:
            return dict(
                status="blocked",
                attempt_id=None,
                client_request_id=None,
                reason_code="ai_budget_exhausted"
                if self.mode == "budget"
                else "ai_price_unavailable",
            )
        self.quote = quote
        return dict(status="reserved", attempt_id=self.attempt, client_request_id=self.request)

    def confirm_send(self, operation_id, token, attempt, request):
        assert self.quote is not None
        assert (attempt, request) == (self.attempt, self.request)
        if self.sent or self.mode == "expired":
            return False
        self.sent = True
        return True

    def record_receipt(self, attempt, outcome, evidence):
        assert outcome == "confirmed_result"
        self.confirmed = True
        return "recorded"

    def mark_unknown(self, attempt, reason):
        self.unknown = True
        return "recorded"

    def load(self, step):
        return {
            "state": "unknown"
            if self.unknown
            else "confirmed_result"
            if self.confirmed
            else "prepared",
            "result_ref": "mock",
            "input_digest": self.digest,
            "actual_model": "exact",
        }

    def store_result(self, attempt, payload):
        self.payload = payload
        return {"result_ref": "mock", "result_hash": "0" * 64}

    def read_result(self, ref):
        return self.payload


@pytest.mark.parametrize(
    ("mode", "code", "calls"),
    [
        ("closed", "lost_lease", 0),
        ("budget", "ai_budget_exhausted", 0),
        ("ambiguous", "operation_failed", 0),
        ("expired", "lost_lease", 0),
        ("no_tariff", "ai_price_unavailable", 0),
        ("lost", "payment_outcome_unknown", 1),
        ("success", None, 1),
    ],
)
def test_paid_port_counts_physical_posts(monkeypatch, mode, code, calls):
    port = Port(mode)
    monkeypatch.setattr(queue_store, "BudgetQuote", Quote, raising=False)
    monkeypatch.setattr(paid_steps, "_trace", lambda *args: None)
    sent = []

    def send(request):
        assert port.sent and port.quote == Quote(Decimal("0.004000000000"), "v1")
        sent.append(request)
        if mode == "lost":
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(200, json={"model": "exact"})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(send))
    tariff = VerifiedTariff(
        "synthetic.invalid",
        "/v1/chat/completions",
        "exact",
        "v1",
        "fixture only",
        1000,
        100,
        Decimal(3),
        Decimal(10),
        Decimal(0),
    )

    def provider_tariff(*_):
        return None if mode == "no_tariff" else tariff

    context = paid_steps.PaidStepContext(
        uuid4(), uuid4(), "test", "unit", port, port, tariff_for=provider_tariff
    )
    req = paid_steps.PaidRequest(
        "https://synthetic.invalid/v1/chat/completions",
        "fake",
        {"model": "exact", "max_tokens": 25},
        2,
        "profile",
        "1",
    )
    for _ in range(2):
        if code is None:
            assert paid_steps.execute_paid_step(context, req, lambda data: data["model"]) == "exact"
        else:
            with pytest.raises(PaidStepStopped, match=code):
                paid_steps.execute_paid_step(context, req, lambda data: data["model"])
    assert len(sent) == calls
