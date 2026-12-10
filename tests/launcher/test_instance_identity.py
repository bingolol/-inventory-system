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
    def test_service_for_another_workspace_is_refused(self):
        """换数据目录 = 换了实例，必须拒绝（这条保护保留）。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = build_identity(root / "project-a", root / "workspace-a")
            payload = json.dumps({"status": "ok", "identity": build_identity(
                root / "project-a", root / "workspace-b")}).encode()
            with self.assertRaises(InstanceMismatchError):
                probe_backend(expected, "http://localhost:18001/api/health",
                              opener=lambda url, timeout: BytesIO(payload))

    def test_program_relocation_keeps_same_identity(self):
        """换装、换程序目录不是换实例：数据没动，身份必须不变。

        反例（原状）：身份混入程序安装路径，重装后 instance_id 变了，
        前端把同一份账本当成「另一个实例」，所有请求被拦，用户卡在登录页。
        """
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            installed_old = build_identity(Path(directory) / "Programs" / "进销存", workspace)
            installed_new = build_identity(Path(directory) / "Elsewhere" / "进销存", workspace)
            self.assertEqual(installed_old, installed_new)

            # 旧程序位置签发的身份，换装后仍应被接受
            require_matching_identity(installed_new, {
                "status": "ok", "identity": installed_old})

    def test_same_data_directory_is_same_instance(self):
        """身份由数据位置唯一决定：同一工作区 ⇒ 同一实例号。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            a = build_identity(Path(directory) / "p1", workspace)
            b = build_identity(Path(directory) / "p2", workspace)
            self.assertEqual(a["instance_id"], b["instance_id"])
            self.assertEqual(a["instance_id"], a["workspace_id"])

    def test_different_workspace_gives_different_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a = build_identity(root / "project", root / "ws-a")
            b = build_identity(root / "project", root / "ws-b")
            self.assertNotEqual(a["instance_id"], b["instance_id"])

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
