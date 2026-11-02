"""资料收件执行层不许自己判销售单状态（#179 唯一判据的结构锁）。

`backend/commands/intake_business_execution.py` 的销售分支原来写
`order.payment_status = 'paid' if f.settlement_amount == f.amount_with_tax else 'partial'`，
是同文件采购/费用分支（:110 用 `recalculate_payment_status` 累计快照）之外的
**第二套**状态判定。已改为调用 `services.receivable_status.recalculate_sale_order_status`。

为什么用源码结构断言而不是行为用例：可达路径上两种判定当前结果相同
（同一收件重复执行被幂等挡住，不会再建一张收款），行为用例钉不住"不许再写第二套"；
一旦将来允许一张销售单多次收件结算，第二套判定会立刻让状态算错。
本文件锁的是形态：该模块里对 `payment_status` 的直接赋值，右值只能是快照下标
（`snap['status']`），不允许字面量、比较表达式或三元式。
"""
import ast
from pathlib import Path

from enums import PAYMENT_STATUS_VALUES

MODULE = Path(__file__).resolve().parents[2] / "backend" / "commands" / "intake_business_execution.py"

# 状态取值从枚举真相源派生，不在测试里抄第二份字面量清单（G-33 同口径）
STATUS_VALUES = set(PAYMENT_STATUS_VALUES)

ALLOWED_SNAPSHOT_SUBSCRIPT = {"snap"}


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
    hits = _payment_status_assignments(tree)
    assert hits, "该模块已不再写 payment_status？若判据整体迁走请同步删掉本用例，别让它空转"
    for lineno, value in hits:
        assert isinstance(value, ast.Subscript), (
            f"第 {lineno} 行直接给 payment_status 赋了快照之外的值："
            "状态一律由 services.receivable_status / payable_status 的累计快照派生（#179）")
        base = value.value
        assert isinstance(base, ast.Name) and base.id in ALLOWED_SNAPSHOT_SUBSCRIPT, (
            f"第 {lineno} 行的快照变量名不在允许清单 {sorted(ALLOWED_SNAPSHOT_SUBSCRIPT)}，"
            "新增快照入口时请一并登记并说明理由")


def test_intake_execution_has_no_hardcoded_payment_status_literals():
    source = MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Attribute) and t.attr == "payment_status" for t in node.targets):
            for literal in ast.walk(node.value):
                if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                    if literal.value in STATUS_VALUES:
                        bad.append((node.lineno, literal.value))
    assert not bad, (
        f"payment_status 赋值里出现状态字面量 {bad}：枚举取值只能来自 "
        "backend/enums.py 的 PaymentStatus 或派生快照（G-33/AP-7.3）")
