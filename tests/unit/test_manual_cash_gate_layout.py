"""手工现金写入闸的调用点布局（语法树冻结清单）。

口径只在 services.manual_cash_policy.require_manual_cash_writes_enabled 一处定义；
项目归集经唯一条件 helper 共享同一闸，入口、重放、预演与实际影响规划均须覆盖。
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
PROJECT_GATE = "_require_project_cost_channel"

FROZEN_CALL_SITES = (
    ("backend/commands/manual_cash_flow_commands.py", "_validate_manual_cash_disabled"),
    ("backend/commands/manual_cash_flow_commands.py", "CreateCashFlowTransactionHandler.handle"),
    ("backend/commands/opening_balance_commands.py", "CreateOpeningBalanceHandler.handle"),
    ("backend/commands/opening_balance_commands.py", "CreateOpeningBalanceHandler.handle"),
    ("backend/commands/manual_cash_flow_commands.py", "DeleteCashFlowTransactionHandler.handle"),
    ("backend/commands/manual_cash_flow_commands.py", "ReverseCashFlowTransactionHandler.handle"),
    ("backend/commands/journal_reversal_commands.py", "ReverseJournalHandler.handle"),
    ("backend/commands/manual_cash_flow_commands.py", "UpdateCashFlowTransactionHandler.handle"),
    ("backend/services/project_reads.py", "_require_project_cost_channel"),
    # 实际影响规划在 handler 之前解析原始收付款；无真实资金同样必须拒绝。
    ("backend/commands/impact_cash_reverse.py", "_original_source"),
    ("backend/commands/reversal_ops.py", "reverse_single_payment"),
    ("backend/commands/reversal_ops.py", "reverse_single_receipt"),
    ("backend/engine_journal.py", "JournalEngine.post"),
    ("backend/finance_integration.py", "reverse_journal"),
    ("mcp_server/tools.py", "_create_cash_flow_prepare"),
    ("mcp_server/tools.py", "_create_project_cost_entry_prepare"),
)


FROZEN_PROJECT_GATE_CALL_SITES = (
    ("backend/commands/impact_project_cost.py", "_prior"),
    ("backend/services/project_reads.py", "existing_unpaid_outsource"),
    ("backend/commands/project_commands.py", "CreateProjectCostEntry.replay_if_already_applied"),
    ("backend/services/project_reads.py", "prepare_project_cost"),
    ("backend/commands/project_commands.py", "CreateProjectCostEntryHandler.handle"),
)


def _gate_call_sites(gate=GATE, root=REPO_ROOT):
    """按语法树找闸函数的全部调用点，回 (文件, 所在的类.方法或函数)。"""
    sites = []
    for base in ("backend", "mcp_server"):
        for path in sorted((root / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))

            def visit(node, owners):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    owners = owners + [node.name]
                if isinstance(node, ast.Call):
                    func = node.func
                    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                    if name == gate:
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



def test_project_gate_calls_match_all_actual_entrypoints():
    # 保留原 API handler、规划 helper 的门禁，另外冻结重放和只读原次入口。
    assert _gate_call_sites(PROJECT_GATE) == sorted(FROZEN_PROJECT_GATE_CALL_SITES)


def test_unique_policy_and_project_gate_definition():
    definitions = {GATE: [], PROJECT_GATE: []}
    for base in ("backend", "mcp_server"):
        for path in sorted((REPO_ROOT / base).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in definitions:
                    definitions[node.name].append(path.relative_to(REPO_ROOT).as_posix())
    assert definitions == {
        GATE: ["backend/services/manual_cash_policy.py"],
        PROJECT_GATE: ["backend/services/project_reads.py"],
    }


def test_gate_audit_detects_missing_duplicate_and_unexpected_calls(tmp_path):
    backend = tmp_path / "backend"
    backend.mkdir()
    src = backend / "example.py"
    frozen = [("backend/example.py", "Handler.handle"),
              ("backend/example.py", "prepare")]
    src.write_text("class Handler:\n    def handle(self):\n        _require_project_cost_channel(data)\n"
                   "def prepare():\n    _require_project_cost_channel(data)\n")
    assert _gate_call_sites(PROJECT_GATE, tmp_path) == sorted(frozen)
    original = src.read_text()
    for changed in (
        original.replace("        _require_project_cost_channel(data)\n", "        pass\n", 1),
        original.replace("        _require_project_cost_channel(data)\n", "        _require_project_cost_channel(data)\n        _require_project_cost_channel(data)\n", 1),
        original + "def bypass():\n    _require_project_cost_channel(data)\n",
    ):
        src.write_text(changed)
        assert _gate_call_sites(PROJECT_GATE, tmp_path) != sorted(frozen)
