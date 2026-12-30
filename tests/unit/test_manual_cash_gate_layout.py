"""手工现金写入闸的调用点布局（语法树冻结清单）。

口径只在 services.manual_cash_policy.require_manual_cash_writes_enabled 一处定义；
调用点分两类，增删都要同步改下面的冻结清单：
- 入口闸：命令处理器第一行（HTTP 与 MCP 共用），一个入口一处；
  MCP 工具层只有「预演也要停」的入口才另调一次。
- 通用兜底：冲红凭证的原凭证含库存现金分录（finance_integration.reverse_journal）、
  任何凭证的分录碰库存现金（engine_journal.JournalEngine.post）。
中间层不按「来源类型是现金流」单独设闸，所以 reverse_journal 只允许出现一次。
"""
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = "require_manual_cash_writes_enabled"

FROZEN_CALL_SITES = (
    ("backend/commands/finance_commands.py", "_validate_manual_cash_disabled"),
    ("backend/commands/finance_commands.py", "CreateCashFlowTransactionHandler.handle"),
    ("backend/commands/finance_commands.py", "CreateOpeningBalanceHandler.handle"),
    ("backend/commands/finance_commands.py", "CreateOpeningBalanceHandler.handle"),
    ("backend/commands/finance_commands.py", "DeleteCashFlowTransactionHandler.handle"),
    ("backend/commands/finance_commands.py", "ReverseCashFlowTransactionHandler.handle"),
    ("backend/commands/finance_commands.py", "ReverseJournalHandler.handle"),
    ("backend/commands/finance_commands.py", "UpdateCashFlowTransactionHandler.handle"),
    ("backend/commands/project_commands.py", "CreateProjectCostEntryHandler.handle"),
    ("backend/commands/reversal_ops.py", "reverse_single_payment"),
    ("backend/commands/reversal_ops.py", "reverse_single_receipt"),
    ("backend/engine_journal.py", "JournalEngine.post"),
    ("backend/finance_integration.py", "reverse_journal"),
    ("mcp_server/tools.py", "_create_cash_flow_prepare"),
    ("mcp_server/tools.py", "_create_project_cost_entry_prepare"),
)


def _gate_call_sites():
    """按语法树找闸函数的全部调用点，回 (文件, 所在的类.方法或函数)。"""
    sites = []
    for base in ("backend", "mcp_server"):
        for path in sorted((REPO_ROOT / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))

            def visit(node, owners):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    owners = owners + [node.name]
                if isinstance(node, ast.Call):
                    func = node.func
                    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                    if name == GATE:
                        sites.append((relative, ".".join(owners) or "<module>"))
                for child in ast.iter_child_nodes(node):
                    visit(child, owners)

            visit(tree, [])
    return sorted(sites)


def test_gate_call_sites_match_frozen_layout():
    actual = _gate_call_sites()
    assert actual == sorted(FROZEN_CALL_SITES), (
        "手工现金写入闸的调用点变了：新增入口闸要确认一个入口只放一处，"
        "删除入口闸要有对应的停用决定。实际与冻结清单的差异："
        f"多出 {sorted(set(actual) - set(FROZEN_CALL_SITES))}；"
        f"缺少 {sorted(set(FROZEN_CALL_SITES) - set(actual))}")


def test_reverse_journal_has_no_source_type_gate():
    """凭证公共入口不按「来源类型是现金流」设闸：冲红的入口闸在命令层。"""
    source = (REPO_ROOT / "backend" / "finance_integration.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "reverse_journal")
    cash_flow_compares = [
        node for node in ast.walk(func)
        if isinstance(node, ast.Compare)
        and any(isinstance(child, ast.Attribute) and child.attr == "CASH_FLOW"
                for child in ast.walk(node))
    ]
    assert cash_flow_compares == [], "reverse_journal 里又出现了按现金流来源类型的判断"
