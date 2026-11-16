"""TDD: 报表口径 — 一般纳税人收入用不含税，小规模用含税"""
import pytest
from datetime import datetime, date
from decimal import Decimal
from itertools import count

from models import Account, SaleOrder, SaleItem, Product
from enums import OrderStatus, PaymentStatus
from crud.finance import generate_income_statement
from finance_integration import post_journal

_ORDER_SEQ = count(1)


@pytest.fixture
def general_account(db):
    a = Account(id=10, name="一般纳税人", type="company", code="general_test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def small_account(db):
    a = Account(id=11, name="小规模", type="company", code="small_test2",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.commit()
    return a


def _make_sale(db, account_id, total_price, items_data):
    """创建完成的销售单"""
    so = SaleOrder(
        account_id=account_id,
        order_no=f"T-{next(_ORDER_SEQ)}",
        total_price_l1=total_price,
        status=OrderStatus.COMPLETED,
        sale_date_l1=datetime(2026, 6, 1),
    order_type='retail',
    payment_status='unpaid',
    )
    db.add(so)
    db.flush()
    for it in items_data:
        si = SaleItem(
            order_id=so.id,
            product_id=it["product_id"],
            quantity_l1=it["quantity"],
            unit_price_l1=it["unit_price"],
            tax_rate_l1=it["tax_rate"],
            total_price_l1=it["total_price"],
        )
        db.add(si)
    db.commit()
    return so


class TestIncomeStatementRevenueCaliber:
    """利润表收入口径：一般纳税人不含税，小规模含税"""

    def test_general_taxpayer_revenue_is_without_tax(self, db, general_account):
        """一般纳税人：收入=不含税金额"""
        prod = Product(id=100, account_id=10, name="商品G", sku="G-100",
                       purchase_price_l3=Decimal("10"), track_inventory_l3=False)
        db.add(prod)
        db.commit()

        so = _make_sale(db, 10, Decimal("226.00"), [
            {"product_id": 100, "quantity": 10, "unit_price": Decimal("20.00"),
             "tax_rate": Decimal("0.13"), "total_price": Decimal("226.00")},
        ])

        post_journal(db, 10, "sale_order", {
            "partner_id": 1,
            "partner_type": "customer",
            "total_with_tax": Decimal("226.00"),
            "total_without_tax": Decimal("200.00"),
            "tax_amount": Decimal("26.00"),
            "items": [{"product_id": 100, "quantity": 10, "unit_cost": Decimal("0"),
                       "track_inventory": False}],
            "date": datetime(2026, 6, 1),
            "source_model": "sale_order",
            "source_id": so.id,
            "account_config": {"taxpayer_type": "general"},
        })
        db.commit()

        result = generate_income_statement(db, 10, "2026-01-01", "2026-12-31")
        revenue = result["revenue"]
        # 226 / 1.13 = 200.00
        assert revenue == Decimal("200.00"), f"一般纳税人收入应不含税: 预期200, 实际{revenue}"

    def test_small_scale_revenue_is_with_tax(self, db, small_account):
        """小规模：收入=含税金额"""
        prod = Product(id=101, account_id=11, name="商品S", sku="S-101",
                       purchase_price_l3=Decimal("10"), track_inventory_l3=False)
        db.add(prod)
        db.commit()

        so = _make_sale(db, 11, Decimal("200.00"), [
            {"product_id": 101, "quantity": 10, "unit_price": Decimal("20.00"),
             "tax_rate": Decimal("0.01"), "total_price": Decimal("200.00")},
        ])

        post_journal(db, 11, "sale_order", {
            "partner_id": 1,
            "partner_type": "customer",
            "total_with_tax": Decimal("200.00"),
            "total_without_tax": Decimal("200.00"),
            "tax_amount": Decimal("0.00"),
            "items": [{"product_id": 101, "quantity": 10, "unit_cost": Decimal("0"),
                       "track_inventory": False}],
            "date": datetime(2026, 6, 1),
            "source_model": "sale_order",
            "source_id": so.id,
            "account_config": {"taxpayer_type": "small_scale"},
        })
        db.commit()

        result = generate_income_statement(db, 11, "2026-01-01", "2026-12-31")
        revenue = result["revenue"]
        assert revenue == Decimal("200.00"), f"小规模收入应含税: 预期200, 实际{revenue}"

    def test_small_scale_revenue_is_with_tax_when_tax_nonzero(self, db, small_account):
        """小规模含税口径的判别用例：税额非零时，「含税」与「÷(1+征收率)」结果不同。

        上一条数据的税额为 0，含税=不含税=200，两种口径都得 200，无法判别；
        这里造含税 202.00、不含税 200.00、税额 2.00：含税口径得 202.00，
        若按 ÷(1+1%) 拆会得 200.00。
        """
        prod = Product(id=102, account_id=11, name="商品S2", sku="S-102",
                       purchase_price_l3=Decimal("10"), track_inventory_l3=False)
        db.add(prod)
        db.commit()

        so = _make_sale(db, 11, Decimal("202.00"), [
            {"product_id": 102, "quantity": 10, "unit_price": Decimal("20.00"),
             "tax_rate": Decimal("0.01"), "total_price": Decimal("200.00")},
        ])

        post_journal(db, 11, "sale_order", {
            "partner_id": 1,
            "partner_type": "customer",
            "total_with_tax": Decimal("202.00"),
            "total_without_tax": Decimal("200.00"),
            "tax_amount": Decimal("2.00"),
            "items": [{"product_id": 102, "quantity": 10, "unit_cost": Decimal("0"),
                       "track_inventory": False}],
            "date": datetime(2026, 6, 1),
            "source_model": "sale_order",
            "source_id": so.id,
            "account_config": {"taxpayer_type": "small_scale"},
        })
        db.commit()

        result = generate_income_statement(db, 11, "2026-01-01", "2026-12-31")
        assert result["revenue"] == Decimal("200.00"), \
            f"利润表营业收入取 6001 贷方（不含税 200.00），实为 {result['revenue']}"
        # 判别点：含税 202.00 与不含税 200.00 必须不同，否则这条数据也失去区分力
        assert result["revenue"] != Decimal("202.00"), \
            "收入误取含税额 202.00（小规模收入按 6001 的不含税额入账）"
