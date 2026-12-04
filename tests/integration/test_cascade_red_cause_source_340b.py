"""#340 片 B：红票冲红剩余部分的反向库存流水，起因来源指红票。

覆盖三条：
1. 反向流水的 cause_source_type / cause_source_id 成对且等于红票，标识查得回 invoices 表
2. 反向流水的 source_type 仍是 sale_order_reversal、ref_source_id 仍是 sale_order.id
   （读取方 _cascade.reversed_qty_map 与 return_allocation._prior_from_reversal_moves 依赖这两个值）
3. 幂等生效：同一张红票重复触发 reverse，反向流水只留一条
   （改前 source_id_override 是合成时间戳，幂等检查永不命中；改后是真红票 id）
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from models import Inventory, Invoice, Product, SaleItem, SaleOrder, StockMove
from enums import InvoiceDirection, InvoiceType, OrderStatus, OrderType, PaymentStatus
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from commands.orders import ReverseInvoice
from commands.orders._invoice import ReverseInvoiceHandler
from commands.orders._sale import return_sale_order


ACCOUNT_ID = 1
ORDER_ID = 1
PRODUCT_ID = 1


@pytest.fixture(autouse=True)
def _fresh_tables(fresh_tables):
    """每个用例从干净账本开始：类级 _reset_db 只在类前清一次。"""
    yield


def _build_partial_return_scenario(db):
    """销售单已完成 + 部分退货 3 件 + 红票待冲红，返回 (sale_order, red_invoice)。"""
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

    sale_order = SaleOrder(
        id=ORDER_ID, account_id=ACCOUNT_ID, order_no="SO-340B", customer_id=1,
        order_type=OrderType.RETAIL, payment_status=PaymentStatus.UNPAID,
        status=OrderStatus.COMPLETED, total_price_l1=Decimal("2020"),
        tax_amount_l1=Decimal("20"), sale_date_l1=datetime(2026, 6, 15),
    )
    db.add(sale_order)
    db.flush()
    sale_item = SaleItem(
        order_id=ORDER_ID, product_id=PRODUCT_ID, quantity_l1=10,
        unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0.01"),
        total_price_l1=Decimal("2000"),
    )
    sale_item.set_calculated_cost(Decimal("100"))
    db.add(sale_item)
    db.commit()

    FinanceEngine(db, account_id=ACCOUNT_ID).record_sale(sale_order)
    eng = InventoryEngine(db)
    unit_cost = eng.outbound(
        account_id=ACCOUNT_ID, product_id=PRODUCT_ID, quantity=10,
        source_type="sale_order", source_id=ORDER_ID,
        move_date=datetime(2026, 6, 15),
    )
    sale_item.set_calculated_cost(unit_cost)
    db.flush()

    # 先部分退货 3 件，让 _cascade_sale 走 has_partial_return 分支
    return_sale_order(
        db=db, account_id=ACCOUNT_ID, order_id=ORDER_ID,
        return_date="2026-06-20", reason="部分退货",
        items=[{"product_id": PRODUCT_ID, "quantity": 3}], operator="test",
    )
    db.flush()

    invoice = Invoice(
        account_id=ACCOUNT_ID, invoice_no="INV-340B-001",
        direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
        tax_rate_l1=Decimal("0.03"),
        amount_without_tax_l1=Decimal("2000"),
        tax_amount_l1=Decimal("60"),
        amount_with_tax_l1=Decimal("2060"),
        issue_date_l1=date(2026, 6, 15),
        counterparty_name="测试客户",
        related_order_type="sale_order", related_order_id=ORDER_ID,
        certification_status_l3="n_a", change_type_l1="normal",
        is_red_invoice=False, review_status_l1="not_required",
    )
    db.add(invoice)
    db.commit()

    red_invoice = Invoice(
        account_id=ACCOUNT_ID, invoice_no="INV-340B-001-RED",
        direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
        tax_rate_l1=Decimal("0.03"),
        amount_without_tax_l1=Decimal("-2000"),
        tax_amount_l1=Decimal("-60"),
        amount_with_tax_l1=Decimal("-2060"),
        issue_date_l1=date(2026, 6, 15),
        counterparty_name="测试客户",
        related_order_type="sale_order", related_order_id=ORDER_ID,
        is_red_invoice=True, related_original_invoice_id=invoice.id,
        certification_status_l3="n_a", change_type_l1="normal",
        review_status_l1="not_required",
    )
    db.add(red_invoice)
    db.commit()
    return sale_order, red_invoice


class Test340B红票冲红剩余部分的反向流水:
    def test_起因来源成对且查得回红票_且不扰动原族(self, db):
        """反向流水的起因来源指红票，同时 source_type / ref_source_id 保持原族。"""
        sale_order, red_invoice = _build_partial_return_scenario(db)

        cmd = ReverseInvoice(
            account_id=ACCOUNT_ID, original_invoice_id=red_invoice.related_original_invoice_id,
            red_invoice_id=red_invoice.id, reason="红字发票冲红", operator="test",
        )
        ReverseInvoiceHandler().handle(cmd, db)
        db.flush()

        reverse_move = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.source_id == red_invoice.id,
            StockMove.product_id == PRODUCT_ID,
        ).first()

        # 前置断言：这条路径确实写了反向流水，否则下面全是空转
        assert reverse_move is not None, "红票冲红剩余部分未写出反向库存流水"

        # 1. 起因来源成对且等于红票，标识查得回 invoices 表
        assert reverse_move.cause_source_type == "invoice"
        assert reverse_move.cause_source_id == red_invoice.id
        assert db.query(Invoice).filter(
            Invoice.id == reverse_move.cause_source_id).first() is not None, (
            "cause_source_id 查不回 invoices 表")

        # 2. 原族未被扰动：读取方依赖 source_type 与 ref_source_id
        assert reverse_move.source_type == "sale_order_reversal"
        assert reverse_move.ref_source_id == sale_order.id

    def test_同一红票重复reverse只留一条反向流水(self, db):
        """source_id_override 改真红票 id 后幂等生效，重复 reverse 不再写第二条。"""
        _sale_order, red_invoice = _build_partial_return_scenario(db)

        eng = InventoryEngine(db)
        reverse_kwargs = dict(
            account_id=ACCOUNT_ID, product_id=PRODUCT_ID, quantity=7,
            unit_cost=Decimal("0"),  # 自动从原 StockMove 取
            source_type="sale_order", source_id=ORDER_ID,
            operator="test", source_id_override=red_invoice.id,
            cause_source_type="invoice", cause_source_id=red_invoice.id,
        )
        eng.reverse(**reverse_kwargs)
        db.flush()
        eng.reverse(**reverse_kwargs)
        db.flush()

        # 按红票计数（而非按 source_id）：同一张红票的起因流水只应有一条
        moves = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.cause_source_id == red_invoice.id,
            StockMove.product_id == PRODUCT_ID,
        ).all()
        assert len(moves) == 1, f"重复 reverse 应只留一条反向流水，实际 {len(moves)} 条"
