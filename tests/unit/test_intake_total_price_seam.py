"""#332 intake seam 层的整单总价（total_price）真覆盖

发票驱动 + 整单总价的正式链路在命令层：CreateOrderHandler（仅放行
auto_generated_from 非空）→ OrderLifecycle.create_sale_order /
create_purchase_order → OrderIntake.create_order（backend/commands/orders/
_intake.py:330-343）——total_price 非空时：
- 销售（SaleIntakeAdapter）走 crud.orders.apply_gross_total（口径 A）；
- 采购（PurchaseIntakeAdapter）走 crud.orders._distribute_total_price；
- 行税额/行含税金额与整单总价互斥，显式拒绝（_intake.py:332-338）。

API 层 POST /api/sales、/api/purchases 已停用（backend/routers/sales.py:78、
purchases.py:84），发票驱动自动生单（_invoice_orders.py）不传 total_price，
所以本层是这条能力的最高可达层级，用例按此钉死落库结果。

函数级四场景见 tests/unit/test_total_price_distribution.py。
"""
from datetime import date
from decimal import Decimal

import pytest

from commands.orders._lifecycle import OrderLifecycle
from errors import BusinessError, ErrorCode
from factories import ensure_identity_baseline, make_product
from models import Account, Ledger, LedgerAccount, PurchaseItem, PurchaseOrder, SaleItem, SaleOrder


