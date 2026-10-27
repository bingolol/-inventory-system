"""集成测试：运行 docs/操作/模板/verify_all_templates.py 验证全部 20 个业务模板

本测试通过 subprocess 调用现有的模板验证脚本，避免重复维护两份相同逻辑。
前置条件：后端服务已启动在 http://127.0.0.1:8000（或 TEMPLATE_BASE_URL 指定地址）。
CI 建议：先启动测试服务器，再执行 pytest tests/integration/test_operation_templates.py。
"""
import os
import subprocess
import sys
import time

import pytest
import requests
import json
from pathlib import Path
from backend.instance_identity import require_matching_identity


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get('INVENTORY_E2E_MANIFEST'), reason="模板回放需要自建服务的隔离运行清单")
def test_operation_templates():
    """端到端跑通 20 个业务模板。"""
    manifest = json.loads(Path(os.environ['INVENTORY_E2E_MANIFEST']).read_text(encoding='utf-8'))
    marker = json.loads((Path(manifest['workspace']) / '.inventory-test-workspace.json').read_text(encoding='utf-8'))
    assert marker == {'run_id': manifest['run_id'], 'root': str(Path(manifest['workspace']).resolve())}
    response = requests.get(manifest['backend_url'] + '/api/health', timeout=3)
    response.raise_for_status()
    health = response.json()
    require_matching_identity(manifest['identity'], health)
    assert health.get('test_run_id') == manifest['run_id'], '服务不属于本次测试'
    script = os.path.join(
        os.path.dirname(__file__), "..", "..", "docs", "操作模板", "verify_all_templates.py"
    )
    script = os.path.abspath(script)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env['INVENTORY_API_BASE'] = manifest['backend_url']
    env['INVENTORY_INSTANCE_ID'] = manifest['identity']['instance_id']

    result = subprocess.run(
        [sys.executable, script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )

    print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)

    assert result.returncode == 0, (
        f"模板集成测试失败（exit={result.returncode}）\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
