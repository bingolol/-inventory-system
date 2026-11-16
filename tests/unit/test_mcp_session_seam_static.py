"""MCP 会话接缝的静态判据（#322 候选③）：工具层不得自己开数据库会话。

本文件只做 AST 扫描，零数据库依赖，因此留在单元层。

会话、事务、写权限的**行为**验证（commit / rollback / close、审计 operator）
在 tests/integration/test_mcp_session_seam.py：那些判据必须跑真实 Session 才有意义，
用 mock 掉会话就等于没测。

判据拦的不是「写法不好看」，而是工具层重新长出一条绕过派发入口、
自己管事务与写权限的通路。这是本票完成与否的机械判据。
"""
import ast
from pathlib import Path

TOOLS_PATH = Path(__file__).resolve().parents[2] / "mcp_server" / "tools.py"


def _session_local_calls(tree):
    """函数体内出现的 SessionLocal( 调用，返回 [(函数名, 行号)]。"""
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                func = sub.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                if name == "SessionLocal":
                    offenders.append((node.name, sub.lineno))
    return offenders


def test_工具层不再自己开数据库会话():
    """mcp_server/tools.py 的函数体里 SessionLocal( 必须是 0 处。

    会话、事务、写权限一律由 tool_dispatcher 的三个入口负责；工具只做入参转换
    与结果整形。出现第二处即意味着有人重新绕开派发入口自己管事务。
    """
    tree = ast.parse(TOOLS_PATH.read_text(encoding="utf-8"))
    offenders = _session_local_calls(tree)
    assert offenders == [], (
        f"mcp_server/tools.py 函数体内仍有自开会话: {offenders}；"
        "请改用 tool_dispatcher.run_readonly / run_write / execute_command")


def _write_perm_calls(tree):
    """扫函数体内的写权限设置调用，返回 [(函数名, 行号)]。"""
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute) and sub.attr in {
                    "_request_write_perm", "set_maintenance_mode"}:
                offenders.append((node.name, sub.lineno))
    return offenders


def test_工具层不直接设写权限():
    """写权限 contextvar 也只能在派发入口里设，工具层不得碰。

    与上一条同源：自开会话 + 自己设写权限是同一套绕过动作的两半，
    只钉一半会漏掉「用别人给的 db 但自己提权」这种形态。
    """
    tree = ast.parse(TOOLS_PATH.read_text(encoding="utf-8"))
    offenders = _write_perm_calls(tree)
    assert offenders == [], (
        f"mcp_server/tools.py 函数体内仍在直接设置写权限: {offenders}；"
        "写权限只由 tool_dispatcher 的 run_write / execute_command 负责")


def test_写权限钉子能抓住真实形状():
    """负样例：把 `db._request_write_perm` 加回函数体，扫描器必须报红。

    原文件只有 `_session_local_calls` 有负样例自证，`_request_write_perm`
    这条判据若写错（例如节点类型判断失效），永远报绿而无人知道。
    """
    sample = ast.parse(
        "def tool(db, arguments):\n"
        "    db._request_write_perm(True)\n"
        "    return db\n"
    )
    assert _write_perm_calls(sample) == [("tool", 2)]


def test_防回归钉子能抓住真实形状():
    """负样例：把 SessionLocal( 加回函数体，扫描器必须报红（自证判据有效）。"""
    sample = ast.parse(
        "def tool(arguments):\n"
        "    from database import SessionLocal\n"
        "    db = SessionLocal()\n"
        "    return db\n"
    )
    assert _session_local_calls(sample) == [("tool", 3)]


def test_防回归钉子不误报模块级导入():
    """正样例：模块级 import 不算「函数体内自开会话」，不能误报。

    这条防的是判据过度收紧：把导入也判红会逼人写 inline import，
    那是另一种形式的绕过。
    """
    sample = ast.parse(
        "from database import SessionLocal\n"
        "\n"
        "def tool(arguments):\n"
        "    return arguments\n"
    )
    assert _session_local_calls(sample) == []
