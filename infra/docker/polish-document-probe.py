"""Synthetic Linux document and resource probe. Invoked only inside the isolated CI stack."""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import httpx
from pypdf import PdfWriter
from redis import Redis

from app.celery_app import app
from app.config import get_settings
from app.errors import ApiError
from app.services import document_extract

# Run the production child entry point with a synthetic parser workload. Python
# and the OS enforce the real subprocess timeout and address-space limit.
LOAD = """
import resource
import sys
from unittest.mock import patch
from app.knowledge.extract import Extracted
from app.services import document_extract as parser

def synthetic(data, filename):
    before, after = resource.getrlimit(resource.RLIMIT_AS)
    assert before == after == parser._MEMORY_BYTES
    if filename == "timeout.pdf":
        import time
        time.sleep(parser._TIME_SECONDS * 3)
        raise AssertionError("timed-out child kept running")
    try:
        bytearray(parser._MEMORY_BYTES + 1024**2)
    except MemoryError:
        return Extracted("pdf", "application/pdf", "memory denied", "ok", "")
    raise AssertionError("allocation over RLIMIT_AS succeeded")

with patch.object(parser, "extract", synthetic):
    parser._worker()
"""


def check_limits() -> None:
    real_run = subprocess.run

    def controlled_worker(args, **kwargs):
        assert args[1:4] == ["-EB", "-m", "app.services.document_extract"]
        return real_run([args[0], "-EB", "-c", LOAD, args[-1]], **kwargs)

    with patch.object(document_extract.subprocess, "run", controlled_worker):
        assert (
            document_extract.extract_upload(b"synthetic", "memory.pdf").text
            == "memory denied"
        )
        started = time.monotonic()
        try:
            document_extract.extract_upload(b"synthetic", "timeout.pdf")
        except ApiError as exc:
            assert exc.code == "extraction_timeout", exc.code
        else:
            raise AssertionError("parse timeout was not enforced")
        elapsed = time.monotonic() - started
        assert (
            document_extract._TIME_SECONDS
            <= elapsed
            < document_extract._TIME_SECONDS + 5
        )
    print(
        json.dumps(
            {
                "memory_bytes": document_extract._MEMORY_BYTES,
                "timeout_seconds": round(elapsed, 2),
            }
        )
    )


def pdf(number: int) -> bytes:
    writer = PdfWriter()
    for _ in range(18):
        writer.add_blank_page(width=100, height=100)
    writer.add_metadata({"/Title": f"Synthetic load document {number}"})
    target = BytesIO()
    writer.write(target)
    return target.getvalue()


def latency(client: httpx.Client, samples: int) -> list[float]:
    values = []
    for _ in range(samples):
        started = time.monotonic()
        response = client.get("/api/v1/ready")
        response.raise_for_status()
        assert response.json()["migration"] == "0013"
        values.append(time.monotonic() - started)
        time.sleep(0.13)
    return values


def p95(items: list[float]) -> float:
    return round(sorted(items)[(95 * len(items) - 1) // 100] * 1000, 1)


def service_delivery_ms() -> float:
    broker = Redis.from_url(
        get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
    )
    nonce = uuid4()
    started = time.monotonic()
    try:
        app.send_task("jobs.service_probe", args=[str(nonce)], expires=5, retry=False)
        while time.monotonic() - started < 5:
            ack = broker.get(f"e040:probe:{nonce}")
            if ack is not None:
                assert ack == b"service@service", ack
                return round((time.monotonic() - started) * 1000, 1)
            time.sleep(0.02)
    finally:
        broker.close()
    raise AssertionError("The service worker did not acknowledge the load probe")


def check_load() -> None:
    documents = [pdf(i) for i in range(12)]
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=20) as client:
        response = client.post(
            "/api/v1/auth/login",
            json={
                "email": "editor@qa.example.org",
                "password": "polish-linux-synthetic",
            },
        )
        response.raise_for_status()
        # The probe calls loopback inside the API container, below the TLS proxy.
        # Keep Secure enabled and pass only the synthetic cookies from this login.
        headers = {
            "X-CSRF-Token": response.json()["csrf_token"],
            "Cookie": "; ".join(
                f"{key}={value}" for key, value in response.cookies.items()
            ),
        }
        created = client.post(
            "/api/v1/personas",
            headers=headers,
            json={"display_name": "Synthetic closed-gate test", "mode": "manual"},
        )
        created.raise_for_status()
        persona_id = created.json()["id"]
        denied = client.post(
            f"/api/v1/personas/{persona_id}/validations",
            headers=headers,
            json={"kind": "final"},
        )
        assert (
            denied.status_code == 503
            and denied.json()["error"]["code"] == "queue_paused"
        )
        baseline = latency(client, 12)

        def upload(item: tuple[int, bytes]) -> None:
            i, content = item
            response = client.post(
                "/api/v1/knowledge/files",
                headers=headers,
                files={"file": (f"synthetic-{i}.pdf", content, "application/pdf")},
            )
            response.raise_for_status()
            assert response.status_code == 201 and response.json()["format"] == "pdf"

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(upload, item) for item in enumerate(documents)]
            delivery_ms = service_delivery_ms()
            assert any(
                not job.done() for job in jobs
            ), "Service probe missed the upload load"
            loaded = latency(client, 28)
            for job in jobs:
                job.result()
        print(
            json.dumps(
                {
                    "closed_gate_http": denied.status_code,
                    "uploads": len(documents),
                    "concurrent_uploads": 2,
                    "service_delivery_load_ms": delivery_ms,
                    "ready_idle_p95_ms": p95(baseline),
                    "ready_load_p95_ms": p95(loaded),
                    "ready_load_max_ms": round(max(loaded) * 1000, 1),
                }
            )
        )


settings = get_settings()
assert sys.platform == "linux" and settings.llm_base_url == "https://provider:8080/v1"
assert not settings.queue_execution_enabled and settings.queue_runtime_epoch is None
{"limits": check_limits, "load": check_load}[sys.argv[1]]()
