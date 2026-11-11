"""在进程内HTTP测试中核对测试身份并绑定实例，不改动业务权限。"""

from fastapi.testclient import TestClient
from instance_identity import get_runtime_identity, require_matching_identity
import workspace


class IsolatedTestClient(TestClient):
    """隔离实例的进程内客户端，默认附带真实登录令牌。

    token_provider 传 False 可关闭自动令牌（用于验证未登录/坏令牌的负向用例）。
    /api/auth/* 不注入令牌：认证域用例自己决定用谁的身份，避免夹具掩盖登录语义。
    """

    def __init__(self, app, *args, token_provider=None, **kwargs):
        run_id = workspace.get_test_run_id()
        if not run_id:
            raise RuntimeError('HTTP测试客户端缺少隔离运行身份。')
        super().__init__(app, *args, **kwargs)
        if token_provider is None:
            token_provider = 'auto'
        self._token_provider = token_provider or None
        response = self.get('/api/health')
        response.raise_for_status()
        payload = response.json()
        require_matching_identity(get_runtime_identity(), payload)
        if payload.get('test_run_id') != run_id:
            raise RuntimeError('HTTP测试客户端连接了其他运行实例。')
        self.headers['X-Instance-ID'] = payload['identity']['instance_id']

    def _provider_headers(self, explicit_headers):
        provider = self._token_provider
        if provider == 'auto':
            # AI 通道使用服务账号，operator 记 'ai'；其余请求用测试管理员，
            # 与生产一致：日志里的操作人来自登录身份，不是调用方自报的 X-Operator。
            from test_support.auth import TEST_AI_USERNAME, TEST_ADMIN_USERNAME, test_auth_headers
            operator = (explicit_headers.get('X-Operator') or self.headers.get('X-Operator') or '').lower()
            username = TEST_AI_USERNAME if operator == 'ai' else TEST_ADMIN_USERNAME
            return test_auth_headers(username=username)
        if provider is None:
            return {}
        return provider() or {}

    def request(self, method, url, *args, **kwargs):
        path = str(url)
        if not path.startswith(('/api/auth/', '/api/health', '/api/enums', '/api/bootstrap/')):
            headers = dict(kwargs.pop('headers', None) or {})
            for name, value in self._provider_headers(headers).items():
                headers.setdefault(name, value)
            kwargs['headers'] = headers
        return super().request(method, url, *args, **kwargs)
