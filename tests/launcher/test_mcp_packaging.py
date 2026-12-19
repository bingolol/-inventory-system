"""MCP 独立可执行文件的打包清单（运行时动态导入的模块不能漏）。

tools.py 用 importlib.import_module("routers.recurring_expenses") 和按名字取
schemas 模型，模块名是运行时拼的字符串，PyInstaller 的静态分析扫不到。
漏收的表现不是构建失败，而是构建全绿、MCP 进程一启动就 ModuleNotFoundError，
AI 工具只看到一个连不上的 server。

两条一起钉：
1. spec 必须显式收集 routers / schemas；
2. collect_submodules 依赖 sys.path——spec 里必须先加入 backend，否则收集结果
   是空列表，测试 1 看着写对了也照样漏。
"""
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC = REPO_ROOT / "mcp_server.spec"
BACKEND = REPO_ROOT / "backend"


def _spec_text():
    return SPEC.read_text(encoding="utf-8")


def test_spec收集运行时动态导入的后端包():
    spec = _spec_text()
    assert "collect_submodules('routers')" in spec, (
        "mcp_server.spec 必须收集 routers：tools.py 用 importlib.import_module 取"
        "routers.recurring_expenses 的请求模型，静态分析扫不到，漏收则 MCP 启动即崩")
    assert "collect_submodules('schemas')" in spec, (
        "mcp_server.spec 必须收集 schemas：tools.py 按模块名动态取 schema 模型")


def test_spec在收集前把backend加入搜索路径():
    spec = _spec_text()
    assert "sys.path.insert(0, BACKEND)" in spec or "sys.path.append(BACKEND)" in spec, (
        "collect_submodules 按 sys.path 找包，不把 backend 加进去会静默收集到空列表，"
        "打包照样成功但运行时缺模块")
    positions = [spec.index(marker) for marker in
                 ("sys.path.insert(0, BACKEND)", "sys.path.append(BACKEND)") if marker in spec]
    assert positions, "sys.path 加入 backend 的语句没找到"
    insert_at = min(positions)
    collect_at = spec.index("collect_submodules('routers')")
    assert insert_at < collect_at, "sys.path 必须先于 collect_submodules('routers') 生效"


def test_动态导入的模块在backend里真实存在():
    """把 tools.py 里写死的动态模块名逐个解析，确认不是笔误。"""
    source = (REPO_ROOT / "mcp_server" / "tools.py").read_text(encoding="utf-8")
    names = set(re.findall(r'import_module\("([a-zA-Z_][\w.]*)"\)', source))
    names |= set(re.findall(r'_project_model_from\("([a-zA-Z_][\w.]*)"', source))
    assert names, "没扫到任何动态导入，护栏可能已失效"

    code = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        f"names = {sorted(names)!r}\n"
        "missing = []\n"
        "for name in names:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except Exception as error:\n"
        "        missing.append(f'{name}: {type(error).__name__}: {error}')\n"
        "print('MISSING=' + '|'.join(missing))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    assert result.returncode == 0, (result.stdout or "") + (result.stderr or "")
    line = next((l for l in (result.stdout or "").splitlines() if l.startswith("MISSING=")), "")
    assert line == "MISSING=", f"动态导入的模块名解析不到：{line}"
