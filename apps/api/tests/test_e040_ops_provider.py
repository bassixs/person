"""Independent provider tests; run with unittest (no application DB required)."""

import http.client
import json
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts import verify_queue as provider


class ProviderTest(unittest.TestCase):
    def test_count_survives_disconnect_release_and_process_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            script = str(Path(provider.__file__).resolve())

            def cli(*args):
                return subprocess.check_output([sys.executable, script, *args], cwd=folder)

            def start():
                # Bind an ephemeral loopback port in the test only.
                code = (
                    "from http.server import ThreadingHTTPServer;import sys;"
                    "sys.path.insert(0,sys.argv[1]);from verify_queue import Provider,initialize;"
                    "initialize();s=ThreadingHTTPServer(('127.0.0.1',0),Provider);"
                    "print(s.server_port,flush=True);s.serve_forever()"
                )
                proc = subprocess.Popen(
                    [sys.executable, "-c", code, str(Path(script).parent)],
                    cwd=folder,
                    stdout=subprocess.PIPE,
                )
                self.addCleanup(proc.stdout.close)
                return proc, int(proc.stdout.readline())

            path = "/v1/chat/completions"
            proc, port = start()
            try:
                cli("set", path, "hold")

                def post():
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=b'{"model":"QA"}',
                        headers={"X-Client-Request-Id": "qa-physical-id"},
                    )
                    with urllib.request.urlopen(request, timeout=10) as response:
                        return json.load(response)

                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(post)
                    for _ in range(50):
                        if json.loads(cli("events")):
                            break
                        time.sleep(0.02)
                    self.assertEqual(len(json.loads(cli("events"))), 1)
                    self.assertFalse(future.done())
                    cli("set", path, "drop")
                    with self.assertRaises(http.client.RemoteDisconnected):
                        future.result()
            finally:
                proc.terminate()
                proc.wait(timeout=5)
            proc, port = start()
            try:
                self.assertEqual(len(json.loads(cli("events"))), 1)
                cli("set", path, "reply")
                self.assertEqual(post()["id"], "qa-2")
                events = json.loads(cli("events"))
                self.assertEqual([r["request_id"] for r in events], ["qa-physical-id"] * 2)
                self.assertEqual([r["id"] for r in events], [1, 2])
            finally:
                proc.terminate()
                proc.wait(timeout=5)
