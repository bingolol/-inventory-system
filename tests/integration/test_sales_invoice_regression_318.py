"""#318 有票销售关联与防重复回归（业务接口层 + 数据库形状）。

覆盖五条链路，判据一律落在库里的真相源上（StockMove / AccountMove /
Receipt / Inventory），不只断言状态文本：

1. 销项发票 quick + auto_create：销售单、出库流水、COGS 凭证各只发生一次；
   同一发票号重复提交返回 409 重复号，库存/流水/凭证不重复。
2. link_existing：已有足额发票驱动的原单，不允许第二张足额蓝票超额关联；
   不新增发票、不新增 StockMove、不重复 COGS、不重复应收。
3. 多次收款：价税合计 1010 分 300 + 710 两次收款 → partial→paid，
   应收余额归零，累计净收款口径等于价税合计。
4. 部分销售退货（/api/sales/{id}/return）：库存回补、COGS 冲回、应收减少，
   原出库流水不被改写，退货只冲减一次。
5. 取消/恢复：取消回补库存并冲红凭证；恢复后重新扣减一次，不重复也不漏记。
"""
import uuid
from decimal import Decimal

import pytest

import models
from factories import (
    api_create_bank_account, api_create_customer, api_create_opening_stock, api_create_product,
)
from helpers import make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, SaleReturn

pytestmark = pytest.mark.integration

ACCOUNT_ID = 1
H = make_headers(operator="user", account_id=ACCOUNT_ID)

AS_OF = "2026-12-31"
ZERO = Decimal("0.00")
# 期初库存 10 件 × 采购价 10.00：移动加权平均成本固定 10.00
UNIT_COST = Decimal("10.00")
OPENING_STOCK = 10


def _tag():
    return uuid.uuid4().hex[:8]


def _tracked_product(client, *, stock=OPENING_STOCK, unit_cost="10.00"):
    """有库存的实物商品；期初存货经期初余额的 items 入库，流水成本即移动加权均价。"""
    product_id, _ = api_create_product(
        client, H, name=f"虚构有票库存品{_tag()}", track_inventory=True,
        purchase_price=unit_cost, sale_price="100.00", min_stock=0,
    )
    api_create_opening_stock(client, H, [(product_id, stock, unit_cost)],
                             date="2026-06-01")
    return product_id


def _service_product(client):
    product_id, _ = api_create_product(
        client, H, name=f"虚构有票服务{_tag()}", track_inventory=False,
        min_stock=0, initial_stock=0,
    )
    return product_id


def _customer(client):
    customer_id, _ = api_create_customer(client, H, name=f"虚构有票客户{_tag()}")
    name = client.get(f"/api/customers/{customer_id}", headers=H).json()["name"]
    return customer_id, name


def _quick_sale(client, *, product_id, customer_name, quantity, unit_price,
                gross, tax_rate="0", tax_amount="0", issue_date="2026-06-15",
                invoice_no=None, **extra):
    """销项发票 quick 录入；默认 auto_create，extra 可覆盖为 link_existing。"""
    payload = {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no or f"INV-318-{_tag()}",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": str(gross),
        "tax_rate": tax_rate,
        "tax_amount": str(tax_amount),
        "counterparty_name": customer_name,
        "seller_name": "本公司",
        "buyer_name": customer_name,
        "issue_date": issue_date,
        "business_date": issue_date,
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": str(unit_price), "tax_rate": tax_rate}],
    }
    payload.update(extra)
    return client.post("/api/invoices/quick", json=payload, headers=H)


def _order(client, order_id):
    response = client.get(f"/api/sales/{order_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _stock(db, product_id):
    row = db.query(models.Inventory).filter(
        models.Inventory.account_id == ACCOUNT_ID,
        models.Inventory.product_id == product_id,
    ).one()
    return Decimal(str(row.quantity_l4))


def _moves(db, source_type, source_id):
    return db.query(models.StockMove).filter(
        models.StockMove.source_type == source_type,
        models.StockMove.source_id == source_id,
    ).order_by(models.StockMove.id).all()


def _vouchers(db, source_type, source_id):
    return db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
    ).order_by(AccountMove.id).all()


