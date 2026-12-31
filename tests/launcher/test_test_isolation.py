"""通过公开路径接口、独立进程及临时对照目录验证测试隔离。"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from test_support.runtime import OwnedTestWorkspace
from backend.instance_identity import build_identity


ROOT = Path(__file__).resolve().parents[2]


class TestIsolationTests(unittest.TestCase):
    def test_browser_and_agent_flow_keeps_control_workspace_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory) / "business-control"
            for name in ('inventory.db', 'pdfs/existing.pdf', 'uploads/images/existing.png', 'app.log', 'hot_backup/saved.db'):
                path = control / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(('fictional-control:' + name).encode())
            def snapshot():
                return {str(path.relative_to(control)): hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in control.rglob('*') if path.is_file()}
            before = snapshot()
            result = subprocess.run(
                [sys.executable, 'scripts/run_isolated_browser_tests.py', 'isolation.spec.js'], cwd=ROOT,
                env={**os.environ, 'INVENTORY_WORKSPACE': str(control), 'E2E_BACKEND_URL': 'http://127.0.0.1:8000'},
                capture_output=True, text=True, encoding='utf-8', timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(snapshot(), before)
            created = re.search(r'独立测试工作区：([^\r\n]+)', result.stdout).group(1)
            self.assertFalse(Path(created).exists(), '成功测试的自有工作区未清理')

    def test_owned_child_cleanup_escalates_after_exit_timeout(self):
        from unittest.mock import Mock, patch, call
        import runpy
        launcher = runpy.run_path(str(ROOT / "scripts" / "run_isolated_browser_tests.py"))
        stop_child = launcher["stop_child"]

        process = Mock(pid=12345)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("owned-child", 15), 0]
        with patch.object(launcher["os"], "name", "posix"):
            stop_child(process)
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.call_args_list, [call(timeout=15), call(timeout=5)])

    def test_unidentified_service_receives_no_browser_login(self):
        with OwnedTestWorkspace() as runtime:
            writes = []
            identity = build_identity(ROOT, runtime.root)
            class LegacyService(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({'status': 'ok', 'identity': identity}).encode())
                def do_POST(self):
                    writes.append(self.path)
                    self.send_response(500)
                    self.end_headers()
                def log_message(self, *args):
                    pass
            service = ThreadingHTTPServer(('127.0.0.1', 0), LegacyService)
            thread = threading.Thread(target=service.serve_forever, daemon=True)
            thread.start()
            try:
                port = service.server_address[1]
                manifest = {'version': 1, 'run_id': runtime.run_id, 'workspace': str(runtime.root), 'identity': identity,
                            'backend_url': f'http://127.0.0.1:{port}', 'frontend_url': f'http://127.0.0.1:{port + 1}',
                            'auth_state': str(runtime.root / 'auth.json'), 'output_dir': str(runtime.root / 'results')}
                filename = runtime.root / 'manifest.json'
                filename.write_text(json.dumps(manifest), encoding='utf-8')
                result = subprocess.run(
                    ['node', '--input-type=module', '-e', "import setup from './tests/e2e/global-setup.js'; await setup();"],
                    cwd=ROOT / 'frontend', env={**runtime.environment(), 'INVENTORY_E2E_MANIFEST': str(filename)},
                    capture_output=True, text=True, encoding='utf-8', timeout=30,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('拒绝登录', result.stdout + result.stderr)
                self.assertEqual(writes, [])
            finally:
                service.shutdown()
                service.server_close()
                thread.join(timeout=3)

    def test_browser_tests_without_manifest_refuse_even_collection(self):
        environment = dict(os.environ)
        environment.pop("INVENTORY_E2E_MANIFEST", None)
        result = subprocess.run(
            ["node", "node_modules/@playwright/test/cli.js", "test", "--list"],
            cwd=ROOT / "frontend", env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("缺少隔离运行清单", result.stdout + result.stderr)

    def test_test_mode_without_owned_marker_refuses_application_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory)
            sentinel = control / "inventory.db"
            sentinel.write_bytes(b"fictional-business-sentinel")
            result = subprocess.run(
                [sys.executable, "-c", "import database"], cwd=ROOT,
                env={**os.environ, "INVENTORY_WORKSPACE": directory, "INVENTORY_TEST_MODE": "1",
                     "INVENTORY_TEST_RUN_ID": "unowned", "PYTHONPATH": str(ROOT / "backend"),
                     "PYTHONIOENCODING": "utf-8"},
                capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("测试工作区", result.stderr)
            self.assertEqual(sentinel.read_bytes(), b"fictional-business-sentinel")
            self.assertEqual(len(list(control.iterdir())), 1)

    def test_pytest_collection_overrides_business_workspace_before_import(self):
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory) / "business-control"
            control.mkdir()
            (control / "inventory.db").write_bytes(b"fictional-business-sentinel")
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "tests/isolation/test_bootstrap_probe.py", "-q", "-p", "no:cacheprovider"],
                cwd=ROOT, env={**os.environ, "INVENTORY_WORKSPACE": str(control),
                               "ISOLATION_CONTROL_DIRECTORY": str(control), "PYTHONIOENCODING": "utf-8"},
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(sorted(path.name for path in control.iterdir()), ["inventory.db"])
            self.assertEqual((control / "inventory.db").read_bytes(), b"fictional-business-sentinel")

    def test_explicit_workspace_contains_all_mutable_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-c", """
import json, sys
from backend import workspace
sys.stdout.write(json.dumps([workspace.get_db_path(), workspace.get_uploads_dir(), workspace.get_pdfs_dir(), workspace.get_log_path(), workspace.get_backup_dir()]))
"""], cwd=ROOT, env={**os.environ, "INVENTORY_WORKSPACE": directory,
                        "INVENTORY_TEST_MODE": "0", "INVENTORY_TEST_RUN_ID": ""},
                capture_output=True, text=True, check=True, timeout=60,
            )
            for name in json.loads(result.stdout):
                self.assertTrue(Path(name).is_relative_to(directory), name)


if __name__ == "__main__":
    unittest.main()
