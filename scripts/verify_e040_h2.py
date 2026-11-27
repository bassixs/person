"""Run from H2/apps/api on an empty disposable local pgvector DB named e040h_backend."""

import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path.cwd()))
from app import job_queue as jobs
from app import queue_store as store
from app.ai.paid_steps import PaidStepContext, PaidStepStopped
from app.config import get_settings
from app.db import get_engine, session_factory
from app.models import BackgroundJob, PaidAttempt, PaidStep, QueueControl, QueueEpoch
from tests.test_e040_paid_steps import invoke_adapter, provider_reply
from tests.test_e040_store import enqueue, expire, read, spec

PATHS = {
    "/v1/chat/completions": "llm",
    "/v1/decisions": "decisions",
    "/v1/embeddings": "embeddings",
}


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        kind = PATHS[self.path]
        attempt_key = UUID(self.headers["X-Client-Request-Id"])
        with self.server.mutex:
            self.server.hits.append((kind, attempt_key))
        self.server.received.set()
        if self.server.mode in ("late", "concurrent"):
            assert self.server.release.wait(15)
        if self.server.mode in ("lost", "gap"):
            self.close_connection = True
            return
        body = provider_reply(kind).content
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def attempt_for(job):
    with session_factory()() as db:
        return db.execute(
            select(PaidAttempt).join(PaidStep).where(PaidStep.operation_id == job)
        ).scalar_one()


def exercise(server, trust, kind, mode):
    job = enqueue(spec())
    server.mode = mode
    server.received.clear()
    server.release.clear()
    with server.mutex:
        start = len(server.hits)
    original_transport = httpx.HTTPTransport
    original_build = httpx.Client.build_request
    original_send = httpx.Client.send
    original_confirm = store.confirm_send
    race_confirmations = []

    def transport(*, retries):
        assert retries == 0
        if mode == "expiry":
            expire(job)
        return original_transport(verify=trust, retries=0)

    def build(client, *args, **kwargs):
        req = original_build(client, *args, **kwargs)
        if mode == "token":
            with session_factory().begin() as db:
                db.get(BackgroundJob, job).claim_token = uuid4()
        return req

    def send(client, req, **kwargs):
        if mode == "gap":
            attempt = attempt_for(job)
            assert attempt.send_consumed_at is not None
            expire(job)
            assert not original_confirm(job, owner.token, attempt.id, attempt.client_request_id)
        return original_send(client, req, **kwargs)

    def confirm(*args):
        if mode == "db_down":
            with socket.socket() as unused:
                unused.bind(("127.0.0.1", 0))
                url = make_url(get_settings().database_url).set(
                    host="127.0.0.1", port=unused.getsockname()[1]
                )
                engine = create_engine(url, connect_args={"connect_timeout": 1})
                try:
                    with patch.object(
                        store, "session_factory", return_value=sessionmaker(bind=engine)
                    ):
                        return original_confirm(*args)
                finally:
                    engine.dispose()
        if mode == "ack_lost":
            sessions = sessionmaker(bind=get_engine())

            @event.listens_for(sessions, "after_commit")
            def lost_ack(_session):
                raise OperationalError(None, None, RuntimeError("synthetic lost ACK"))

            with patch.object(store, "session_factory", return_value=sessions):
                return original_confirm(*args)
        if mode == "same_reservation":
            barrier = threading.Barrier(2, timeout=10)

            def contender():
                barrier.wait()
                won = original_confirm(*args)
                if won:
                    # This race probes the port directly; the winning caller delivers the actual request.
                    with httpx.Client(
                        transport=original_transport(verify=trust, retries=0), trust_env=False
                    ) as client:
                        path = next(path for path, value in PATHS.items() if value == kind)
                        client.post(
                            f"https://127.0.0.1:{server.server_port}" + path,
                            json={},
                            headers={"X-Client-Request-Id": str(args[3])},
                        ).raise_for_status()
                return won

            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(contender) for _ in range(2)]
                race_confirmations.extend(f.result(timeout=15) for f in futures)
            # The two contenders have completed; the original caller is a third replay.
            return original_confirm(*args)
        return original_confirm(*args)

    with ExitStack() as stack, ThreadPoolExecutor(1) as worker:
        stack.enter_context(patch.object(httpx, "HTTPTransport", transport))
        stack.enter_context(patch.object(httpx.Client, "build_request", build))
        stack.enter_context(patch.object(httpx.Client, "send", send))
        stack.enter_context(patch.object(store, "confirm_send", confirm))
        with jobs.claim(job) as owner:
            assert owner
            ctx = PaidStepContext(job, owner.token, kind, "unit", store, store)
            if mode in ("late", "concurrent"):
                future = worker.submit(invoke_adapter, kind, ctx)
                assert server.received.wait(10)
                if mode == "late":
                    expire(job)
                else:
                    with pytest.raises(PaidStepStopped, match="payment_outcome_unknown"):
                        invoke_adapter(kind, ctx)
                    server.release.set()
                    future.result(timeout=10)
            elif mode == "success":
                first = invoke_adapter(kind, ctx)
                assert first == invoke_adapter(kind, ctx)
                with session_factory().begin() as db:
                    jobs.finish(db, job, owner.token, "done")
            else:
                reason = "payment_outcome_unknown" if mode in ("lost", "gap") else "lost_lease"
                with pytest.raises(PaidStepStopped, match=reason):
                    invoke_adapter(kind, ctx)
            if mode in ("expiry", "token", "db_down", "ack_lost", "same_reservation"):
                expire(job)
        if mode == "late":
            try:
                assert jobs.recover(job, domain_committed=lambda *_: False) == "unknown"
            finally:
                server.release.set()
            with pytest.raises(PaidStepStopped, match="lost_lease"):
                future.result(timeout=12)
        if mode != "concurrent" and mode != "success":
            jobs.recover(job, domain_committed=lambda *_: False)
            assert read(job).state == "unknown"
            for _ in range(3):
                assert jobs.recover(job, domain_committed=lambda *_: False) is None
                with jobs.claim(job) as duplicate:
                    assert duplicate is None
                with pytest.raises(PaidStepStopped, match="lost_lease"):
                    invoke_adapter(kind, ctx)
            with pytest.raises(jobs.LeaseLost), session_factory().begin() as db:
                jobs.finish(db, job, owner.token, "done")
        attempt = attempt_for(job)
        assert not original_confirm(job, owner.token, attempt.id, attempt.client_request_id)
        if mode == "same_reservation":
            assert sorted(race_confirmations) == [False, True]
        consumed = mode not in ("expiry", "token", "db_down")
        assert (attempt.send_consumed_at is not None) == consumed
        if mode in ("success", "concurrent", "late"):
            assert attempt.amount == Decimal("1.25") and attempt.state == "confirmed_result"
        else:
            assert attempt.amount is None and attempt.state == "unknown"
    with server.mutex:
        actual = server.hits[start:]
    expected = 0 if mode in ("expiry", "token", "db_down", "ack_lost") else 1
    assert actual == [(kind, attempt.client_request_id)] * expected, (kind, mode, actual)
    print(kind, mode, len(actual), flush=True)