def _lines(db, move):
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        AccountMoveLine.move_id == move.id,
    ).all()
    return {code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows}


def _receivable(client, customer_id):
    response = client.get(
        f"/api/finance/receivable/partner/{customer_id}",
        params={"partner_type": "customer", "as_of_date": AS_OF}, headers=H,
    )
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["balance"]))


def _receipt(client, order_id, amount, receipt_date):
    bank_id, _ = api_create_bank_account(client, H)
    return client.post("/api/receipts", json={
        "sale_order_id": order_id,
        "amount": str(amount),
        "receipt_date": f"{receipt_date}T00:00:00",
        "receipt_method": "company",
        "bank_account_id": bank_id,
        "description": "虚构有票销售收款",
    }, headers=H)


class TestAutoCreateInvoicePostsOnce:
    """场景 1：开票驱动销售单，出库与 COGS 只发生一次；重复票被拒绝。"""

    def test_single_invoice_posts_stock_and_cogs_once_and_duplicate_rejected(self, client, db):
        product_id = _tracked_product(client)
        customer_id, customer_name = _customer(client)
        invoice_no = f"INV-318-A-{_tag()}"

        first = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=2, unit_price="100.00", gross="200.00", invoice_no=invoice_no,
        )
        assert first.status_code == 200, first.text
        order_id = first.json()["data"]["related_order_id"]
        assert first.json()["data"]["related_order_type"] == "sale_order"

        db.expire_all()
        # 销售单只生成一张（发票驱动唯一入口）
        assert db.query(models.SaleOrder).filter(
            models.SaleOrder.customer_id == customer_id).count() == 1
        # 出库流水一条，成本按期初均价锁定
        outbound = _moves(db, "sale_order", order_id)
        assert len(outbound) == 1, outbound
        assert Decimal(str(outbound[0].quantity_l1)) == Decimal("-2")
        assert Decimal(str(outbound[0].unit_cost_l2)) == UNIT_COST
        assert Decimal(str(outbound[0].total_cost_l2)) == Decimal("20.00")
        # COGS 凭证一份：借 6401 / 贷 1405 各 20，应收 200
        vouchers = _vouchers(db, "sale_order", order_id)
        assert len(vouchers) == 1, vouchers
        assert vouchers[0].is_reversal is False
        amounts = _lines(db, vouchers[0])
        assert amounts["1122"] == (Decimal("200.00"), ZERO)
        assert amounts["6401"] == (Decimal("20.00"), ZERO)
        assert amounts["1405"] == (ZERO, Decimal("20.00"))
        assert _stock(db, product_id) == Decimal("8")
        assert _receivable(client, customer_id) == Decimal("200.00")

        # 同一发票号重复提交：409 重复号，且不产生第二套库存/凭证
        duplicate = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=2, unit_price="100.00", gross="200.00", invoice_no=invoice_no,
        )
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"

        db.expire_all()
        assert db.query(models.SaleOrder).filter(
            models.SaleOrder.customer_id == customer_id).count() == 1
        assert len(_moves(db, "sale_order", order_id)) == 1
        assert len(_vouchers(db, "sale_order", order_id)) == 1
        assert _stock(db, product_id) == Decimal("8")
        assert _receivable(client, customer_id) == Decimal("200.00")


