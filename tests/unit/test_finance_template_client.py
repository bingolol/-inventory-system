"""财务模板客户端的连接检查使用实际 HTTP 响应。"""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


CLIENT_PATH = Path(__file__).resolve().parents[2] / "docs" / "操作" / "模板" / "_client.py"


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (200, {"status": "ok", "identity": {"instance_id": "test-instance"}}, "ok"),
        (404, {"detail": "missing"}, "unreachable (404)"),
        (200, {"status": "ok"}, "unreachable (invalid health response)"),
        (200, {"status": "ok", "identity": {"instance_id": ""}}, "unreachable (invalid health response)"),
        (200, [], "unreachable (invalid health response)"),
        (200, "{invalid", "unreachable (invalid health response)"),
    ],
)
def test_ping_checks_health_response_and_instance_identity(status, payload, expected, monkeypatch):
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = payload if isinstance(payload, str) else json.dumps(payload)
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("INVENTORY_API_BASE", f"http://127.0.0.1:{server.server_port}")
            spec = importlib.util.spec_from_file_location("finance_template_client", CLIENT_PATH)
            client = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(client)
            assert client.ping() == expected
            assert paths == ["/api/health"]
        finally:
            server.shutdown()
            worker.join()
