"""资料收件执行层不许自己判销售单状态（#179 唯一判据的结构锁）。

`backend/commands/intake_business_execution.py` 的销售分支原来写
`order.payment_status = 'paid' if f.settlement_amount == f.amount_with_tax else 'partial'`，
是独立的第二套状态判定。现在收付款命令统一调用服务里的累计快照，
收件编排本身不再写状态。测试同时检查编排无写入、两个真相源确实从快照取值。

为什么用源码结构断言而不是行为用例：可达路径上两种判定当前结果相同
（同一收件重复执行被幂等挡住，不会再建一张收款），行为用例钉不住"不许再写第二套"；
一旦将来允许一张销售单多次收件结算，第二套判定会立刻让状态算错。
本文件锁的是形态：该模块里对 `payment_status` 的直接赋值，右值只能是快照下标
（`snap['status']`），不允许字面量、比较表达式或三元式。
"""
import ast
from pathlib import Path

from enums import PAYMENT_STATUS_VALUES

BACKEND = Path(__file__).resolve().parents[2] / "backend"
MODULE = BACKEND / "commands" / "intake_business_execution.py"
STATUS_OWNERS = (
    (BACKEND / "services" / "receivable_status.py", "recalculate_sale_order_status"),
    (BACKEND / "services" / "payable_status.py", "recalculate_payment_status"),
)

# 状态取值从枚举真相源派生，不在测试里抄第二份字面量清单（G-33 同口径）
STATUS_VALUES = set(PAYMENT_STATUS_VALUES)

def _payment_status_assignments(tree):
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "payment_status":
                    hits.append((node.lineno, node.value))
    return hits


def test_intake_execution_assigns_payment_status_only_from_a_snapshot():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    assert _payment_status_assignments(tree) == [], "收件编排不可重新直接判定收付款状态"
    for path, owner in STATUS_OWNERS:
        source = ast.parse(path.read_text(encoding="utf-8"))
        functions = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == owner]
        assert len(functions) == 1, f"{path.name} 缺少唯一状态写入者 {owner}"
        function = functions[0]
        hits = _payment_status_assignments(function)
        assert len(hits) == 1, f"{owner} 必须有唯一状态回写"
        value = hits[0][1]
        assert isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name)
        assert value.value.id == "snap" and isinstance(value.slice, ast.Constant) and value.slice.value == "status"
        snapshots = [node for node in ast.walk(function) if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id == "snap" for target in node.targets)]
        assert len(snapshots) == 1
        assert isinstance(snapshots[0].value, ast.Call)
        assert isinstance(snapshots[0].value.func, ast.Name) and snapshots[0].value.func.id == "snapshot"


def test_intake_execution_has_no_hardcoded_payment_status_literals():
    bad = []
    for path in (MODULE, *(path for path, _owner in STATUS_OWNERS)):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for lineno, value in _payment_status_assignments(tree):
            bad.extend((path.name, lineno, literal.value) for literal in ast.walk(value)
                       if isinstance(literal, ast.Constant) and isinstance(literal.value, str)
                       and literal.value in STATUS_VALUES)
    assert not bad, (
        f"payment_status 赋值里出现状态字面量 {bad}：枚举取值只能来自 "
        "backend/enums.py 的 PaymentStatus 或派生快照（G-33/AP-7.3）")
