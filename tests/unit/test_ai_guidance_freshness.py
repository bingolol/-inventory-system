"""给 AI 的指引只说真实存在的东西。

钉住三条：
1. 引导词和技能手册点名的工具必须在工具清单里，也不再指路到已关闭的 HTTP 接口；
2. 命令层、服务层回给 AI 的下一步指引写工具名，不写 HTTP 路径（AI 侧 HTTP 写通道
   已关闭，照着路径走只会撞墙）；
3. 不可逆操作的确认闸在手册里有完整走法：查状态的工具、令牌、界面确认缺一不可。
"""
import ast
import re
from pathlib import Path

from mcp_server import prompts
from mcp_server.tools import TOOL_TEMPLATES

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / ".agents" / "skills" / "finance-agent"
BACKEND_HINT_DIRS = ("commands", "services")

TOOL_VERBS = (
    "get|list|create|declare|reverse|upload|update|save|preview|execute|delete|cancel|"
    "return|adjust|approve|repay|allocate|dispose|depreciate|switch|certify|transfer|"
    "confirm|decide|export|attach|review|record|recognize|revert|apply|extract"
)
TOOL_LIKE = re.compile(rf"\b(?:{TOOL_VERBS})_[a-z][a-z_]*")
HTTP_PATH = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+/api/[\w\-{}/.\[\]*]*")
# 长得像工具名、但不是工具的返回字段
NOT_TOOLS = {"confirm_token", "preview_token"}


def _tool_names():
    return {item["name"] for item in TOOL_TEMPLATES}


def _stale_tool_names(text):
    return sorted(set(TOOL_LIKE.findall(text)) - _tool_names() - NOT_TOOLS)


def _skill_texts():
    return [SKILL_DIR / "SKILL.md", *sorted((SKILL_DIR / "references").glob("*.md"))]


def _rendered_prompts():
    """把每个引导模板按 AI 实际读到的样子渲染出来。"""
    texts = []
    for template in prompts.PROMPT_TEMPLATES:
        arguments = {"period": "2025-10"}
        for item in template["arguments"]:
            arguments.setdefault(item["name"], "2025-10-01")
        for message in prompts.get_prompt(template["name"], arguments)["messages"]:
            texts.append((template["name"], message["content"]["text"]))
    return texts


def test_引导词点名的工具都在工具清单里():
    stale = {name: _stale_tool_names(text) for name, text in _rendered_prompts()}

    assert {name: names for name, names in stale.items() if names} == {}


def test_引导词讲清确认闸与开工选账本():
    overview = prompts._system_overview({"account_id": 1}, {})["messages"][1]["content"]["text"]

    for needle in ("get_connection_context", "set_current_account", "get_enums",
                   "get_pending_confirmations", "confirm_token", "pending_confirmation"):
        assert needle in overview, needle


def test_月结引导的阻断项说法与工具契约一致():
    text = prompts.get_prompt("guide_month_close", {"period": "2025-10"})["messages"][1]["content"]["text"]

    # force 是冲红重做，不是跳过检查；未结转项目走的是 require_confirm 确认步
    assert "不是跳过检查" in text
    assert "require_confirm=False" in text
    assert "dry_run=True" in text


def test_技能资料不指路到HTTP接口():
    offenders = [f"{path.name}: {match.group(0)}"
                 for path in _skill_texts() for match in HTTP_PATH.finditer(path.read_text(encoding="utf-8"))]

    assert offenders == [], offenders


def test_技能资料点名的工具都在工具清单里():
    stale = {path.name: _stale_tool_names(path.read_text(encoding="utf-8"))
             for path in _skill_texts()}

    assert {name: names for name, names in stale.items() if names} == {}


def test_技能主文件讲清确认闸的完整走法():
    text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")

    assert "get_pending_confirmations" in text
    assert "confirm_token" in text
    assert "pending_confirmation" in text
    # 口头同意不等于界面点过确认
    assert "界面点过才算" in text


def _docstring_constants(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = node.body[0] if node.body else None
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                found.add(id(first.value))
    return found


def _http_paths_in_code(tree):
    """命令层、服务层的字符串里出现的 HTTP 路径；模块与函数的说明文字不算。

    这两层同时服务网页与 MCP，回给 AI 的下一步指引写成路径，AI 照着走只会撞墙。
    """
    found = []
    docstrings = _docstring_constants(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings):
            continue
        for match in HTTP_PATH.finditer(node.value):
            found.append(match.group(0))
    return found


def test_扫描器能抓到字符串里的接口路径且放过说明文字():
    sample = '''
def handler():
    """旧入口说明：网页走 POST /api/legacy，这里只留作对照。"""
    raise BusinessError(code=1, data={"details": "x"},
        ai_instruction=f"STOP_RETRYING. 请调用 POST /api/personal-advances/{{aid}}/repay。")
    summary = ("费用已创建。如需付款，请调用 POST /api/payments")
    other = "偿还走 repay_personal_advance"
'''
    assert sorted(_http_paths_in_code(ast.parse(sample))) == [
        "POST /api/payments", "POST /api/personal-advances/{aid}/repay"]


def test_命令层与服务层的字符串不写接口路径():
    offenders = {}
    for folder in BACKEND_HINT_DIRS:
        base = REPO_ROOT / "backend" / folder
        for path in sorted(base.rglob("*.py")):
            hits = _http_paths_in_code(ast.parse(path.read_text(encoding="utf-8")))
            if hits:
                offenders[path.relative_to(base).as_posix()] = hits

    assert offenders == {}, offenders