class TestLinkExistingInvoiceDoesNotRepost:
    """场景 2：足额原单禁止再关联同额蓝票，不重做出库/成本/应收。"""

    def test_link_existing_second_invoice_only_links(self, client, db):
        product_id = _tracked_product(client)
        customer_id, customer_name = _customer(client)

        first = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=1, unit_price="100.00", gross="100.00",
        )
        assert first.status_code == 200, first.text
        order_id = first.json()["data"]["related_order_id"]

        db.expire_all()
        assert _stock(db, product_id) == Decimal("9")
        assert len(_moves(db, "sale_order", order_id)) == 1
        assert len(_vouchers(db, "sale_order", order_id)) == 1
        assert _receivable(client, customer_id) == Decimal("100.00")

        from tests.integration.test_red_invoice_lines import _business_rows
        before = _business_rows(db)
        linked = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=1, unit_price="100.00", gross="100.00",
            sale_order_action="link_existing", related_order_id=order_id,
        )
        assert linked.status_code == 422, linked.text
        assert linked.json()["error"]["code"] == "VALIDATION_ERROR"
        assert "累计蓝票价税合计" in linked.json()["error"]["data"]["details"]
        assert _business_rows(db) == before

        db.expire_all()
        # 原足额销项票及实际关联必须保留。
        invoices = db.query(models.Invoice).filter(
            models.Invoice.related_order_type == "sale_order",
            models.Invoice.related_order_id == order_id,
        ).all()
        assert len(invoices) == 1, invoices
        # 关联票不再触发出库/成本/应收
        assert db.query(models.StockMove).filter(
            models.StockMove.source_type == "sale_order").count() == 1
        assert len(_moves(db, "sale_order", order_id)) == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order").count() == 1
        assert _stock(db, product_id) == Decimal("9")
        assert _receivable(client, customer_id) == Decimal("100.00")


class TestSaleMultipleReceipts:
    """场景 3：同一销售单价税合计 1010，分 300 + 710 收款。"""

    def test_two_receipts_partial_then_paid_and_clear_receivable(self, client, db):
        product_id = _service_product(client)
        customer_id, customer_name = _customer(client)

        created = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=1, unit_price="1000.00", gross="1010.00",
            tax_rate="0.01", tax_amount="10.00",
        )
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["related_order_id"]
        assert Decimal(str(_order(client, order_id)["total_price"])) == Decimal("1010.00")
        assert _order(client, order_id)["payment_status"] == "unpaid"
        assert _receivable(client, customer_id) == Decimal("1010.00")

        first = _receipt(client, order_id, "300.00", "2026-07-01")
        assert first.status_code == 200, first.text
        assert _order(client, order_id)["payment_status"] == "partial"
        assert _receivable(client, customer_id) == Decimal("710.00")

        second = _receipt(client, order_id, "710.00", "2026-07-02")
        assert second.status_code == 200, second.text
        assert _order(client, order_id)["payment_status"] == "paid"
        assert _receivable(client, customer_id) == ZERO

        db.expire_all()
        receipts = db.query(models.Receipt).filter(
            models.Receipt.settled_entity_type == "sale_order",
            models.Receipt.settled_entity_id == order_id,
        ).order_by(models.Receipt.id).all()
        assert len(receipts) == 2, receipts
        # 累计净收款口径 = 两笔各记一次、合计等于价税合计（无重复入账）
        assert sum(Decimal(str(r.amount_l1)) for r in receipts) == Decimal("1010.00")
        # 每笔收款各一张收款凭证，没有多记
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "receipt").count() == 2


