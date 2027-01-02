"""#471 出库尾差：最后一笔按剩余可结转成本结转，余值归零，成本链路一致。

覆盖：
- 分批出库（每笔 1 件）清空库存：合计出库成本 = 采购成本，余值归零，不出现负余值；
- 一次出清与多次出清总额一致；
- 最后一笔保留舍入依据（cost_basis_json），单价由剩余可结转成本反算（6 位小数）；
- 销售成本（6401）与出库流水合计一致；
- 最后一笔销售部分退货 / 取消：按锁定成本冲回，库存与成本一致；
- 盘亏出库清空库存：凭证金额取锁定出库成本，与 1405 明细一致。
"""
import pytest
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from commands.base import dispatch
from commands.orders import CreateNoInvoicePurchase, CreateNoInvoiceSale, ReturnOrder, CancelOrder
from commands.product_commands import AdjustInventory
from models import Inventory, ReturnAllocation, SaleOrder, StockMove
from models_finance import AccountMoveLine, LedgerAccount
from account_codes import INVENTORY_GOODS, MAIN_BUSINESS_COST
from schemas.order import NoInvoicePurchaseCreate, NoInvoiceSaleCreate
from tests.factories import make_product, make_supplier


def _buy(db, product_id, supplier_id, lines, date=datetime(2026, 6, 1, 10, 0, 0)):
    for qty, price in lines:
        data = NoInvoicePurchaseCreate(
            supplier_id=supplier_id, business_date=date.date(), payment_method="company",
            payment_status="unpaid", purpose="resale",
            items=[{"product_id": product_id, "quantity": qty, "unit_price": price}],
            idempotency_key=f"tail-buy-{uuid4().hex}",
        )
        dispatch(CreateNoInvoicePurchase(account_id=1, operator="user", data=data), db)
    db.flush()


def _sell(db, product_id, qty, price=Decimal("101"), date=datetime(2026, 6, 20, 10, 0, 0)):
    data = NoInvoiceSaleCreate(
        business_date=date.date(), payment_status="unpaid",
        items=[{"product_id": product_id, "quantity": qty, "gross_unit_price": price}],
        idempotency_key=f"tail-sell-{uuid4().hex}",
    )
    result = dispatch(CreateNoInvoiceSale(account_id=1, operator="user", data=data), db)
    db.flush()
    return db.get(SaleOrder, result["entity_id"])


def _pool(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()


def _outbound_moves(db, product_id, source_type="sale_order"):
    return db.query(StockMove).filter(
        StockMove.account_id == 1,
        StockMove.product_id == product_id,
        StockMove.source_type == source_type,
        StockMove.quantity_l1 < 0,
    ).order_by(StockMove.id).all()


def _account_net(db, code):
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code == code).all()
    return sum((Decimal(str(d or 0)) - Decimal(str(c or 0)) for d, c in rows), Decimal("0"))


