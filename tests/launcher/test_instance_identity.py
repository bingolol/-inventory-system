"""通过无数据库的公开身份接口验证实例选择。"""

import tempfile
import unittest
import json
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

from backend.instance_identity import (
    InstanceMismatchError, build_identity, probe_backend, require_matching_identity,
)


class InstanceIdentityTests(unittest.TestCase):
    def test_service_for_another_workspace_or_project_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = build_identity(root / "project-a", root / "workspace-a")
            for project, workspace in [("project-a", "workspace-b"), ("project-b", "workspace-a")]:
                with self.subTest(project=project, workspace=workspace):
                    payload = json.dumps({"status": "ok", "identity": build_identity(root / project, root / workspace)}).encode()
                    with self.assertRaises(InstanceMismatchError):
                        probe_backend(expected, "http://localhost:18001/api/health",
                                      opener=lambda url, timeout: BytesIO(payload))

    def test_runtime_identity_uses_selected_workspace_without_creating_it(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "selected"
            environment = {**os.environ, "INVENTORY_WORKSPACE": str(workspace),
                           "INVENTORY_TEST_MODE": "0", "INVENTORY_TEST_RUN_ID": ""}
            result = subprocess.run(
                [sys.executable, "-c", "import json, sys; from backend.instance_identity import get_runtime_identity; sys.stdout.write(json.dumps(get_runtime_identity()))"],
                cwd=Path(__file__).resolve().parents[2], env=environment,
                capture_output=True, text=True, check=True, timeout=60,
            )
            require_matching_identity(
                build_identity(Path(__file__).resolve().parents[2], workspace),
                {"status": "ok", "identity": json.loads(result.stdout)},
            )
            self.assertFalse(workspace.exists())

    def test_reachable_service_with_http_error_is_not_treated_as_free_port(self):
        with tempfile.TemporaryDirectory() as directory:
            expected = build_identity(Path(directory) / "project", directory)

            def open_failed_service(url, timeout):
                raise HTTPError(url, 500, "服务异常", {}, None)

            with self.assertRaises(InstanceMismatchError):
                probe_backend(expected, "http://localhost:18001/api/health",
                              opener=open_failed_service)

    def test_same_project_and_workspace_service_can_be_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = build_identity(root / "project", root / "workspace")
            response = {"status": "ok", "identity": build_identity(
                root / "project", root / "workspace",
            )}

            self.assertTrue(probe_backend(expected, "http://localhost:18001/api/health",
                                         opener=lambda url, timeout: BytesIO(json.dumps(response).encode())))

    def test_healthy_service_without_identity_cannot_be_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            expected = build_identity(Path(directory) / "project", directory)

            def open_old_service(url, timeout):
                return BytesIO(b'{"status": "ok"}')

            with self.assertRaises(InstanceMismatchError):
                probe_backend(expected, "http://localhost:18001/api/health",
                              opener=open_old_service)


if __name__ == "__main__":
    unittest.main()
