"""Regression test: the self-healing-system-agent workbench answers bad input with HTTP 400.

Phase D finding (2026-12-03): POST /api/run {"seed": "x"} raised in the handler, which closed the connection with no HTTP response.
Starts the real ui.Handler on a free loopback port. Standard library and plain
asserts only, so it runs under pytest or as `python test_ui_input_validation.py`.
"""
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("workbench_ui", ROOT / "ui.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

PATH = '/api/run'
BAD = [{'seed': 'x'}, {'ticks': 'many'}, {'warmup': [1]}]
GOOD = {'scenario': 'memory_leak', 'seed': 1}


def _post(base, body):
    req = urllib.request.Request(base + PATH, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_bad_input_is_400_and_good_input_still_works():
    server = ThreadingHTTPServer(("127.0.0.1", 0), ui.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        for body in BAD:
            status, data = _post(base, body)
            assert status == 400 and data.get("error"), (body, status, data)
        status, data = _post(base, GOOD)
        assert status == 200, (GOOD, status, data)
        assert isinstance(data, dict) and not data.get("error"), data
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    test_bad_input_is_400_and_good_input_still_works()
    print("PASS test_bad_input_is_400_and_good_input_still_works")
