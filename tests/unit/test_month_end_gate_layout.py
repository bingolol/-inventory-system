"""月结闸门调用点布局（语法树冻结清单，票 #439）。

写拦截只在命令层 `commands.base.dispatch` 一处：dispatch 调 `_assert_period_open`，
后者只调唯一判据 `services.accounting_periods.is_period_closed`。
冻结清单外的位置不得自行判月结：
- 只读展示/表单预览：用唯一判据生成状态或锁定提示，不拦写入
  （`month_end_preview._closed_state`、`orders/_sale.sale_edit_options`）。
- 只读预演/预检：复用 `_assert_period_open`，让 dry-run 与 dispatch 同码拒绝（不写库）。
"""
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS_DIR = REPO_ROOT / "backend" / "commands"

GATE = "_assert_period_open"
CRITERION = "is_period_closed"
LABEL = "period_label"

FROZEN_GATE_CALLS = (
    ("backend/commands/base.py", "dispatch"),
    ("backend/commands/orders/_no_invoice_receipt.py", "preview_no_invoice_sale_with_receipt"),
)
FROZEN_CRITERION_CALLS = (
    ("backend/commands/base.py", "_assert_period_open"),
    ("backend/commands/month_end_preview.py", "_closed_state"),
    ("backend/commands/orders/_sale.py", "sale_edit_options"),
)
FROZEN_LABEL_CALLS = (
    ("backend/commands/base.py", "_assert_period_open"),
    ("backend/commands/orders/_sale.py", "sale_edit_options"),
)


def _call_sites(name):
    """按语法树找命令层里某函数的全部调用点，回 (文件, 所在函数/方法) 排序列表。"""
    sites = []
    for path in sorted(COMMANDS_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node, owners):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                owners = owners + [node.name]
            if isinstance(node, ast.Call):
                func = node.func
                callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if callee == name:
                    sites.append((relative, ".".join(owners) or "<module>"))
            for child in ast.iter_child_nodes(node):
                visit(child, owners)

        visit(tree, [])
    return sorted(sites)


def test_gate_call_sites_only_dispatch_and_readonly_preview():
    actual = _call_sites(GATE)
    assert actual == sorted(FROZEN_GATE_CALLS), (
        "月结闸门调用点变了：写拦截只许在 dispatch；新增调用点必须确认是只读预演/预检"
        f"并更新冻结清单。实际 {actual}，预期 {sorted(FROZEN_GATE_CALLS)}")


def test_period_criterion_call_sites_frozen():
    actual = _call_sites(CRITERION)
    assert actual == sorted(FROZEN_CRITERION_CALLS), (
        "is_period_closed 在命令层出现了冻结清单外的调用：命令不得自己再判月结，"
        f"写拦截只走 dispatch 的闸门。实际 {actual}，预期 {sorted(FROZEN_CRITERION_CALLS)}")


def test_period_label_call_sites_frozen():
    actual = _call_sites(LABEL)
    assert actual == sorted(FROZEN_LABEL_CALLS), (
        "period_label 在命令层出现了冻结清单外的调用：只读提示外不应自行拼期间文案。"
        f"实际 {actual}，预期 {sorted(FROZEN_LABEL_CALLS)}")
