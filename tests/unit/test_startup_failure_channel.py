"""启动硬约束失败的可诊断通道（#204）

票面验收项：「启动硬约束所需扫描器已移入后端包并在打包产物内可达；校验失败在桌面版
表现为可诊断错误，不再是后台线程退出导致的启动超时。」

桌面版跑的是 `python launcher.py`：后端在 daemon 线程里，线程里 `sys.exit(1)` 打不断
主线程的 `wait_for_server(30s)`，用户只能看到「后端服务启动超时」+ 桌面崩溃报告里
一句没有信息量的话。现在多一根信道：后端把真实原因写进工作区 `startup_error.txt`，
launcher 超时后把它并进崩溃报告。

运行：pytest tests/unit/test_startup_failure_channel.py -v
"""
import os

import pytest


@pytest.fixture
def isolated_workspace(tmp_path, monkeypatch):
    """把工作区指到 tmp，避免测试碰到真实 backend/inventory.db 所在目录。"""
    monkeypatch.setenv("INVENTORY_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("INVENTORY_TEST_MODE", raising=False)
    monkeypatch.delenv("INVENTORY_TEST_RUN_ID", raising=False)
    return tmp_path


def test_扫描器由后端包自己提供(isolated_workspace):
    """main.py 不再用 ../tests/... 相对路径读扫描器：打包产物里没有 tests/"""
    import main
    import truth_source_scanner
    from pathlib import Path

    assert main._load_truth_source_scanner() is truth_source_scanner
    scanner_file = Path(truth_source_scanner.__file__).resolve()
    assert scanner_file.parent.name == "backend", f"扫描器不在后端包内: {scanner_file}"


def test_硬约束失败原因写进工作区(isolated_workspace):
    import main
    import workspace

    main._record_startup_failure(
        "真相源扫描器加载失败：ImportError: no module named truth_source_scanner",
        "修法：确认 backend/truth_source_scanner.py 存在且能被 import")

    path = workspace.get_startup_error_path()
    assert os.path.exists(path), f"失败原因没落盘: {path}"
    content = open(path, encoding="utf-8").read()
    assert "扫描器加载失败" in content and "修法" in content


def test_launcher超时会带上后端写下的真因(isolated_workspace):
    """launcher 侧的取回逻辑：有原因就报原因，没有就明确说「不是判据拦的」"""
    import launcher
    import main
    import workspace

    assert launcher._read_startup_failure() == "", "上一轮的失败记录要能被清掉"
    launcher._clear_startup_failure()

    main._record_startup_failure("真相源硬约束发现 3 处 ERROR 违规，拒绝启动", "TS02 ...")
    reason = launcher._read_startup_failure()
    assert "3 处 ERROR 违规" in reason

    launcher._clear_startup_failure()
    assert not os.path.exists(workspace.get_startup_error_path()), "清理必须真的删掉旧记录"
    assert launcher._read_startup_failure() == ""
