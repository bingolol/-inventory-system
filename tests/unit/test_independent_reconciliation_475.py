"""#475 跨单据独立核对：纯函数口径单元测试。"""
from decimal import Decimal
from types import SimpleNamespace

from account_codes import PAID_IN_CAPITAL, PROFIT_DISTRIBUTION
from domain.opening_entries import OPENING_CREDITS, OPENING_DEBITS
from services.reconciliation_format import (
    DIRECTION_OVERSTATED,
    DIRECTION_UNDERSTATED,
    ITEM_DIFFERENCE,
    _difference_item,
    _format_money,
    _fmt_qty,
    _signed_move_value,
)
from services.reconciliation_inventory import _expected_inbound_cost
from services.reconciliation_opening import _opening_expected_lines


def _opening_stub(**overrides):
    fields = {}
    for _code, field in OPENING_DEBITS:
        fields[f"{field}_l1"] = Decimal("0")
    for _code, field in OPENING_CREDITS:
        fields[f"{field}_l1"] = Decimal("0")
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_期初亏损方向按负值反方向落行():
    opening = _opening_stub(paid_in_capital_l1=Decimal("100"), retained_earnings_l1=Decimal("-10"))
    lines = _opening_expected_lines(opening)
    assert lines[PROFIT_DISTRIBUTION] == (Decimal("10"), Decimal("0"))
    assert lines[PAID_IN_CAPITAL] == (Decimal("0"), Decimal("100"))


def test_期初负的借方字段反方向落贷方():
    opening = _opening_stub(accounts_receivable_l1=Decimal("-5"))
    lines = _opening_expected_lines(opening)
    assert lines["1122"] == (Decimal("0"), Decimal("5"))


def test_差异项容差内不报():
    item = _difference_item(
        kind="money", expected=Decimal("100.00"), actual=Decimal("100.00"),
        higher_is_overstated=True,
        section="orders", category="c", category_label="c", root_cause="r",
        root_cause_label="r", ledger={}, earliest_date=None, source_document={},
        related_transactions=[], related_vouchers=[], basis="b",
        handling_entry={},
    )
    assert item is None


def test_应有未找到不补零():
    item = _difference_item(
        kind="money", expected=Decimal("100.00"), actual=None,
        higher_is_overstated=True,
        section="orders", category="c", category_label="c", root_cause="r",
        root_cause_label="r", ledger={}, earliest_date=None, source_document={"kind": "x", "id": 1},
        related_transactions=[], related_vouchers=[], basis="b",
        handling_entry={},
    )
    assert item is not None
    assert item["status"] == ITEM_DIFFERENCE
    assert item["missing_actual"] is True
    assert item["actual_value"] is None
    assert item["actual_display"] == "未找到"
    assert item["difference_amount"] is None
    assert item["difference_direction"] == DIRECTION_UNDERSTATED


def test_应有为零且未找到不报():
    item = _difference_item(
        kind="money", expected=Decimal("0"), actual=None,
        higher_is_overstated=True,
        section="orders", category="c", category_label="c", root_cause="r",
        root_cause_label="r", ledger={}, earliest_date=None, source_document={"kind": "x", "id": 1},
        related_transactions=[], related_vouchers=[], basis="b",
        handling_entry={},
    )
    assert item is None


def test_销售方向少出库为少计():
    item = _difference_item(
        kind="qty", expected=Decimal("-5"), actual=Decimal("-4"),
        higher_is_overstated=False,
        section="orders", category="c", category_label="c", root_cause="r",
        root_cause_label="r", ledger={}, earliest_date=None, source_document={"kind": "x", "id": 1},
        related_transactions=[], related_vouchers=[], basis="b",
        handling_entry={},
    )
    assert item is not None
    assert item["difference_direction"] == DIRECTION_UNDERSTATED
    assert item["difference_amount"] == "1"


def test_销售方向多出库为多计():
    item = _difference_item(
        kind="qty", expected=Decimal("-5"), actual=Decimal("-6"),
        higher_is_overstated=False,
        section="orders", category="c", category_label="c", root_cause="r",
        root_cause_label="r", ledger={}, earliest_date=None, source_document={"kind": "x", "id": 1},
        related_transactions=[], related_vouchers=[], basis="b",
        handling_entry={},
    )
    assert item is not None
    assert item["difference_direction"] == DIRECTION_OVERSTATED
    assert item["difference_amount"] == "1"


def test_入库成本按抵扣状态取唯一口径():
    item = SimpleNamespace(total_price_l1=Decimal("100"), amount_with_tax_l1=Decimal("113"))
    order = SimpleNamespace(input_tax_deducted_l1=True, total_price_l1=Decimal("113"))
    expected, pending, _basis = _expected_inbound_cost(order, item, [item])
    assert expected == Decimal("100")
    assert pending is None

    order = SimpleNamespace(input_tax_deducted_l1=False, total_price_l1=Decimal("113"))
    expected, pending, _basis = _expected_inbound_cost(order, item, [item])
    assert expected == Decimal("113")
    assert pending is None

    # 抵扣状态未登记：明示待核，不返回候选列表让调用方拿实际值反选（#489）
    order = SimpleNamespace(input_tax_deducted_l1=None, total_price_l1=Decimal("113"))
    expected, pending, _basis = _expected_inbound_cost(order, item, [item])
    assert expected is None
    assert "抵扣状态未登记" in pending


def test_入库成本单行无含税字段按订单价税合计():
    item = SimpleNamespace(total_price_l1=Decimal("100"), amount_with_tax_l1=None)
    order = SimpleNamespace(input_tax_deducted_l1=False, total_price_l1=Decimal("113"))
    expected, pending, _basis = _expected_inbound_cost(order, item, [item])
    assert expected == Decimal("113")
    assert pending is None


def test_入库成本多行缺含税金额明示待核():
    item = SimpleNamespace(total_price_l1=Decimal("100"), amount_with_tax_l1=None)
    other = SimpleNamespace(total_price_l1=Decimal("50"), amount_with_tax_l1=None)
    order = SimpleNamespace(input_tax_deducted_l1=False, total_price_l1=Decimal("150"))
    expected, pending, _basis = _expected_inbound_cost(order, item, [item, other])
    assert expected is None
    assert "含税金额" in pending


def test_库存流水带方向价值():
    inbound = SimpleNamespace(quantity_l1=Decimal("2"), total_cost_l2=Decimal("100"))
    outbound = SimpleNamespace(quantity_l1=Decimal("-2"), total_cost_l2=Decimal("100"))
    adjustment_up = SimpleNamespace(quantity_l1=Decimal("0"), total_cost_l2=Decimal("30"))
    adjustment_down = SimpleNamespace(quantity_l1=Decimal("0"), total_cost_l2=Decimal("-30"))
    assert _signed_move_value(inbound) == Decimal("100")
    assert _signed_move_value(outbound) == Decimal("-100")
    assert _signed_move_value(adjustment_up) == Decimal("30")
    assert _signed_move_value(adjustment_down) == Decimal("-30")


def test_数值格式化():
    assert _format_money(Decimal("100.005")) == "100.01"
    assert _fmt_qty(Decimal("2.0")) == "2"
    assert _fmt_qty(Decimal("-2")) == "-2"