class TestPartialSaleReturn:
    """场景 4：部分销售退货，库存/成本/应收各只冲减一次。"""

    def test_partial_return_restores_stock_reverses_cogs_and_reduces_receivable(self, client, db):
        product_id = _tracked_product(client)
        customer_id, customer_name = _customer(client)

        created = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=4, unit_price="100.00", gross="400.00",
        )
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["related_order_id"]

        db.expire_all()
        assert _stock(db, product_id) == Decimal("6")
        assert _receivable(client, customer_id) == Decimal("400.00")
        sale_voucher = _vouchers(db, "sale_order", order_id)[0]
        assert _lines(db, sale_voucher)["6401"] == (Decimal("40.00"), ZERO)

        returned = client.post(f"/api/sales/{order_id}/return", json={
            "return_date": "2026-06-20",
            "reason": "虚构部分退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        }, headers=H)
        assert returned.status_code in (200, 201), returned.text

        db.expire_all()
        # 原出库流水不被改写：仍只有一条 -4
        outbound = _moves(db, "sale_order", order_id)
        assert len(outbound) == 1, outbound
        assert Decimal(str(outbound[0].quantity_l1)) == Decimal("-4")
        assert Decimal(str(outbound[0].total_cost_l2)) == Decimal("40.00")
        # 退货另记一条反向流水：+1 件、成本 10（原流水锁定单价）
        reversals = db.query(models.StockMove).filter(
            models.StockMove.source_type == "sale_order_reversal",
            models.StockMove.ref_source_id == order_id,
            models.StockMove.product_id == product_id,
        ).all()
        assert len(reversals) == 1, reversals
        assert Decimal(str(reversals[0].quantity_l1)) == Decimal("1")
        assert Decimal(str(reversals[0].unit_cost_l2)) == UNIT_COST
        assert Decimal(str(reversals[0].total_cost_l2)) == Decimal("10.00")
        assert _stock(db, product_id) == Decimal("7")
        # COGS 冲回：唯一一张销售退货凭证，借 1405 / 贷 6401 各 10，应收减 100。
        # 凭证来源按退货单关联：反向流水的 source_id 是冲红族幂等键，与退货凭证
        # 来源合法不同号，不能当查凭证的键。
        sale_returns = db.query(SaleReturn).filter(
            SaleReturn.original_order_id == order_id).all()
        assert len(sale_returns) == 1, sale_returns
        return_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return",
            AccountMove.source_id == sale_returns[0].id,
        ).all()
        assert len(return_moves) == 1, return_moves
        amounts = _lines(db, return_moves[0])
        assert amounts["1122"] == (ZERO, Decimal("100.00"))
        assert amounts["1405"] == (Decimal("10.00"), ZERO)
        assert amounts["6401"] == (ZERO, Decimal("10.00"))
        assert amounts["6001"] == (Decimal("100.00"), ZERO)
        # 凭证合计取借方合计：冲收入 100 + 库存回补成本 10 = 110
        assert Decimal(str(return_moves[0].amount_total_l2)) == Decimal("110.00")
        # 不重复冲减：退货凭证全局只有这一张
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return").count() == 1
        assert _receivable(client, customer_id) == Decimal("300.00")


class TestCancelAndRestore:
    """场景 5：删除回补库存并冲红凭证，原单不可恢复。"""

    def test_cancel_restores_stock_and_never_deducts_again(self, client, db):
        product_id = _tracked_product(client)
        customer_id, customer_name = _customer(client)

        created = _quick_sale(
            client, product_id=product_id, customer_name=customer_name,
            quantity=2, unit_price="100.00", gross="200.00",
        )
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["related_order_id"]

        db.expire_all()
        assert _stock(db, product_id) == Decimal("8")

        cancelled = client.post(f"/api/sales/{order_id}/cancel", headers=H)
        assert cancelled.status_code in (200, 201), cancelled.text
        db.expire_all()
        assert _order(client, order_id)["status"] == "cancelled"
        # 取消：库存回补 +2，凭证冲红，应收归零
        assert _stock(db, product_id) == Decimal("10")
        cancel_reversals = _moves(db, "sale_order_reversal", order_id)
        assert len(cancel_reversals) == 1, cancel_reversals
        assert Decimal(str(cancel_reversals[0].quantity_l1)) == Decimal("2")
        vouchers = _vouchers(db, "sale_order", order_id)
        assert len([v for v in vouchers if v.is_reversal]) == 1
        assert len([v for v in vouchers if not v.is_reversal]) == 1
        assert _receivable(client, customer_id) == ZERO

        restored = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                              headers=H)
        assert restored.status_code == 409 and "ORDER_NOT_EDITABLE" in restored.text, restored.text
        db.expire_all()
        assert _order(client, order_id)["status"] == "cancelled"
        # 拒绝恢复，库存与冲销流水不变
        assert _stock(db, product_id) == Decimal("10")
        outbound = _moves(db, "sale_order", order_id)
        assert len(outbound) == 1, outbound
        assert all(Decimal(str(m.quantity_l1)) == Decimal("-2") for m in outbound)
        assert all(Decimal(str(m.total_cost_l2)) == Decimal("20.00") for m in outbound)
        assert len(_moves(db, "sale_order_reversal", order_id)) == 1
        # 只有原销售凭证，成本按 20 记
        positive = [v for v in _vouchers(db, "sale_order", order_id) if not v.is_reversal]
        assert len(positive) == 1, positive
        assert all(_lines(db, v)["6401"] == (Decimal("20.00"), ZERO) for v in positive)
        assert _receivable(client, customer_id) == ZERO
