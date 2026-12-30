"""Parameters for real MCP stdio subprocesses sharing an owned pytest fixture DB."""

from pathlib import Path
import sys

from mcp import StdioServerParameters


def isolated_mcp_parameters(db, authenticated_headers, tmp_path):
    """Use the real initialized server under the validated synthetic test identity.

    Integration fixtures keep their physical SQLite file inside the owned
    workspace's temporary directory. No real workspace, seal or business
    authority is changed. A new subprocess still authenticates and selects a
    ledger through the server's public tools.
    """
    from workspace import get_test_run_id, get_workspace_root

    run_id = get_test_run_id()
    root = Path(get_workspace_root()).resolve()
    path = Path(db.get_bind().url.database).resolve()
    if not run_id or not Path(tmp_path).resolve().is_relative_to(root):
        raise RuntimeError("独立助手复现缺少当前测试工作区身份")
    if (not path.is_relative_to(root / "tmp") or not path.name.startswith("test_integration_")
            or not path.is_file()):
        raise RuntimeError("只允许同一自有工作区的集成测试数据库")
    authorization = authenticated_headers["Authorization"]
    if not authorization.startswith("Bearer ") or not authorization[7:]:
        raise RuntimeError("独立助手缺少真实合成登录凭据")

    # The subprocess uses the same physical test DB, rather than copying it;
    # all trigger, command, identity and audit enforcement stays in server.main.
    boot = """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, 'backend')
import workspace
root = Path(workspace.get_workspace_root()).resolve()
path = Path(sys.argv[1]).resolve()
if (not workspace.get_test_run_id() or not path.is_relative_to(root / 'tmp')
        or not path.name.startswith('test_integration_') or not path.is_file()):
    raise RuntimeError('独立助手测试数据库所有权不匹配')
workspace.get_db_path = lambda: str(path)
from mcp_server import server
asyncio.run(server.main())
"""
    return StdioServerParameters(
        command=sys.executable, args=["-B", "-c", boot, str(path)],
        cwd=str(Path(__file__).resolve().parents[1]),
        env={"INVENTORY_WORKSPACE": str(root), "INVENTORY_TEST_MODE": "1",
             "INVENTORY_TEST_RUN_ID": run_id,
             "INVENTORY_MCP_ACCESS_TOKEN": authorization[7:],
             "INVENTORY_MCP_PAIRING_ID": "", "MCP_ACCOUNT_ID": "",
             "MCP_INSTANCE_ID": "", "MCP_LEDGER_UID": "", "PYTHONUTF8": "1"},
    )
