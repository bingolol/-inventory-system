"""普通发票采购不得抵扣进项税 —— 快捷接口端到端回归

场景（bigboss 复现）：一般纳税人通过 POST /api/invoices/quick 录入 1% 增值税
普通发票，不含税 100、税 1、含税 101，个人垫付并自动采购。
正确口径：普通发票不属于增值税扣税凭证，税额不得计入 222102 进项税额，
应随存货成本入账（借 1405 = 101，贷 2241 = 101），库存报表为 101。

边界：
- 已勾选/未勾选专票：一般纳税人仍按可抵扣挂 222102（申报层只计已认证）。
- 小规模纳税人：专票/普票一律不抵扣，价税合计入成本。
- 票种未知（无发票的采购单）：不得推断可抵扣，见 unit/test_engine_finance.py。
"""
import uuid
from decimal import Decimal

from sqlalchemy import text

from factories import api_create_product
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _switch_to_general(client):
    account_id = get_account_id()
    response = client.put(f"/api/accounts/{account_id}", json={
        "name": "虚构一般纳税人账本", "taxpayer_type": "general",
        "effective_date": "2026-01-01", "basis": "测试一般纳税人登记",
    }, headers=_headers())
    assert response.status_code == 200, response.text


def _quick_purchase(client, product_id, *, invoice_type, tax_rate,
                    amount_with_tax, tax_amount, unit_price, quantity=1,
                    payment_method="private_advance", items=None):
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"VAT-{uuid.uuid4().hex[:10]}",
        "direction": "in",
        "invoice_type": invoice_type,
        "amount_with_tax": amount_with_tax,
        "tax_rate": tax_rate,
        "tax_amount": tax_amount,
        "counterparty_name": "虚构供应商",
        "seller_name": "虚构供应商",
        "buyer_name": "本账本",
        "issue_date": "2026-06-15",
        "purchase_order_action": "auto_create",
        "payment_method": payment_method,
        "items": items or [{
            "product_id": product_id,
            "quantity": quantity,
            "unit_price": unit_price,
            "tax_rate": tax_rate,
        }],
    }
    if payment_method == "private_advance":
        # 垫付链合并后的必填口径：实际采购日期、垫付日期、垫付人缺一不可
        payload.update({

            "business_date": "2026-06-14",
            "advance_date": "2026-06-16",
            "advancer_name": "虚构垫付人",
        })
    response = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _amounts(db, order_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"采购单 #{order_id} 未生成凭证"
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }


def _stock(db, order_id, product_id):
    move = db.query(StockMove).filter(
        StockMove.source_type == "purchase_order",
        StockMove.source_id == order_id,
        StockMove.product_id == product_id,
    ).one()
    inventory = db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == product_id,
    ).one()
    return move, inventory


