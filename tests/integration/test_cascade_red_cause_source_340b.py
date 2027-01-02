"""#340 片 B：红票冲红剩余部分的反向库存流水，起因来源指红票。

覆盖三条：
1. 反向流水的 cause_source_type / cause_source_id 成对且等于红票，标识查得回 invoices 表
2. 反向流水的 source_type 仍是 sale_order_reversal、ref_source_id 仍是 sale_order.id
   （读取方 _cascade.reversed_qty_map 与 return_allocation._prior_from_reversal_moves 依赖这两个值）
3. source_id_override 保持合成时间戳，不与「不带 force 的整单冲红」撞幂等键

第 3 条的成因：engine_inventory.reverse 的幂等键是
(source_type_reversal, source_id, product_id)，而 invoices.id 与 sale_orders.id
都是从 1 开始的自增主键，取值域完全重叠。若把 source_id_override 改成真实红票 id，
另一张销售单的整单冲红（_cascade.py 整单分支，不传 override 也不传 force）
会命中这条流水后静默 return，库存不回补。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from models import Inventory, Invoice, Product, SaleItem, SaleOrder, StockMove
from enums import InvoiceDirection, InvoiceType, OrderStatus, OrderType, PaymentStatus
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from commands.orders import ReverseInvoice
from commands.orders._invoice_reversal import ReverseInvoiceHandler
from commands.orders._sale import return_sale_order


ACCOUNT_ID = 1
PRODUCT_ID = 1


@pytest.fixture(autouse=True)
def _fresh_tables(fresh_tables):
    """每个用例从干净账本开始：类级 _reset_db 只在类前清一次。"""
    yield


def _make_product(db):
    product = Product(
        id=PRODUCT_ID, account_id=ACCOUNT_ID, name="测试商品", sku="T-340B",
        purchase_price_l3=Decimal("100"), sale_price_l3=Decimal("200"),
        track_inventory_l3=True,
    )
    db.add(product)
    db.flush()
    db.add(Inventory(
        account_id=ACCOUNT_ID, product_id=PRODUCT_ID, quantity_l4=100,
        average_cost_l4=Decimal("100"), total_value_l4=Decimal("10000"),
    ))
    # AS-03：库存真相源是 StockMove，期初流水必须与缓存一致
    db.add(StockMove(
        account_id=ACCOUNT_ID, product_id=PRODUCT_ID,
        quantity_l1=Decimal("100"), unit_cost_l2=Decimal("100"),
        total_cost_l2=Decimal("10000"), source_type="inventory_adjustment",
        source_id=0, move_date_l1=datetime(2026, 1, 1),
    ))
    db.commit()
    return product


def _make_completed_sale_order(db, order_id, quantity=10):
    """已完成并出库的销售单。"""
    sale_order = SaleOrder(
        id=order_id, account_id=ACCOUNT_ID, order_no=f"SO-340B-{order_id}",
        customer_id=1, order_type=OrderType.RETAIL,
        payment_status=PaymentStatus.UNPAID, status=OrderStatus.PENDING,
        total_price_l1=Decimal("2020"), tax_amount_l1=Decimal("20"),
        sale_date_l1=datetime(2026, 6, 15),
    )
    db.add(sale_order)
    db.flush()
    sale_item = SaleItem(
        order_id=order_id, product_id=PRODUCT_ID, quantity_l1=quantity,
        unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0.01"),
        total_price_l1=Decimal("2000"),
    )
    sale_item.set_calculated_cost(Decimal("100"))
    db.add(sale_item)
    db.flush()
    sale_order.status = OrderStatus.COMPLETED
    db.commit()

    unit_cost = InventoryEngine(db).outbound(
        operator="fixture-stock", account_id=ACCOUNT_ID, product_id=PRODUCT_ID, quantity=quantity,
        source_type="sale_order", source_id=order_id,
        move_date=datetime(2026, 6, 15),
    )
    assert sale_item.unit_cost_l2 == unit_cost
    FinanceEngine(db, account_id=ACCOUNT_ID).record_sale(sale_order)
    return sale_order


def _make_invoice_pair(db, order_id, blue_id, red_id):
    """蓝票 + 无行红票，id 显式指定以便构造取值域重叠。"""
    invoice = Invoice(
        id=blue_id, account_id=ACCOUNT_ID, invoice_no=f"INV-340B-{blue_id}",
        direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
        tax_rate_l1=Decimal("0.03"),
        amount_without_tax_l1=Decimal("2000"),
        tax_amount_l1=Decimal("60"),
        amount_with_tax_l1=Decimal("2060"),
        issue_date_l1=date(2026, 6, 15),
        counterparty_name="测试客户",
        related_order_type="sale_order", related_order_id=order_id,
        certification_status_l3="n_a", change_type_l1="normal",
        is_red_invoice=False, review_status_l1="not_required",
    )
    db.add(invoice)
    db.commit()

    red_invoice = Invoice(
        id=red_id, account_id=ACCOUNT_ID, invoice_no=f"INV-340B-{red_id}-RED",
        direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
        tax_rate_l1=Decimal("0.03"),
        amount_without_tax_l1=Decimal("-2000"),
        tax_amount_l1=Decimal("-60"),
        amount_with_tax_l1=Decimal("-2060"),
        issue_date_l1=date(2026, 6, 15),
        counterparty_name="测试客户",
        related_order_type="sale_order", related_order_id=order_id,
        is_red_invoice=True, related_original_invoice_id=invoice.id,
        certification_status_l3="n_a", change_type_l1="normal",
        review_status_l1="not_required",
    )
    db.add(red_invoice)
    db.commit()
    return invoice, red_invoice


def _reverse_invoice(db, invoice, red_invoice):
    cmd = ReverseInvoice(
        account_id=ACCOUNT_ID, original_invoice_id=invoice.id,
        red_invoice_id=red_invoice.id, reason="红字发票冲红", operator="user",
    )
    ReverseInvoiceHandler().handle(cmd, db)
    db.flush()


def _build_partial_return_scenario(db):
    """销售单已完成 + 部分退货 3 件 + 红票待冲红。"""
    _make_product(db)
    sale_order = _make_completed_sale_order(db, order_id=1)
    return_sale_order(
        db=db, account_id=ACCOUNT_ID, order_id=1,
        return_date="2026-06-20", reason="部分退货",
        items=[{"product_id": PRODUCT_ID, "quantity": 3}], operator="user",
    )
    db.flush()
    invoice, red_invoice = _make_invoice_pair(db, order_id=1, blue_id=1, red_id=2)
    return sale_order, invoice, red_invoice


class Test340B红票冲红剩余部分的反向流水:
    def test_起因来源成对且查得回红票(self, db):
        """cause_source_type / cause_source_id 成对，标识查得回 invoices 表。"""
        _sale_order, invoice, red_invoice = _build_partial_return_scenario(db)
        _reverse_invoice(db, invoice, red_invoice)

        reverse_move = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.cause_source_type == "invoice",
            StockMove.cause_source_id == red_invoice.id,
            StockMove.product_id == PRODUCT_ID,
        ).first()

        # 前置断言：这条路径确实写了带起因来源的反向流水，否则下面全是空转
        assert reverse_move is not None, "红票冲红剩余部分未写出带起因来源的反向流水"
        assert reverse_move.cause_source_type == "invoice"
        assert reverse_move.cause_source_id == red_invoice.id
        assert db.query(Invoice).filter(
            Invoice.id == reverse_move.cause_source_id).first() is not None, (
            "cause_source_id 查不回 invoices 表")

    def test_反向流水保持sale_order_reversal族与ref_source_id(self, db):
        """读取方依赖的 source_type 与 ref_source_id 未被扰动。"""
        sale_order, invoice, red_invoice = _build_partial_return_scenario(db)
        _reverse_invoice(db, invoice, red_invoice)

        reverse_move = db.query(StockMove).filter(
            StockMove.cause_source_type == "invoice",
            StockMove.product_id == PRODUCT_ID,
        ).first()
        assert reverse_move is not None, "未找到红票冲红剩余部分的反向流水"
        assert reverse_move.source_type == "sale_order_reversal"
        assert reverse_move.ref_source_id == sale_order.id

    def test_红票冲红不与整单冲红撞幂等键(self, db):
        """红票冲红剩余部分后，另一张销售单的整单冲红仍须写出反向流水并回补库存。

        红票 id 与另一张销售单 id 取值域重叠（都从 1 自增），若 source_id_override
        改成真实红票 id，整单冲红的幂等检查会命中这条流水后静默 return。
        """
        _make_product(db)
        # 销售单 A：部分退货后走红票冲红剩余部分
        _make_completed_sale_order(db, order_id=1)
        return_sale_order(
            db=db, account_id=ACCOUNT_ID, order_id=1,
            return_date="2026-06-20", reason="部分退货",
            items=[{"product_id": PRODUCT_ID, "quantity": 3}], operator="user",
        )
        db.flush()
        # 红票 id 刻意取 2，与销售单 B 的 id 相同 —— 制造取值域重叠
        invoice_a, red_invoice_a = _make_invoice_pair(db, order_id=1, blue_id=1, red_id=2)

        # 销售单 B：无部分退货，走整单冲红分支（不传 override、不传 force）
        _make_completed_sale_order(db, order_id=2)
        invoice_b, red_invoice_b = _make_invoice_pair(db, order_id=2, blue_id=3, red_id=4)

        _reverse_invoice(db, invoice_a, red_invoice_a)
        _reverse_invoice(db, invoice_b, red_invoice_b)

        # 销售单 B 的整单冲红反向流水必须写出来。
        # 整单冲红不传 override，故 ref_source_id 为空；A 的流水 ref_source_id=1，
        # 两者 source_id 都是 2，只按 source_id 取会被 A 的流水蒙过。
        b_reverse = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.source_id == 2,
            StockMove.product_id == PRODUCT_ID,
            StockMove.ref_source_id.is_(None),
        ).first()
        assert b_reverse is not None, (
            "整单冲红的反向流水被幂等键撞掉，库存未回补")

        # 库存：100 期初 −10(A出库) −10(B出库) +3(A部分退货) +7(A红票冲红) +10(B整单冲红) = 100
        inventory = db.query(Inventory).filter(
            Inventory.account_id == ACCOUNT_ID,
            Inventory.product_id == PRODUCT_ID,
        ).first()
        assert inventory.quantity_l4 == 100, (
            f"库存应回补到 100，实际 {inventory.quantity_l4}")