def main():
    cfg = get_settings()
    url = make_url(cfg.database_url)
    if (
        cfg.app_env != "test"
        or cfg.llm_api_key
        or url.host not in ("localhost", "127.0.0.1")
        or url.database != "e040h_backend"
    ):
        raise RuntimeError(
            "Use only a fresh isolated local e040h_backend database without provider keys"
        )
    with session_factory().begin() as db:
        assert not db.scalar(select(func.count()).select_from(BackgroundJob))
        epoch = QueueEpoch(actor_id=uuid4(), reason="synthetic H2 acceptance")
        db.add(epoch)
        db.flush()
        gate = db.get(QueueControl, 1)
        gate.mode, gate.epoch_id = "open", epoch.id
        cfg.queue_runtime_epoch = epoch.id
    cfg.queue_execution_enabled = True
    cfg.llm_api_key = SecretStr("fixture")
    cfg.llm_model, cfg.llm_model_final, cfg.decisions_model, cfg.embedding_model = (
        "main",
        "final",
        "decider",
        "vectors",
    )
    cfg.embedding_dimensions = 2
    with tempfile.TemporaryDirectory(prefix="h2-tls-") as tlsdir:
        cert = Path(tlsdir) / "localhost.crt"
        key = Path(tlsdir) / "localhost.key"
        openssl = shutil.which("openssl") or os.path.join(
            os.environ.get("ProgramFiles", "C:/Program Files"), "Git/usr/bin/openssl.exe"
        )
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        trust = ssl.create_default_context(cafile=str(cert))
        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            server.hits = []
            server.mutex = threading.Lock()
            server.received, server.release = threading.Event(), threading.Event()
            cfg.llm_base_url = f"https://127.0.0.1:{server.server_port}/v1"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for kind in PATHS.values():
                    for mode in (
                        "expiry",
                        "token",
                        "db_down",
                        "ack_lost",
                        "same_reservation",
                        "concurrent",
                        "success",
                        "lost",
                        "late",
                        "gap",
                    ):
                        exercise(server, trust, kind, mode)
                print("RECEIVED", dict(Counter(kind for kind, _ in server.hits)), flush=True)
            finally:
                server.release.set()
                server.shutdown()
                thread.join(5)


if __name__ == "__main__":
    main()
