"""D-9 回归：退货/冲红时原流水成本快照缺失必须显式报错

原先 `commands/orders/_sale.py` 与 `_cascade.py` 在原 StockMove 缺失或
`unit_cost_l2` 未锁定时静默按 `Decimal("0")` 冲回成本：收入按比例冲了、成本没冲，
利润虚增且不报错。

关键前提（决定了守卫的判定条件）：`StockMove.unit_cost_l2` 的列默认值是
`Decimal('0')`，ORM 写入时传 None 也会落成 0，所以真实故障形态是**值为 0**而不是
None。引擎 `InventoryEngine.outbound()` 写流水时同时锁定
`unit_cost_l2 = average_cost_l4`、`total_cost_l2 = qty × unit_cost`，因此
「unit_cost_l2 为 0 而 total_cost_l2 非 0」只可能来自手工、迁移或损坏数据；
而两者同为 0 是合法的真实零成本快照（如分币成本已由前次出库结转），不能报错。

ADR D-9 同时禁止回退 `Inventory.average_cost_l4`（期间新采购/新销售会产生
无会计意义的退货差异并污染利润表）。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from commands.orders._sale import return_sale_order
from errors import BusinessError

RETURN_ITEMS = [{"product_id": 10, "quantity": 2}]
GUARD_KEYWORD = "未锁定"


def _seed(db, unit_cost, total_cost=Decimal("500"), with_move=True):
    """仅用于损坏历史的拒绝探针，不是可正常退货的业务来源。"""
    db.add(models.Account(id=1, name="测试账本", type="company", code="test",
                          taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, 1)
    db.add(models.TaxpayerTypeHistory(
        account_id=1, taxpayer_type_l3="small_scale",
        effective_period="2026-06", effective_date=date(2026, 6, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 6, 1), is_initial=True))
    db.add(models.Product(id=10, account_id=1, name="测试商品", sku="T1",
                          track_inventory_l3=True))
    db.add(models.SaleOrder(id=100, account_id=1, order_no="XS-001",
                            total_price_l1=Decimal("1000"), tax_amount_l1=Decimal("0"),
                            payment_status="unpaid", status="completed",
                            sale_date_l1=datetime(2026, 6, 15), order_type='retail'))
    db.add(models.SaleItem(id=1, order_id=100, product_id=10, quantity_l1=5,
                           unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0"),
                           total_price_l1=Decimal("1000"), unit_cost_l2=unit_cost))
    if with_move:
        db.add(models.StockMove(id=1, account_id=1, product_id=10,
                                quantity_l1=Decimal("-5"),
                                unit_cost_l2=unit_cost, total_cost_l2=total_cost,
                                source_type="sale_order", source_id=100,
                                move_date_l1=datetime(2026, 6, 15)))
        # 有流水必有 Inventory 缓存行（追踪商品的不变式，reverse 的 P-8 守卫按此判定）；
        # AS-03 口径：账面价值 = Σ(方向 × total_cost)，纯出库夹具为 -total_cost
        db.add(models.Inventory(account_id=1, product_id=10, quantity_l4=-5,
                                average_cost_l4=Decimal("0"),
                                total_value_l4=-total_cost))
    db.flush()


def _call_return(db):
    return return_sale_order(db, 1, "tester", 100, "2026-06-20", "客户退货",
                             RETURN_ITEMS)


def test_成本快照不一致时显式报错而不是按零冲回(db):
    """unit_cost_l2 被列默认值落成 0，但 total_cost_l2 为 500 → 锁定失败，必须报错"""
    _seed(db, unit_cost=None)
    with pytest.raises(BusinessError) as exc:
        _call_return(db)
    details = str(exc.value.data.get("details", ""))
    assert GUARD_KEYWORD in details, f"应报成本未锁定，实际：{details}"


def test_原流水完全缺失时报错(db):
    _seed(db, unit_cost=Decimal("100"), with_move=False)
    with pytest.raises(BusinessError) as exc:
        _call_return(db)
    details = str(exc.value.data.get("details", ""))
    assert "找不到原销售出库流水" in details, f"实际：{details}"


def test_报错前不写入反向流水(db):
    """守卫必须在 InventoryEngine.reverse() 之前触发，否则报错时留下部分写入"""
    _seed(db, unit_cost=None)
    with pytest.raises(BusinessError):
        _call_return(db)
    written = db.query(models.StockMove).filter(
        models.StockMove.source_type == "sale_order_reversal").count()
    assert written == 0, "守卫应在 reverse() 之前触发，不留部分写入"


def _posted_sale(db, product_id, customer_id, *, day, key):
    from commands.base import dispatch
    from commands.orders import CreateNoInvoiceSale
    from schemas.order import NoInvoiceSaleCreate
    from test_support.auth import TEST_ADMIN_USERNAME

    result = dispatch(CreateNoInvoiceSale(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=NoInvoiceSaleCreate(
            customer_id=customer_id, business_date=day, payment_status="unpaid",
            items=[{"product_id": product_id, "quantity": 5, "gross_unit_price": "200.00"}],
            idempotency_key=key, evidence="合成实际有价销售",
        ),
    ), db)
    return db.query(models.SaleOrder).filter_by(account_id=1, id=result["entity_id"]).one()


def _actual_original_sale(db, *, zero_cost):
    """Create natural dated stock facts, including an actually exhausted cent tail.

    Both purchases use strictly positive unit prices. In the zero-cost case the
    first five-item sale books the only cent; the next five-item sale takes the
    remaining stock at its actual zero book value. No fictitious free purchase,
    negative inventory history or direct mutation of the outbound snapshot.
    """
    from commands.base import dispatch
    from commands.orders import CreateNoInvoicePurchase
    from schemas.order import NoInvoicePurchaseCreate
    from test_support.auth import TEST_ADMIN_USERNAME
    from tests.factories import make_customer, make_product, make_supplier

    product = make_product(db, 1)
    customer = make_customer(db, 1)
    supplier = make_supplier(db, 1)
    db.commit()
    pid, cid, sid = product.id, customer.id, supplier.id
    purchase_cost = Decimal("0.01") if zero_cost else Decimal("1000.00")
    purchase = dispatch(CreateNoInvoicePurchase(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=NoInvoicePurchaseCreate(
            supplier_id=sid, business_date=date(2026, 6, 1),
            payment_method="company", payment_status="unpaid", purpose="resale",
            items=[{"product_id": pid, "quantity": 10,
                    "unit_price": "0.001" if zero_cost else "100.00"}],
            idempotency_key="locked-return-stock", evidence="合成实际有价采购",
        ),
    ), db)
    purchase_row = db.query(models.PurchaseOrder).filter_by(
        account_id=1, id=purchase["entity_id"]).one()
    assert purchase_row.total_price_l1 == purchase_cost
    assert purchase_row.inventory_account_code_l3 == "1405"
    inbound = db.query(models.StockMove).filter_by(
        account_id=1, product_id=pid, source_type="purchase_order",
        source_id=purchase_row.id).one()
    assert (inbound.quantity_l1, inbound.total_cost_l2) == (10, purchase_cost)

    if zero_cost:
        earlier = _posted_sale(db, pid, cid, day=date(2026, 6, 14), key="consume-one-cent")
        earlier_stock = db.query(models.StockMove).filter_by(
            account_id=1, product_id=pid, source_type="sale_order", source_id=earlier.id).one()
        assert (earlier_stock.quantity_l1, earlier_stock.total_cost_l2) == (-5, Decimal("0.01"))
        remaining = db.query(models.Inventory).filter_by(account_id=1, product_id=pid).one()
        assert (remaining.quantity_l4, remaining.total_value_l4) == (5, Decimal("0"))

    return _posted_sale(db, pid, cid, day=date(2026, 6, 15), key="locked-return-original"), pid


@pytest.mark.parametrize("unit_cost, total_cost, label", [
    pytest.param(Decimal("100"), Decimal("500"), "成本已锁定应正常退货", id="locked"),
    pytest.param(Decimal("0"), Decimal("0"), "真实零成本快照应正常退货",
                 id="true_zero"),
])
def test_不触发守卫时退货正常走完(signed_db, unit_cost, total_cost, label):
    """正常成本/真正零成本原流水均应完整退货，而不是只测预检不抛。"""
    from commands.base import dispatch
    from commands.orders import ReturnOrder
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount, SaleReturn
    from services.general_ledger_identity import get_existing_ledger_id
    from test_support.auth import TEST_ADMIN_USERNAME

    db = signed_db
    order, pid = _actual_original_sale(db, zero_cost=(total_cost == 0))
    original = db.query(models.StockMove).filter_by(
        account_id=1, product_id=pid, source_type="sale_order", source_id=order.id).one()
    assert (original.quantity_l1, original.unit_cost_l2, original.total_cost_l2) == (
        -5, unit_cost, total_cost), f"{label}：必须先取得真实原销售锁定成本"
    assert order.total_price_l1 == Decimal("1000")
    current = db.query(models.Inventory).filter_by(account_id=1, product_id=pid).one()
    before_quantity, before_value = current.quantity_l4, current.total_value_l4
    assert (before_quantity, before_value) == ((5, Decimal("500")) if total_cost else (0, Decimal("0")))

    key = "locked-return-first"
    result = dispatch(ReturnOrder(
        account_id=1, operator=TEST_ADMIN_USERNAME, order_type="sale", order_id=order.id,
        return_date="2026-06-20", reason="客户退货",
        items=[{"product_id": pid, "quantity": 2}], idempotency_key=key,
    ), db)
    assert result is not None and result.id == order.id, f"{label}：应返回原销售单结果"
    ledger_id = get_existing_ledger_id(db, 1)
    assert ledger_id is not None
    returned = db.query(SaleReturn).filter_by(ledger_id=ledger_id, idempotency_key=key).one()
    assert (returned.original_order_id, returned.customer_id, returned.total_with_tax_l1,
            returned.return_date_l1.date(), returned.status) == (
        order.id, order.customer_id, Decimal("400"), date(2026, 6, 20), "posted")
    assert result.return_receipt["return_id"] == returned.id

    allocated_cost = Decimal("200.00") if total_cost else Decimal("0.00")
    reversal = db.query(models.StockMove).filter_by(
        account_id=1, product_id=pid, source_type="sale_order_reversal",
        source_id=returned.id, ref_source_id=order.id, cause_source_type="sale_return",
        cause_source_id=returned.id).all()
    assert len(reversal) == 1, f"{label}：应真的只写出一笔反向流水"
    assert (reversal[0].quantity_l1, reversal[0].unit_cost_l2, reversal[0].total_cost_l2,
            reversal[0].move_date_l1.date()) == (2, unit_cost, allocated_cost, date(2026, 6, 20))
    allocation = db.query(models.ReturnAllocation).filter_by(
        account_id=1, order_type="sale_order", order_id=order.id, product_id=pid,
        return_type="sale_return", return_id=returned.id).one()
    assert (allocation.original_quantity, allocation.quantity, allocation.original_cost,
            allocation.current_cost, allocation.basis_json["original_move_id"]) == (
        5, 2, total_cost, allocated_cost, original.id)
    db.refresh(current)
    assert (current.quantity_l4, current.total_value_l4) == (
        before_quantity + 2, before_value + allocated_cost)

    voucher = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type="sale_return", source_id=returned.id,
        state="posted", is_reversal=False).one()
    assert (voucher.id, voucher.date_l1) == (returned.move_id, date(2026, 6, 20))
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == ledger_id).all()
    expected = {"6001": Decimal("396.04"), "222103": Decimal("3.96"), "1122": Decimal("-400")}
    if allocated_cost:
        expected.update({"1405": allocated_cost, "6401": -allocated_cost})
    assert len(lines) == len(expected)
    assert {account.code: line.debit_l2 - line.credit_l2 for line, account in lines} == expected
