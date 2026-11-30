"""Optional pytest plugin for the financial acceptance run against a loopback HTTPS receiver."""

import json
import os
import shutil
import ssl
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID

import httpx
import pytest
from sqlalchemy.engine import make_url

from app.config import get_settings
from tests.test_e040_analytics import replies

url = make_url(os.environ["TEST_DATABASE_URL"])
if (
    os.environ.get("APP_ENV") != "test"
    or url.host not in {"localhost", "127.0.0.1"}
    or url.database != "e040h_backend"
    or os.environ.get("LLM_API_KEY")
):
    raise RuntimeError(
        "Use a disposable loopback e040h_backend database without provider keys",
    )


def pytest_addoption(parser):
    parser.addoption(
        "--rc2-tiny-price",
        action="store_true",
        help="Return 1e-13 RUB for the successful unpriced response",
    )


@pytest.fixture(autouse=True)
def physical_provider(request, monkeypatch, tmp_path, _clean):
    if request.module.__name__ != "tests.test_e040_monitor_budget":
        yield
        return

    # The queue runtime opens its epoch after the common test database cleanup.
    settings = request.getfixturevalue("runtime")
    assert get_settings() is settings
    received = []
    prices = []
    failures = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            try:
                received.append(UUID(self.headers["X-Client-Request-Id"]))
                assert self.path == "/v1/chat/completions"
                cost = prices[len(received) - 1]
                if cost == "lost":
                    self.close_connection = True
                    return
                query = httpx.Request(
                    "POST",
                    "https://localhost" + self.path,
                    content=body,
                )
                reply = replies("monitor", query).json()
                reply["usage"] = {} if cost is None else {"cost_rub": cost}
                payload = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception as exc:
                failures.append(exc)
                raise

        def log_message(self, *args):
            pass

    cert, key = tmp_path / "provider.crt", tmp_path / "provider.key"
    openssl = shutil.which("openssl") or str(
        Path(
            os.environ.get(
                "ProgramFiles",
                "C:/Program Files",
            )
        )
        / "Git/usr/bin/openssl.exe"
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
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    trust = ssl.create_default_context(cafile=str(cert))
    transport_class = httpx.HTTPTransport
    tiny = request.config.getoption("--rc2-tiny-price")

    def provider(patch, *outcomes, before_confirm=None):
        prices.extend(1e-13 if tiny and cost is None else cost for cost in outcomes)

        def transport(*, retries):
            assert retries == 0
            if before_confirm is not None:
                before_confirm()
            return transport_class(verify=trust, retries=0)

        patch.setattr(httpx, "HTTPTransport", transport)
        return received

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
        monkeypatch.setattr(
            settings,
            "llm_base_url",
            f"https://127.0.0.1:{server.server_port}/v1",
        )
        monkeypatch.setattr(request.module, "_provider", provider)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
        assert not failures
        assert len(set(received)) == len(received)
        print(f"HTTPS_POSTS {request.node.name} {len(received)}", flush=True)
