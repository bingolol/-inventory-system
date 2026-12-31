"""在独立子进程和临时工作区调用真实HTTP入口，不运行应用启动迁移。"""

from pathlib import Path
import subprocess
import sys
import unittest
from test_support.runtime import OwnedTestWorkspace


class HttpConnectionTests(unittest.TestCase):
    def test_wrong_instance_cannot_reach_business_write(self):
        with OwnedTestWorkspace() as runtime:
            result = subprocess.run(
                [sys.executable, "-c", """
from fastapi.testclient import TestClient
from main import app
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
response = client.post('/api/products', json={}, headers={
    'X-Instance-ID': 'other-instance', 'X-Account-ID': '11', 'X-Operator': 'user',
})
assert response.status_code == 409, response.text
assert response.json()['error']['code'] == 'INSTANCE_MISMATCH'
error = response.json()['error']
assert set(error) == {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'}
assert error['action'] == 'user_select'
assert error['ai_instruction']
assert identity['protocol_version'] == 2
assert identity['restore_epoch']
assert identity['instance_id'] != identity['workspace_id']
"""],
                cwd=Path(__file__).resolve().parents[2],
                env={**runtime.environment(),
                     "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "backend"),
                     "PYTHONIOENCODING": "utf-8"},
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
