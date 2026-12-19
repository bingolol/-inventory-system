"""桌面版无控制台启动的流保护。

PyInstaller 的 console=False 产物里 sys.stdout / sys.stderr 是 None。
backend/main.py 在模块顶层就用 sys.stdout.buffer 包 UTF-8 StreamHandler，
launcher 若先 `from main import ...` 再补流，双击图标必然 AttributeError，
用户只看到「启动超时」。

两条一起钉：顺序（先补流再 import）与行为（补流后 main 能导入）。
"""
import ast
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = REPO_ROOT / "launcher.py"
BACKEND = REPO_ROOT / "backend"


def _run_backend_body():
    tree = ast.parse(LAUNCHER.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "run_backend":
            body = list(node.body)
            # 首条可能是 docstring（ast.Expr + ast.Constant）
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]
            return body
    raise AssertionError("launcher.py 里找不到 run_backend")


def test_run_backend_先补流再导入后端():
    body = _run_backend_body()
    first = body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call), (
        "run_backend 的第一条语句必须是补流调用，否则 import main 先崩")
    callee = first.value.func
    assert isinstance(callee, ast.Name) and callee.id == "_ensure_std_streams", (
        f"run_backend 第一条语句应为 _ensure_std_streams()，实际是 {ast.dump(first)[:80]}")

    main_import = next(
        (i for i, stmt in enumerate(body)
         if isinstance(stmt, ast.ImportFrom) and stmt.module == "main"),
        None,
    )
    assert main_import is not None, "run_backend 应导入 main"
    assert main_import > 0, "补流必须排在 import main 之前"


def test_补流后无控制台也能导入后端():
    workspace = tempfile.mkdtemp(prefix="inventory-stdstreams-")
    code = textwrap.dedent(
        f"""
        import sys
        _real_out, _real_err = sys.stdout, sys.stderr
        sys.stdout = None
        sys.stderr = None
        sys.path.insert(0, {str(REPO_ROOT)!r})
        sys.path.insert(0, {str(BACKEND)!r})
        import launcher
        launcher._ensure_std_streams()
        import main
        assert sys.stdout is not None and sys.stderr is not None
        sys.stdout, sys.stderr = _real_out, _real_err
        print("STREAMS_OK")
        """
    )
    env = dict(os.environ, INVENTORY_WORKSPACE=workspace)
    env.pop("INVENTORY_TEST_MODE", None)
    env.pop("INVENTORY_TEST_RUN_ID", None)
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
    finally:
        import shutil
        shutil.rmtree(workspace, ignore_errors=True)
    assert result.returncode == 0, (
        "无控制台导入后端失败（双击版会只报启动超时）：\n"
        + (result.stdout or "") + (result.stderr or ""))
    assert "STREAMS_OK" in (result.stdout or ""), result.stdout
