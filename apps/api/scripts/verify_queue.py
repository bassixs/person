"""Synthetic HTTP provider. Run controls locally inside the provider container."""

import argparse
import hashlib
import json
import math
import os
import sqlite3
import ssl
import time
import urllib.request
from contextlib import closing
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PATHS = ("/v1/chat/completions", "/v1/decisions", "/v1/embeddings")


def connect():
    return sqlite3.connect("provider.sqlite", timeout=10)


def initialize():
    with closing(connect()) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS config (path TEXT PRIMARY KEY, rule TEXT)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, path TEXT, "
            "digest TEXT, request_id TEXT, received REAL, mode TEXT)"
        )


def rule(db, path):
    row = db.execute("SELECT rule FROM config WHERE path=?", (path,)).fetchone()
    return json.loads(row[0]) if row else {"mode": "reply"}


def r5_output(request):
    content = request["messages"][1]["content"]
    assert "ВЫМЫШЛЕННЫЙ ФАКТ" not in content
    payload = json.loads(content) if content.startswith("{") else {}
    if "analytical_lenses" in payload:
        return "perspectives", {
            "perspectives": [
                {
                    "persona": "P1",
                    "attention": [
                        {"focus": "access", "evidence": ["E1"], "gap": True},
                    ],
                }
            ],
        }
    if "records_to_verify" in payload:
        assert (
            payload["records_to_verify"]["C1"]["sources"][0]["url"]
            == "https://synthetic.invalid/bridge"
        )
        return "verify", {"judgements": [{"ref": "C1", "verdict": "supported"}]}
    if "confirmed_records" in payload:
        assert list(payload["confirmed_records"]) == ["C1"]
        return "edit", {
            "summary": ["M1"],
            "question_focuses": ["timing"],
            "gap_focuses": ["timing"],
            "variants": [{"style": "brief", "claims": ["C1"]}],
        }
    return "card", {"summary": "Материал о ремонте моста"}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log incoming content or Authorization.

    def do_POST(self):
        if self.path not in PATHS:
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with closing(connect()) as db, db:
            plan = rule(db, self.path)
            receipt = db.execute(
                "INSERT INTO calls(path,digest,request_id,received,mode) VALUES(?,?,?,?,?)",
                (
                    self.path,
                    hashlib.sha256(raw).hexdigest(),
                    self.headers.get("X-Client-Request-Id"),
                    time.time(),
                    plan["mode"],
                ),
            ).lastrowid
        # Receipt is durable before any reply, delay or injected disconnect.
        while plan["mode"] == "hold":
            time.sleep(0.1)
            with closing(connect()) as db:
                plan = rule(db, self.path)
        if plan["mode"] == "drop":
            self.close_connection = True
            return
        req = json.loads(raw)
        body = plan.get("body")
        if plan["mode"] in ("r5", "r5-drop-check"):
            stage, output = r5_output(req)
            if plan["mode"] == "r5-drop-check" and stage == "verify":
                self.close_connection = True
                return
            body = {
                "choices": [{"message": {"content": json.dumps(output)}}],
                "model": req["model"],
                "id": f"qa-{receipt}",
                "usage": {"cost_rub": 0.5},
            }
        if body is None:
            model = req.get("model", "qa-model")
            if self.path.endswith("/embeddings"):
                body = {
                    "data": [
                        {"index": i, "embedding": [1.0] + [0.0] * (req.get("dimensions", 1024) - 1)}
                        for i in range(len(req["input"]))
                    ]
                }
            elif self.path.endswith("/decisions"):
                body = {"answers": {}}
            else:
                body = {"choices": [{"message": {"content": '{"summary":"QA","issues":[]}'}}]}
            body.update(model=model, id=f"qa-{receipt}", usage={"cost_rub": 0.5})
        data = json.dumps(body).encode()
        self.send_response(plan.get("status", 200))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def measure(base, samples, interval):
    """Compare authenticated read latency and distinct maintenance timestamps."""
    from datetime import datetime

    if urlsplit(base).hostname not in {"api", "localhost", "127.0.0.1"}:
        raise ValueError("Use the local QA API")
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    credentials = json.dumps(
        {"email": os.environ["QA_EMAIL"], "password": os.environ["QA_PASSWORD"]}
    ).encode()
    login = urllib.request.Request(
        base + "/auth/login", credentials, {"Content-Type": "application/json"}
    )
    with client.open(login, timeout=6):
        pass
    latency = []
    ticks = []
    for index in range(samples):
        start = time.monotonic()
        with client.open(base + "/overview", timeout=6) as response:
            response.read()
        latency.append(1000 * (time.monotonic() - start))
        with client.open(base + "/jobs/status", timeout=6) as response:
            stamp = json.load(response)["maintenance_at"]
        if stamp and (not ticks or ticks[-1] != stamp):
            ticks.append(stamp)
        if index + 1 < samples:
            time.sleep(interval)
    times = [datetime.fromisoformat(s).timestamp() for s in ticks]
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    print(json.dumps({"read_ms": latency, "maintenance_at": ticks}))
    if len(gaps) < 2 or min(gaps) <= 0:
        raise ValueError("Insufficient increasing maintenance timestamps")
    for name, values in [("read_ms", latency), ("maintenance_interval_s", gaps)]:
        print(name, "p95", sorted(values)[math.ceil(0.95 * len(values)) - 1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_subparsers(dest="action", required=True)
    serve = action.add_parser("serve")
    serve.add_argument("--cert", default="/qa/tls/provider.crt")
    serve.add_argument("--key", default="/qa/tls/provider.key")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    action.add_parser("events")
    config = action.add_parser("set")
    config.add_argument("path", choices=PATHS)
    config.add_argument("mode", choices=["reply", "hold", "drop", "r5", "r5-drop-check"])
    config.add_argument("--status", type=int, default=200)
    config.add_argument("--body", type=json.loads)
    sample = action.add_parser("measure")
    sample.add_argument("--base", default="http://api:8000/api/v1")
    sample.add_argument("--samples", type=int, default=120)
    sample.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()
    if args.action == "measure":
        measure(args.base, args.samples, args.interval)
        return
    initialize()
    if args.action == "serve":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.cert, args.key)
        with ThreadingHTTPServer((args.host, args.port), Provider) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            print(f"HTTPS port {server.server_port}", flush=True)
            server.serve_forever()
    else:
        with closing(connect()) as db, db:
            if args.action == "events":
                db.row_factory = sqlite3.Row
                print(json.dumps([dict(r) for r in db.execute("SELECT * FROM calls ORDER BY id")]))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO config VALUES(?,?)",
                    (args.path, json.dumps(vars(args))),
                )


if __name__ == "__main__":
    main()
