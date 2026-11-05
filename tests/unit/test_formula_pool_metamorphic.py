"""变换不变性（metamorphic）用例：红冲之后库存与账面余额必须回到原值。

原报告阶段 4b 把这类性质列为「输入不变性」测试对象；hypothesis 状态机属阶段 5（T8），
本票先以普通参数化用例覆盖「正向 → 红冲 = 恒等」这条不变量，
并把它钉在收编后的取数口径上（库存读引擎列 total_value_l4，余额读 LedgerAccountBalance）。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from engine_inventory import InventoryEngine
from finance_integration import post_journal, reverse_journal
from models import Inventory
from models_finance import LedgerAccount, LedgerAccountBalance
from tests.factories import ensure_default_account, make_product

# 含除法不整除的组合：红冲后必须逐分回到原值，不能留下 6 位精度的残渣
REVERSAL_GRID = [
    (3, Decimal("10")),
    (7, Decimal("3.33")),
    (12, Decimal("0.07")),
    (1, Decimal("999999.99")),
    (6, Decimal("33.3333")),
]

SURCHARGE_GRID = [
    (Decimal("7.00"), Decimal("3.00"), Decimal("2.00")),
    (Decimal("3.50"), Decimal("1.50"), Decimal("1.00")),
    (Decimal("0.01"), Decimal("0.02"), Decimal("0.03")),
]


def _snapshot_of(db, account_id, codes):
    """科目余额读数：{科目编码: 带号余额}。"""
    rows = (
        db.query(LedgerAccount.code, LedgerAccountBalance.balance_l4)
        .join(LedgerAccountBalance, LedgerAccountBalance.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.code.in_(codes))
        .all()
    )
    return {code: Decimal(str(balance)) for code, balance in rows}


class TestInventoryReversalMetamorphic:
    """库存：正向流水红冲后数量与账面价值回到原值。"""

    @pytest.mark.parametrize("quantity,unit_cost", REVERSAL_GRID)
    def test_inbound_then_reverse_returns_to_empty(self, db, quantity, unit_cost):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, quantity, unit_cost, "purchase_order", 900,
                       move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        assert inv.quantity_l4 == quantity
        assert inv.total_value_l4 == (quantity * unit_cost).quantize(Decimal("0.01"))

        engine.reverse(1, product.id, quantity, unit_cost, "purchase_order", 900,
                       move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        assert inv.quantity_l4 == 0
        assert inv.total_value_l4 == Decimal("0.00")
        # 库存总额的唯一真相源是引擎列；红冲后现算口径（单价×数量）也必须同为 0
        assert inv.average_cost_l4 == Decimal("0")

    def test_outbound_then_reverse_returns_original_value(self, db):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, 10, Decimal("12.345678"), "purchase_order", 901,
                       move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        before_qty, before_value = inv.quantity_l4, inv.total_value_l4

        engine.outbound(1, product.id, 3, "sale_order", 902,
                        move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        assert inv.quantity_l4 == before_qty - 3

        engine.reverse(1, product.id, 3, Decimal("12.345678"), "sale_order", 902,
                       move_date=datetime(2026, 6, 3))
        db.refresh(inv)
        assert (inv.quantity_l4, inv.total_value_l4) == (before_qty, before_value)

    def test_repeated_reversal_is_idempotent(self, db):
        """同一原单第二次红冲不再改数：幂等键挡住后库存仍停在原值。"""
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        engine.reverse(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        after_first = (inv.quantity_l4, inv.total_value_l4)

        engine.reverse(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       move_date=datetime(2026, 6, 3))
        db.refresh(inv)
        assert (inv.quantity_l4, inv.total_value_l4) == after_first


class TestJournalBalanceReversalMetamorphic:
    """账面余额：计提分录冲红后各科目带号余额回到原值。"""

    @pytest.mark.parametrize("urban,education,local", SURCHARGE_GRID)
    def test_post_then_reverse_returns_balances(self, db, urban, education, local):
        from account_codes import (
            TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
            TAX_SURCHARGE_LOCAL_EDUCATION,
        )
        codes = [TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
                 TAX_SURCHARGE_LOCAL_EDUCATION]
        ensure_default_account(db, account_id=1)
        before = _snapshot_of(db, 1, codes)

        post_journal(db, 1, "tax_surcharge", {
            "taxes": {
                TAX_SURCHARGE_CITY_CONSTRUCTION: urban,
                TAX_SURCHARGE_EDUCATION: education,
                TAX_SURCHARGE_LOCAL_EDUCATION: local,
            },
            "date": datetime(2026, 6, 30),
            "source_model": "tax_surcharge",
            "source_id": 202606,
        }, force=True)
        db.commit()
        posted = _snapshot_of(db, 1, codes)
        assert posted != before, "计提未改变余额，用例没有真正过账"

        reverse_journal(db, 1, "tax_surcharge", 202606)
        db.commit()
        assert _snapshot_of(db, 1, codes) == before

    def test_reversal_pair_balances_to_zero(self, db):
        """过账 + 冲红形成的凭证对，借方合计与贷方合计各自相消（AS-01 的变换形态）。"""
        from account_codes import (
            TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
            TAX_SURCHARGE_LOCAL_EDUCATION,
        )
        codes = [TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
                 TAX_SURCHARGE_LOCAL_EDUCATION]
        ensure_default_account(db, account_id=1)
        before = _snapshot_of(db, 1, codes)

        post_journal(db, 1, "tax_surcharge", {
            "taxes": {
                TAX_SURCHARGE_CITY_CONSTRUCTION: Decimal("700.00"),
                TAX_SURCHARGE_EDUCATION: Decimal("300.00"),
                TAX_SURCHARGE_LOCAL_EDUCATION: Decimal("200.00"),
            },
            "date": datetime(2026, 6, 30),
            "source_model": "tax_surcharge",
            "source_id": 202607,
        }, force=True)
        db.commit()
        reverse_journal(db, 1, "tax_surcharge", 202607)
        db.commit()

        after = _snapshot_of(db, 1, codes)
        assert after == before
