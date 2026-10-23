"""由外层隔离验证进程运行，也可随普通测试执行。"""

import os
from pathlib import Path


def test_collection_uses_owned_workspace():
    import workspace
    root = Path(workspace.get_workspace_root()).resolve()
    control = os.environ.get("ISOLATION_CONTROL_DIRECTORY")
    if control:
        assert root != Path(control).resolve(), "测试沿用了外部业务工作区"
    assert os.environ.get("INVENTORY_TEST_RUN_ID"), "测试缺少本次运行身份"
    assert (root / ".inventory-test-workspace.json").is_file()
