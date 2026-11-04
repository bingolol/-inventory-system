"""#198 删库脚本的工作区护栏与二次确认

脚本第一步是 os.remove(DB_PATH)，而 DB_PATH 跟随 INVENTORY_WORKSPACE：
未设时落回 backend/（真实账本），设错时落在任意目录。护栏必须在删之前拦住。
验证只走「拒绝启动」与「guard 函数」两条路径，绝不执行删库本体。
"""
import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
SCRIPT = BACKEND_DIR / "scripts" / "qiaoyou_sim" / "reset_and_run_all.py"

# 独立模拟目录名标记，与脚本常量对齐
PROD_LIKE = "qiaoyou-ledger"


def _load_guard_module():
    spec = importlib.util.spec_from_file_location("repro_reset_198", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def guard_module():
    return _load_guard_module()


def _run_script(workspace: str | None) -> subprocess.CompletedProcess:
    """以「生产环境」身份启动脚本：剔除 pytest 注入的测试标记，让护栏自己判断。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("INVENTORY_TEST_MODE", "INVENTORY_TEST_RUN_ID", "INVENTORY_WORKSPACE")
    }
    if workspace is not None:
        env["INVENTORY_WORKSPACE"] = workspace
    env["PYTHONPATH"] = str(BACKEND_DIR)
    # 子进程输出含中文：GBK 控制台会把捕获流解码成 None，一律显式按 UTF-8 取
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-m", "scripts.qiaoyou_sim.reset_and_run_all"],
        cwd=str(BACKEND_DIR), env=env, capture_output=True, timeout=180,
        encoding="utf-8", errors="replace",
        input="",
    )
    return result


class TestSubprocessRefusal:
    """AC：未设 INVENTORY_WORKSPACE 与指向真实账本目录两种情形都拒绝启动。"""

    def test_refuses_without_workspace_env(self, guard_module):
        result = _run_script(None)

        assert result.returncode != 0, f"未设工作区竟然启动成功：{result.stdout}"
        assert guard_module.GUARD_PREFIX in (result.stderr + result.stdout)
        assert "INVENTORY_WORKSPACE" in (result.stderr + result.stdout)

    def test_refuses_prod_like_workspace_and_keeps_db(self, guard_module, tmp_path):
        prod_like = tmp_path / PROD_LIKE
        prod_like.mkdir()
        db_file = prod_like / "inventory.db"
        db_file.write_bytes(b"not-a-real-ledger")

        result = _run_script(str(prod_like))

        combined = result.stderr + result.stdout
        assert result.returncode != 0, f"生产样式工作区竟然启动成功：{combined}"
        assert guard_module.GUARD_PREFIX in combined
        assert db_file.read_bytes() == b"not-a-real-ledger", "护栏失守，库文件被动过"
        assert "删除数据库" not in combined, "拒绝前不得进入删库步骤"


class TestWorkspaceGuardRule:
    """guard 判据本身：仓库内目录即使名字带 test 也要拒。"""

    def test_repo_internal_workspace_refused(self, guard_module, monkeypatch):
        inside_repo = BACKEND_DIR / "tests_sim_ws"
        monkeypatch.setenv("INVENTORY_WORKSPACE", str(inside_repo))

        with pytest.raises(SystemExit) as exc:
            guard_module.assert_safe_workspace()
        assert "仓库目录内" in str(exc.value)

    def test_missing_env_refused(self, guard_module, monkeypatch):
        monkeypatch.delenv("INVENTORY_WORKSPACE", raising=False)

        with pytest.raises(SystemExit) as exc:
            guard_module.assert_safe_workspace()
        assert "INVENTORY_WORKSPACE" in str(exc.value)

    def test_independent_sim_workspace_admitted(self, guard_module, monkeypatch, tmp_path):
        sim_ws = tmp_path / "inventory-sim-ws"
        monkeypatch.setenv("INVENTORY_WORKSPACE", str(sim_ws))

        assert guard_module.assert_safe_workspace() == sim_ws.resolve()


class TestDestructiveConfirmation:
    """删库二次确认：非交互必须有 --yes。"""

    def test_non_interactive_without_yes_refused(self, guard_module, monkeypatch):
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))

        with pytest.raises(SystemExit) as exc:
            guard_module.confirm_destructive(assume_yes=False)
        assert "--yes" in str(exc.value)

    def test_yes_flag_passes(self, guard_module):
        assert guard_module.confirm_destructive(assume_yes=True) is None


class TestNoHardcodedCredential:
    """口令不得留在源码里，也不得打印。"""

    def test_source_has_no_plaintext_password(self):
        source = SCRIPT.read_text(encoding="utf-8")

        assert "test123456" not in source
        assert "QIAOYOU_ADMIN_PASSWORD" in source

    def test_password_env_missing_refused(self, guard_module, monkeypatch):
        monkeypatch.delenv("QIAOYOU_ADMIN_PASSWORD", raising=False)

        with pytest.raises(SystemExit) as exc:
            guard_module.create_account_and_admin()
        assert "QIAOYOU_ADMIN_PASSWORD" in str(exc.value)