class TestOrdinaryInvoiceCannotDeduct:
    """一般纳税人取得普通发票：税额并入存货成本，不计进项税"""

    def test_personal_advance_repro(self, client, db):
        """bigboss 复现场景：1% 普票 100+1=101，个人垫付自动采购"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="ordinary", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
        )
        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()

        # 根因回归：订单必须落发票号，否则凭证引擎查不到票种
        assert order.auto_generated_from == data["invoice_no"]

        amounts = _amounts(db, order.id)
        assert "222102" not in amounts, "普通发票税额不得计入可抵扣进项税额"
        assert amounts["1405"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2241"] == (Decimal("0"), Decimal("101.00"))

        stock_move, inventory = _stock(db, order.id, product_id)
        assert stock_move.total_cost_l2 == Decimal("101.00")
        assert inventory.total_value_l4 == Decimal("101.00")
        assert inventory.average_cost_l4 == Decimal("101.00")

    def test_company_payment_repro(self, client, db):
        """公司采购同样不抵扣：借 1405 = 101，贷 2202 = 101"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="ordinary", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
            payment_method="company",
        )
        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()

        amounts = _amounts(db, order.id)
        assert "222102" not in amounts
        assert amounts["1405"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2202"] == (Decimal("0"), Decimal("101.00"))

    def test_multi_line_cost_matches_inventory(self, client, db):
        """零税额多行普通发票：凭证存货金额与库存流水合计必须一致"""
        _switch_to_general(client)
        product_a, _ = api_create_product(client, _headers())
        product_b, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_a, invoice_type="ordinary", tax_rate="0.00",
            amount_with_tax="200.01", tax_amount="0.00", unit_price="100.00",
            items=[
                {"product_id": product_a, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.00"},
                {"product_id": product_b, "quantity": 1,
                 "unit_price": "100.01", "tax_rate": "0.00"},
            ],
        )
        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()
        amounts = _amounts(db, order.id)
        assert "222102" not in amounts
        assert amounts["1405"] == (Decimal("200.01"), Decimal("0"))

        moves = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order",
            StockMove.source_id == order.id,
        ).all()
        assert len(moves) == 2
        assert sum((m.total_cost_l2 for m in moves), Decimal("0")) == amounts["1405"][0]

        inventories = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id.in_([product_a, product_b]),
        ).all()
        assert sum((i.total_value_l4 for i in inventories), Decimal("0")) == amounts["1405"][0]


    def test_ordinary_invoice_purchase_return_is_balanced(self, client, db):
        """普通发票采购退货：按价税合计冲库存与应付，不产生进项转出"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="ordinary", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
            payment_method="company",
        )
        order_id = data["related_order_id"]
        response = client.post(f"/api/purchases/{order_id}/return", json={
            "return_date": "2026-06-20",
            "reason": "虚构退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        }, headers=_headers())
        assert response.status_code == 200, response.text

        move = db.query(AccountMove).filter(
            AccountMove.move_type == "purchase_return",
        ).one()
        rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                        AccountMoveLine.credit_l2).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id).all()
        amounts = {
            code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows
        }
        assert "222102" not in amounts, "普票采购退货不得做进项税转出"
        assert amounts["2202"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["1405"] == (Decimal("0"), Decimal("101.00"))

        reversal = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.ref_source_id == order_id,
        ).one()
        assert reversal.quantity_l1 == -1
        assert reversal.total_cost_l2 == Decimal("101.00")

        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 0
        assert inventory.total_value_l4 == Decimal("0")

    def test_return_rejects_null_original_stock_move_cost(self, client, db):
        """原入库流水存在但成本为空：拒绝退货，不得改用票面金额顶替。"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="ordinary", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
            payment_method="company",
        )
        order_id = data["related_order_id"]

        move = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order",
            StockMove.source_id == order_id,
            StockMove.product_id == product_id,
            StockMove.quantity_l1 > 0,
        ).one()
        # 模拟历史脏数据：临时摘掉真相源触发器、绕过 ORM 禁改护栏直接写库
        import database
        from migrations import immutable_triggers

        try:
            db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_stock_moves"))
            db.execute(text("UPDATE stock_moves SET total_cost_l2 = NULL WHERE id = :id"),
                       {"id": move.id})
            db.commit()
        finally:
            immutable_triggers.run(database._engine)
        db.expire_all()

        before_moves = db.query(AccountMove).count()

        response = client.post(f"/api/purchases/{order_id}/return", json={
            "return_date": "2026-06-20",
            "reason": "虚构退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        }, headers=_headers())
        assert response.status_code == 422, response.text
        assert "TRUTH_SOURCE_FIELD_MISSING" in response.text

        db.expire_all()
        assert db.query(AccountMove).count() == before_moves


class TestSpecialInvoiceDeductionBoundaries:
    """专票边界：勾选与否在账面都挂 222102；申报只计已认证"""

    def test_uncertified_special_still_books_input_tax(self, client, db):
        """未勾选专票：借 1405=100、借 222102=1，库存成本不含税"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="special", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
        )
        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()

        invoice = db.query(Invoice).filter(Invoice.id == data["id"]).one()
        assert invoice.certification_status_l3 != "certified"

        amounts = _amounts(db, order.id)
        assert amounts["222102"] == (Decimal("1.00"), Decimal("0"))
        assert amounts["1405"] == (Decimal("100.00"), Decimal("0"))
        assert amounts["2241"] == (Decimal("0"), Decimal("101.00"))

        stock_move, inventory = _stock(db, order.id, product_id)
        assert stock_move.total_cost_l2 == Decimal("100.00")
        assert inventory.total_value_l4 == Decimal("100.00")

    def test_certified_special_books_input_tax(self, client, db):
        """已勾选专票：认证后仍为 222102=1，账面口径与未勾选一致"""
        _switch_to_general(client)
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="special", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
        )
        response = client.post(f"/api/invoices/{data['id']}/certify",
                               json={"certification_date": "2026-06-20"},
                               headers=_headers())
        assert response.status_code == 200, response.text

        invoice = db.query(Invoice).filter(Invoice.id == data["id"]).one()
        assert invoice.certification_status_l3 == "certified"

        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()
        amounts = _amounts(db, order.id)
        assert amounts["222102"] == (Decimal("1.00"), Decimal("0"))
        assert amounts["1405"] == (Decimal("100.00"), Decimal("0"))


class TestSmallScaleCannotDeduct:
    """小规模纳税人：专票/普票进项税一律不抵扣"""

    def test_small_scale_special_invoice_not_deducted(self, client, db):
        product_id, _ = api_create_product(client, _headers())

        data = _quick_purchase(
            client, product_id, invoice_type="special", tax_rate="0.01",
            amount_with_tax="101.00", tax_amount="1.00", unit_price="100.00",
        )
        order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data["related_order_id"]).one()

        amounts = _amounts(db, order.id)
        assert "222102" not in amounts
        assert amounts["1405"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2241"] == (Decimal("0"), Decimal("101.00"))

        stock_move, inventory = _stock(db, order.id, product_id)
        assert stock_move.total_cost_l2 == Decimal("101.00")
        assert inventory.total_value_l4 == Decimal("101.00")
