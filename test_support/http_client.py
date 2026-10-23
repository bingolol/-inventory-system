"""在进程内HTTP测试中核对测试身份并绑定实例，不改动业务权限。"""

from fastapi.testclient import TestClient
from instance_identity import get_runtime_identity, require_matching_identity
import workspace


class IsolatedTestClient(TestClient):
    def __init__(self, app, *args, **kwargs):
        run_id = workspace.get_test_run_id()
        if not run_id:
            raise RuntimeError('HTTP测试客户端缺少隔离运行身份。')
        super().__init__(app, *args, **kwargs)
        response = self.get('/api/health')
        response.raise_for_status()
        payload = response.json()
        require_matching_identity(get_runtime_identity(), payload)
        if payload.get('test_run_id') != run_id:
            raise RuntimeError('HTTP测试客户端连接了其他运行实例。')
        self.headers['X-Instance-ID'] = payload['identity']['instance_id']
