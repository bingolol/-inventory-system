"""G-40 兜底分支禁令（#173）：缺值必须拒绝，不得用另一金额字段或推算值顶替。

覆盖四处真兜底的改后行为：
- 资产采购凭证缺 amount_with_tax → 必填拒绝（原为引擎自行 不含税+税额 合成）
- 多行不可抵扣采购缺行含税额 → 拒绝（原为改用不含税行价，成本少计税额）
- 采购红冲缺行含税额 → 拒绝（原为 `amount_with_tax_l1 or total_price_l1` 换源）
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from errors import BusinessError
Q2 = Decimal("0.01")


def _item(with_tax=None, without_tax="100.00", product_id=1):
    return SimpleNamespace(
        id=product_id,
        product_id=product_id,
        amount_with_tax_l1=None if with_tax is None else Decimal(with_tax),
        total_price_l1=Decimal(without_tax),
        tax_amount_l1=None,
    )


def test_non_deductible_purchase_without_line_gross_is_rejected(db):
    """多行不可抵扣采购：行含税额缺失不得改用不含税行价顶替成本。"""
    from engine_finance import FinanceEngine

    order = SimpleNamespace(
        total_price_l1=Decimal("300.00"),
        items=[_item(product_id=1), _item(product_id=2)],
    )
    with pytest.raises(BusinessError) as excinfo:
        FinanceEngine(db, account_id=1)._non_deductible_purchase_costs(order)
    assert excinfo.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    assert excinfo.value.data["product_ids"] == [1, 2]


def test_non_deductible_purchase_single_line_uses_order_gross(db):
    """单行票沿用整票价税合计（口径11 特许），不属兜底换源。"""
    from engine_finance import FinanceEngine

    order = SimpleNamespace(total_price_l1=Decimal("113.00"), items=[_item(product_id=1)])
    costs = FinanceEngine(db, account_id=1)._non_deductible_purchase_costs(order)
    assert costs == [Decimal("113.00").quantize(Q2)]


def test_red_return_without_line_gross_is_rejected(db):
    """采购退货取原成本：多行不可抵扣缺行含税额不得改用不含税行价（原 `a or b` 换源）。"""
    from accounting_engine import AccountingEngine

    with pytest.raises(BusinessError) as excinfo:
        AccountingEngine().purchase_original_line_cost(
            movement_cost=None,
            movement_present=False,
            line_net=Decimal("100.00"),
            line_gross=None,
            header_gross=None,
            line_count=2,
            enable_vat_deduction=False,
            product_id=7,
        )
    assert excinfo.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    assert excinfo.value.data["field"] == "PurchaseItem.amount_with_tax_l1"


def test_asset_purchase_journal_derives_gross_via_price_module(db):
    """资产凭证缺 amount_with_tax：只准按恒等式经 utils.price.with_tax_from 合成，不得引擎手写加法。"""
    from engine_journal import JournalEngine
    from utils.price import with_tax_from

    source = {
        "original_value": Decimal("1000.00"),
        "tax_amount": Decimal("30.00"),
        "asset_id": 1,
        "date": "2026-06-15",
        # 付款方式与抵扣判定都是真相源，由调用方按结算事实与纳税人身份显式传入
        "payment_method": "company",
        "partner_id": 1,
        "partner_type": "supplier",
        "account_config": {"enable_vat_deduction": True},
    }
    lines, move_type, meta = JournalEngine(db)._build_asset_purchase(source, "1601")
    assert with_tax_from(Decimal("1000.00"), Decimal("30.00")) == Decimal("1030.00")
    assert move_type == "GEN" and meta["balance_check"] is True
    assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines) == Decimal("1030.00")


def test_seed_direction_and_decision_action_require_explicit_values():
    """对账项方向与核销决策动作缺值必须拒绝，不按 in/confirm 猜（#177）。"""
    from engine_bank_reconcile import _seed_direction
    from commands.receivable_reconciliation_commands import _decision_action
    from mcp_server.tools import _require_argument

    with pytest.raises(BusinessError) as seed:
        _seed_direction({"amount": "10.00"})
    assert seed.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    with pytest.raises(BusinessError) as decision:
        _decision_action({})
    assert decision.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    with pytest.raises(BusinessError) as arg:
        _require_argument({}, "payment_method", "付款方式")
    assert arg.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    assert _seed_direction({"direction": "in", "amount": "1"}) == "in"
    assert _decision_action({"action": "confirm"}) == "confirm"