class TestSplitOutboundTail:
    def test_twenty_single_outbounds_close_to_zero_and_cogs_matches(self, db):
        cogs0 = _account_net(db, MAIN_BUSINESS_COST)
        inv0 = _account_net(db, INVENTORY_GOODS)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (20, Decimal("200.10"))
        assert Decimal(str(pool.average_cost_l4)) == Decimal("10.005000")

        for _ in range(20):
            _sell(db, product.id, 1)

        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
        assert Decimal(str(pool.average_cost_l4)) == Decimal("0")

        moves = _outbound_moves(db, product.id)
        assert len(moves) == 20
        assert [Decimal(str(m.total_cost_l2)) for m in moves[:19]] == [Decimal("10.01")] * 19
        last = moves[-1]
        assert Decimal(str(last.total_cost_l2)) == Decimal("9.91")
        assert Decimal(str(last.unit_cost_l2)) == Decimal("9.91")
        assert sum(Decimal(str(m.total_cost_l2)) for m in moves) == Decimal("200.10")

        basis = last.cost_basis_json
        assert basis == {
            "rule": "last_outbound_remaining_value",
            "quantity": "1",
            "average_cost": "10.005000",
            "computed_cost": "10.01",
            "remaining_value": "9.91",
            "booked_cost": "9.91",
            "rounding_tail": "-0.10",
            "rounding": "ROUND_HALF_UP/0.01",
        }
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("200.10")
        assert _account_net(db, INVENTORY_GOODS) - inv0 == Decimal("0.00")

    def test_once_vs_split_total_cost_consistent(self, db):
        cogs0 = _account_net(db, MAIN_BUSINESS_COST)
        inv0 = _account_net(db, INVENTORY_GOODS)
        supplier = make_supplier(db, 1)
        once = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        split = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        for product in (once, split):
            _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])

        _sell(db, once.id, 20)
        for _ in range(20):
            _sell(db, split.id, 1)

        db.expire_all()
        for product in (once, split):
            pool = _pool(db, product.id)
            assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
            moves = _outbound_moves(db, product.id)
            assert sum(Decimal(str(m.total_cost_l2)) for m in moves) == Decimal("200.10")

        once_move = _outbound_moves(db, once.id)[0]
        assert Decimal(str(once_move.total_cost_l2)) == Decimal("200.10")
        assert Decimal(str(once_move.unit_cost_l2)) == Decimal("10.005000")
        assert once_move.cost_basis_json is None
        assert _outbound_moves(db, split.id)[-1].cost_basis_json["rounding_tail"] == "-0.10"
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("400.20")
        assert _account_net(db, INVENTORY_GOODS) - inv0 == Decimal("0.00")

    def test_last_outbound_multi_quantity_locks_unit_cost_and_cogs(self, db):
        cogs0 = _account_net(db, MAIN_BUSINESS_COST)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])
        for _ in range(17):
            _sell(db, product.id, 1)
        tail_order = _sell(db, product.id, 3)

        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
        last = _outbound_moves(db, product.id)[-1]
        assert Decimal(str(last.total_cost_l2)) == Decimal("29.93")
        assert Decimal(str(last.unit_cost_l2)) == Decimal("9.976667")
        assert last.cost_basis_json["rule"] == "last_outbound_remaining_value"
        assert last.cost_basis_json["quantity"] == "3"
        assert last.cost_basis_json["computed_cost"] == "30.02"
        assert last.cost_basis_json["remaining_value"] == "29.93"
        assert last.cost_basis_json["rounding_tail"] == "-0.09"
        assert Decimal(str(tail_order.items[0].unit_cost_l2)) == Decimal("9.976667")
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("200.10")

    def test_partial_return_of_tail_sale_uses_locked_total_cost(self, db):
        cogs0 = _account_net(db, MAIN_BUSINESS_COST)
        inv0 = _account_net(db, INVENTORY_GOODS)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])
        for _ in range(17):
            _sell(db, product.id, 1)
        tail_order = _sell(db, product.id, 3)
        db.flush()

        dispatch(ReturnOrder(
            order_type="sale", account_id=1, operator="user",
            order_id=tail_order.id, return_date="2026-06-25", reason="部分退货",
            items=[{"product_id": product.id, "quantity": 1}],
            idempotency_key=f"tail-return-{uuid4().hex}",
        ), db)
        db.flush()

        allocation = db.query(ReturnAllocation).filter(
            ReturnAllocation.order_id == tail_order.id,
            ReturnAllocation.product_id == product.id,
        ).one()
        assert Decimal(str(allocation.original_cost)) == Decimal("29.93")
        assert Decimal(str(allocation.current_cost)) == Decimal("9.98")

        reversal = db.query(StockMove).filter(
            StockMove.product_id == product.id,
            StockMove.quantity_l1 > 0,
            StockMove.cause_source_type == "sale_return",
        ).one()
        assert Decimal(str(reversal.total_cost_l2)) == Decimal("9.98")

        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (1, Decimal("9.98"))
        assert Decimal(str(pool.average_cost_l4)) == Decimal("9.98")
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("190.12")

        # 余下 1 件再卖：清空时按剩余可结转成本 9.98 结转，累计 COGS 回到采购总成本
        _sell(db, product.id, 1, date=datetime(2026, 6, 26, 10, 0))
        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("200.10")
        assert _account_net(db, INVENTORY_GOODS) - inv0 == Decimal("0.00")

    def test_cancel_tail_sale_restores_locked_cost(self, db):
        cogs0 = _account_net(db, MAIN_BUSINESS_COST)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])
        for _ in range(19):
            _sell(db, product.id, 1)
        tail_order = _sell(db, product.id, 1)
        db.flush()
        assert _pool(db, product.id).quantity_l4 == 0

        dispatch(CancelOrder(order_type="sale", account_id=1, operator="user",
                             order_id=tail_order.id), db)
        db.flush()
        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (1, Decimal("9.91"))
        assert Decimal(str(pool.average_cost_l4)) == Decimal("9.91")
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("190.19")

        _sell(db, product.id, 1)
        db.expire_all()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
        assert _account_net(db, MAIN_BUSINESS_COST) - cogs0 == Decimal("200.10")


class TestInventoryLossTail:
    def test_loss_adjustment_voucher_matches_locked_outbound_cost(self, db):
        inv0 = _account_net(db, INVENTORY_GOODS)
        bridge0 = _account_net(db, "1901")
        loss0 = _account_net(db, "6601")
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        _buy(db, product.id, supplier.id, [(10, Decimal("10.00")), (10, Decimal("10.01"))])
        for _ in range(19):
            _sell(db, product.id, 1)
        db.flush()
        assert Decimal(str(_pool(db, product.id).total_value_l4)) == Decimal("9.91")

        dispatch(AdjustInventory(
            account_id=1, operator="user", product_id=product.id,
            quantity=0, adjust_date="2026-06-25", reason="盘亏",
            approved=True, gain_account_code="6601",
            idempotency_key=f"tail-adjust-{uuid4().hex}",
        ), db)
        db.flush()
        db.expire_all()

        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
        move = _outbound_moves(db, product.id, source_type="inventory_adjustment")[-1]
        assert Decimal(str(move.total_cost_l2)) == Decimal("9.91")
        assert Decimal(str(move.unit_cost_l2)) == Decimal("9.91")
        assert move.cost_basis_json["rounding_tail"] == "-0.10"
        # 1901 过渡已转销，盘亏净额 9.91；1405 明细账与总账同时归零
        assert _account_net(db, "1901") - bridge0 == Decimal("0.00")
        assert _account_net(db, "6601") - loss0 == Decimal("9.91")
        assert _account_net(db, INVENTORY_GOODS) - inv0 == Decimal("0.00")
