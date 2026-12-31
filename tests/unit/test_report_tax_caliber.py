"""TDD: 报表口径 — 一般纳税人收入用不含税，小规模用含税"""
import pytest
from datetime import datetime
from decimal import Decimal
from itertools import count

from models import Account, SaleOrder, SaleItem, Product
from enums import OrderStatus
from services.report_statements import read_income_statement
from finance_integration import post_journal

_ORDER_SEQ = count(1)


@pytest.fixture
def general_account(db):
    a = Account(id=10, name="一般纳税人", type="company", code="general_test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3='city')
    db.add(a)
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, a.id)
    db.commit()
    return a


@pytest.fixture
def small_account(db):
    a = Account(id=11, name="小规模", type="company", code="small_test2",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, a.id)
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
    """利润表收入口径：取 6001 贷方（不含税），与纳税人身份无关。

    口径事实：`engine_journal._build_sale_order` 恒按 `total_without_tax`
    贷记 6001（engine_journal.py:331），利润表再取 6001 贷方净额
    （income_statement.py:172）。所以一般纳税人与小规模纳税人的收入
    都是不含税金额——差别只在销项科目（222101 / 222103），不在收入口径。
    """

    @pytest.mark.parametrize(
        "fixture_name, product_id, taxpayer, gross, net, tax, expected, label",
        [
            pytest.param("general_account", 100, "general", "226.00", "200.00",
                         "26.00", "200.00",
                         "一般纳税人：226/1.13=200", id="general_13pct"),
            pytest.param("small_account", 101, "small_scale", "200.00", "200.00",
                         "0.00", "200.00",
                         "小规模零税额：含税=不含税，判别力弱", id="small_scale_zero_tax"),
            pytest.param("small_account", 102, "small_scale", "202.00", "200.00",
                         "2.00", "200.00",
                         "小规模有税额：含税 202 ≠ 不含税 200，判别力强",
                         id="small_scale_1pct"),
        ])
    def test_revenue_is_net_of_tax(self, db, request, fixture_name, product_id,
                                   taxpayer, gross, net, tax, expected, label):
        account = request.getfixturevalue(fixture_name)
        account_id = account.id
        prod = Product(id=product_id, account_id=account_id,
                       name=f"商品{product_id}", sku=f"SKU-{product_id}",
                       purchase_price_l3=Decimal("10"), track_inventory_l3=False)
        db.add(prod)
        db.commit()

        so = _make_sale(db, account_id, Decimal(gross), [
            {"product_id": product_id, "quantity": 10,
             "unit_price": Decimal("20.00"),
             "tax_rate": Decimal("0.13") if taxpayer == "general" else Decimal("0.01"),
             "total_price": Decimal(gross)},
        ])

        post_journal(db, account_id, "sale_order", {
            "partner_id": 1,
            "partner_type": "customer",
            "total_with_tax": Decimal(gross),
            "total_without_tax": Decimal(net),
            "tax_amount": Decimal(tax),
            "items": [{"product_id": product_id, "quantity": 10,
                       "unit_cost": Decimal("0"), "track_inventory": False}],
            "date": datetime(2026, 6, 1),
            "source_model": "sale_order",
            "source_id": so.id,
            "account_config": {"taxpayer_type": taxpayer},
        })
        db.commit()

        result = read_income_statement(db, account_id, "2026-01-01", "2026-12-31")
        assert result["revenue"] == Decimal(expected), f"{label}：实际 {result['revenue']}"

    def test_small_scale_with_tax_uses_net_but_not_gross(self, db, small_account):
        """判别用例：小规模含税 202 / 不含税 200 时，收入必须取 200 而非 202。

        上一条零税额数据含税=不含税，两种取法同值、无法判别；
        这条让两者不同，才真正钉住「收入取 6001 的不含税额」。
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

        result = read_income_statement(db, 11, "2026-01-01", "2026-12-31")
        assert result["revenue"] == Decimal("200.00"), \
            f"利润表营业收入取 6001 贷方（不含税 200.00），实为 {result['revenue']}"
        assert result["revenue"] != Decimal("202.00"), \
            "收入误取含税额 202.00（6001 记的是不含税额）"