@pytest.fixture
def account(db):
    a = Account(id=1, name="测试账本", type="company", code="test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, account):
    l = Ledger(id=1, name="测试账本", type="company", code="test")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accts(db, ledger):
    """订单创建触发的凭证与库存所需科目（参照 test_purchase_accounting_integration）。"""
    seed = [
        ("1405", "库存商品", "asset"),
        ("2202", "应付账款", "liability"),
        ("222102", "应交增值税-进项税额", "liability"),
        ("1122", "应收账款", "asset_receivable"),
        ("222101", "应交增值税-销项税额", "liability"),
        ("6001", "主营业务收入", "income"),
        ("6401", "主营业务成本", "expense"),
    ]
    result = {}
    for code, name, atype in seed:
        a = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
        db.add(a)
        db.flush()
        result[code] = a
    db.commit()
    return result


@pytest.fixture
def products(db, account):
    """两个商品（BR-37 禁止同单两行同商品），各预置库存 100 供销售出库。"""
    from models import Inventory
    p1 = make_product(db, account.id, name="商品一")
    p2 = make_product(db, account.id, name="商品二")
    for p in (p1, p2):
        db.add(Inventory(account_id=account.id, product_id=p.id,
                         quantity_l4=100, average_cost_l4=Decimal("10.000000")))
    db.commit()
    return [p1, p2]


def _sale_items(product_ids):
    """SaleItemCreate.to_orm_kwargs 形态：行净额合计 105.00（两行各用一商品）。"""
    return [
        {"product_id": product_ids[0].id, "quantity_l1": 10, "unit_price_l1": Decimal("10.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("100.00")},
        {"product_id": product_ids[1].id, "quantity_l1": 1, "unit_price_l1": Decimal("5.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("5.00")},
    ]


def _purchase_items(product_ids):
    """PurchaseItemCreate.to_orm_kwargs 形态：行净额合计 105.00（两行各用一商品）。"""
    return [
        {"product_id": product_ids[0].id, "quantity_l1": 10, "unit_price_l1": Decimal("10.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("100.00")},
        {"product_id": product_ids[1].id, "quantity_l1": 1, "unit_price_l1": Decimal("5.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("5.00")},
    ]


class TestSaleIntakeGrossTotal:
    """销售：total_price 非空 → apply_gross_total 改写行单价、反算税额，
    订单总价锁定为含税总额（_intake.py:339-343、372-373）。"""

    def test_gross_total_rewrites_lines_and_locks_order_total(self, db, account, ledger, accts, products):
        order = OrderLifecycle.create_sale_order(
            db=db, account_id=account.id, operator="user",
            items=_sale_items(products), sale_date=date(2026, 6, 1),
            has_invoice=True, auto_generated_from="TP-INV-S-001",
            total_price=Decimal("113.00"),
        )
        db.flush()

        items = db.query(SaleItem).filter(SaleItem.order_id == order.id).order_by(SaleItem.id).all()
        assert items[0].unit_price_l1 == Decimal("9.524000"), "口径 A 按原净额比例改写单价（6 位）"
        assert items[0].total_price_l1 == Decimal("95.24")
        assert items[1].unit_price_l1 == Decimal("4.760000")
        assert items[1].total_price_l1 == Decimal("4.76")
        db.refresh(order)
        assert order.total_price_l1 == Decimal("113.00"), "订单总价锁定为含税总额（_intake.py:372-373）"
        assert order.tax_amount_l1 == Decimal("13.00"), "整单税额 = gross - Σ行净额（apply_gross_total 返回值）"

    def test_gross_total_with_line_tax_rejected(self, db, account, ledger, accts, products):
        """守卫：已有票面行税额的订单不能同时指定整单总价（_intake.py:332-338）。"""
        items = _sale_items(products)
        # 行税额平衡校验（_intake.py:327 require_balanced）先于互斥守卫（_intake.py:332），
        # 行税额与行含税金额必须成对且平衡，守卫才能到达
        items[0]["tax_amount_l1"] = Decimal("13.00")
        items[0]["amount_with_tax_l1"] = Decimal("113.00")
        with pytest.raises(BusinessError) as exc_info:
            OrderLifecycle.create_sale_order(
                db=db, account_id=account.id, operator="user",
                items=items, sale_date=date(2026, 6, 1),
                has_invoice=True, auto_generated_from="TP-INV-S-002",
                total_price=Decimal("113.00"),
            )
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR
        assert "整单总价" in str(exc_info.value.data.get("details", ""))


class TestPurchaseIntakeTotalPrice:
    """采购：total_price 非空 → _distribute_total_price 摊差额到行单价，
    订单总价锁定为整单总价（_intake.py:342-343、372-373）。"""

    def test_total_price_distributes_lines_and_locks_order_total(self, db, account, ledger, accts, products):
        # 单行：口径 11 允许单行用整票税额兜底（utils/price.py:90-97），
        # 多行无行税额会被凭证引擎拒（engine_finance.py:155），多行 + 行税额
        # 又被互斥守卫拒——落库全链路只有单行形态可达，多行的分摊行为
        # 在函数级用例（test_total_price_distribution.py）钉死。
        items = [{"product_id": products[0].id, "quantity_l1": 3, "unit_price_l1": Decimal("10.00"),
                  "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("30.00")}]
        order = OrderLifecycle.create_purchase_order(
            db=db, account_id=account.id, operator="user",
            items=items, purchase_date=date(2026, 6, 1),
            inventory_account_code="1405", payment_method="company",
            auto_generated_from="TP-INV-P-001",
            total_price=Decimal("100.00"),
        )
        db.flush()

        row = db.query(PurchaseItem).filter(PurchaseItem.order_id == order.id).one()
        assert row.unit_price_l1 == Decimal("33.333333"), "差额摊到行单价，6 位量子（crud/orders.py:159-160）"
        assert row.total_price_l1 == Decimal("100.00"), "末行吸收全部差额（crud/orders.py:161-166）"
        db.refresh(order)
        assert order.total_price_l1 == Decimal("100.00"), "订单总价锁定为整单总价（_intake.py:372-373）"

    def test_total_price_with_line_tax_rejected(self, db, account, ledger, accts, products):
        """守卫：行税额 + 整单总价互斥对采购同样生效（_intake.py:332-338 在
        adapter 分支之前，两条路径共用）。"""
        items = _purchase_items(products)
        items[0]["tax_amount_l1"] = Decimal("13.00")
        items[0]["amount_with_tax_l1"] = Decimal("113.00")
        with pytest.raises(BusinessError) as exc_info:
            OrderLifecycle.create_purchase_order(
                db=db, account_id=account.id, operator="user",
                items=items, purchase_date=date(2026, 6, 1),
                inventory_account_code="1405", payment_method="company",
                auto_generated_from="TP-INV-P-002",
                total_price=Decimal("113.00"),
            )
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR
        assert "整单总价" in str(exc_info.value.data.get("details", ""))
