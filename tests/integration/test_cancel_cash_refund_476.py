"""#476 整单取消显式「已实际退款」与批量冲销凭证口径。

验收口径：
- 默认仍拒绝（#462）；显式 cash_handling=refund 时取消同时复用单笔红冲逐笔冲销关联收付款；
- 逐笔冲销后取消 vs 整单取消并已实际退款：同一经济事实两条路径余额、凭证关联与净影响一致；
- 已冲销的收付款不重复冲销、不生成重复反向凭证；
- 拒绝/失败时保留原业务状态，不留半笔记录；
- 全部取消入口（专用 /cancel、网页 PUT 状态/items=[]/items 非空、MCP 取消工具、普通改状态）口径一致；
- 红字发票级联冲红也逐笔冲红收款凭证。
"""
import uuid
from decimal import Decimal

import pytest

import models
from commands.base import dispatch
from commands.orders import UpdateOrderFields
from enums import OrderStatus
from errors import BusinessError, ErrorCode
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_sale,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models_finance import AccountMove, LedgerAccount

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始，期初余额日期不会互相冲突。"""
    yield


def _tag():
    return uuid.uuid4().hex[:8]


def _seed_opening(client, *, items=None, bank="1000.00"):
    """建银行账户并一次性建立期初：银行余额 +（可选）期初存货明细。"""
    bank_id, _ = api_create_bank_account(client, H)
    items = items or []
    inventory_value = sum(
        (Decimal(str(it["quantity"])) * Decimal(str(it["unit_cost"])) for it in items),
        Decimal("0"),
    )
    paid_in = Decimal(str(bank)) + inventory_value
    payload = {
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": str(bank),
        "accounts_receivable": "0",
        "inventory_value": str(inventory_value),
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": str(paid_in), "retained_earnings": "0",
        "force": False,
    }
    if items:
        payload["items"] = items
    resp = client.post("/api/opening-balances", json=payload, headers=H)
    assert resp.status_code == 200, resp.text
    return bank_id


def _new_paid_sale(client, *, product_id, customer_id, bank_id, quantity=2, gross="101.00",
                   receipt_date="2026-06-08T00:00:00"):
    """无票销售 + 公司账户全额收款。"""
    created = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": quantity, "gross_unit_price": gross}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=H)
    assert created.status_code == 200, created.text
    sale_id = created.json()["data"]["sale_id"]
    amount = (Decimal(str(quantity)) * Decimal(str(gross))).quantize(Decimal("0.01"))
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "amount": str(amount),
        "receipt_date": receipt_date,
        "receipt_method": "company", "bank_account_id": bank_id,
        "description": "虚构收款",
    }, headers=H)
    assert receipt.status_code in (200, 201), receipt.text
    return sale_id, field(receipt.json(), "entity_id"), amount


def _new_paid_purchase(client, *, product_id, supplier_id, bank_id, quantity=2, unit_price="50.00",
                       payment_date="2026-10-05T00:00:00"):
    """无票采购 + 公司账户全额付款。"""
    created = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
        "idempotency_key": f"seed-{_tag()}",
        "evidence": "虚构签收单 2026-06-01",
    }, headers=H)
    assert created.status_code == 200, created.text
    purchase_id = created.json()["data"]["purchase_id"]
    amount = (Decimal(str(quantity)) * Decimal(str(unit_price))).quantize(Decimal("0.01"))
    payment = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id, "amount": str(amount),
        "payment_date": payment_date,
        "bank_account_id": bank_id, "description": "虚构付款",
    }, headers=H)
    assert payment.status_code in (200, 201), payment.text
    return purchase_id, field(payment.json(), "entity_id"), amount


def _snapshot(db):
    """业务状态全量快照：拒绝/失败前后应逐项相等。"""
    db.expire_all()
    moves = db.query(AccountMove).filter_by(state="posted").order_by(AccountMove.id).all()
    codes = {row.id: row.code for row in db.query(LedgerAccount)}
    balances = {}
    for move in moves:
        for line in move.line_ids:
            code = codes[line.ledger_account_id]
            balances[code] = balances.get(code, Decimal("0")) + line.debit_l2 - line.credit_l2
    return {
        "stock": [
            (row.quantity_l4, Decimal(str(row.total_value_l4)))
            for row in db.query(models.Inventory).order_by(models.Inventory.id)
        ],
        "bank": [
            Decimal(str(row.balance_l4))
            for row in db.query(models.BankAccount).order_by(models.BankAccount.id)
        ],
        "journal": [
            (move.source_type, bool(move.is_reversal), move.source_id) for move in moves
        ],
        "net": {code: value for code, value in balances.items() if value != 0},
        "sales": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.SaleOrder).order_by(models.SaleOrder.id)
        ],
        "purchases": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.PurchaseOrder).order_by(models.PurchaseOrder.id)
        ],
        "receipts": [
            (row.id, Decimal(str(row.amount_l1)), row.settled_entity_type,
             row.settled_entity_id, row.description)
            for row in db.query(models.Receipt).order_by(models.Receipt.id)
        ],
        "payments": [
            (row.id, Decimal(str(row.amount_l1)), row.settled_entity_type,
             row.settled_entity_id, row.description)
            for row in db.query(models.Payment).order_by(models.Payment.id)
        ],
        "stock_moves": db.query(models.StockMove).count(),
        "bank_txs": db.query(models.BankTransaction).count(),
    }


def _cash_signature(db, *, order_id, cash_id, kind):
    """单张单据两条取消路径的可比签名（把各自 ID 归一化后逐项相等）。"""
    db.expire_all()
    order_source = "sale_order" if kind == "receipt" else "purchase_order"
    original = db.get(models.Receipt if kind == "receipt" else models.Payment, cash_id)
    prefix = "冲销收款 #" if kind == "receipt" else "冲销付款 #"
    mirrors = db.query(models.Receipt if kind == "receipt" else models.Payment).filter(
        (models.Receipt if kind == "receipt" else models.Payment).account_id == get_account_id(),
        (models.Receipt if kind == "receipt" else models.Payment).amount_l1 < 0,
        (models.Receipt if kind == "receipt" else models.Payment).description == f"{prefix}{cash_id}",
    ).all()
    order_reversal_moves = db.query(AccountMove).filter(
        AccountMove.source_type == order_source,
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == True,
    ).count()
    cash_original_moves = db.query(AccountMove).filter(
        AccountMove.source_type == kind,
        AccountMove.source_id == cash_id,
        AccountMove.is_reversal == False,
    ).count()
    cash_reversal_moves = db.query(AccountMove).filter(
        AccountMove.source_type == kind,
        AccountMove.source_id == cash_id,
        AccountMove.is_reversal == True,
    ).count()
    reversal_tx_count = 0
    for mirror in mirrors:
        if mirror.bank_transaction_id:
            reversal_tx_count += db.query(models.BankTransaction).filter(
                models.BankTransaction.id == mirror.bank_transaction_id,
                models.BankTransaction.source_type == kind,
                models.BankTransaction.source_id == mirror.id,
            ).count()
    return {
        "original_amount": Decimal(str(original.amount_l1)),
        "mirror_amounts": sorted(Decimal(str(row.amount_l1)) for row in mirrors),
        "mirror_description_normalized": sorted(
            row.description.replace(str(cash_id), "{id}") for row in mirrors),
        "order_reversal_moves": order_reversal_moves,
        "cash_original_moves": cash_original_moves,
        "cash_reversal_moves": cash_reversal_moves,
        "reversal_tx_count": reversal_tx_count,
    }


def _assert_balanced_sheet(client, *, monetary, inventory, receivable, payable):
    bs = client.get("/api/financial-reports/balance-sheet?date=2026-12-31", headers=H)
    assert bs.status_code == 200, bs.text
    body = bs.json()
    assert body["balanced"] is True, body
    assert Decimal(str(body["monetary_funds"])) == Decimal(str(monetary))
    assert Decimal(str(body["inventory"])) == Decimal(str(inventory))
    assert Decimal(str(body["accounts_receivable"])) == Decimal(str(receivable))
    assert Decimal(str(body["accounts_payable"])) == Decimal(str(payable))


@pytest.fixture
def mcp(client, db):
    """选中默认账本，返回 MCP tools 模块。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools
    finally:
        account_context._current_account_id = 0


class Test两条路径一致:
    def test_销售单_逐笔冲销后取消与整单退款结果一致(self, client, db):
        product_a, _ = api_create_product(client, H)
        product_b, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_a, "quantity": 100, "unit_cost": "50.00"},
            {"product_id": product_b, "quantity": 100, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)

        # 路径 A：先逐笔冲销收款，再取消
        sale_a, receipt_a, _ = _new_paid_sale(
            client, product_id=product_a, customer_id=customer_id, bank_id=bank_id)
        assert client.post(f"/api/receipts/{receipt_a}/reverse", headers=H).status_code == 200
        cancel_a = client.post(f"/api/sales/{sale_a}/cancel", headers=H)
        assert cancel_a.status_code == 200, cancel_a.text

        # 路径 B：整单取消并显式声明已实际退款
        sale_b, receipt_b, _ = _new_paid_sale(
            client, product_id=product_b, customer_id=customer_id, bank_id=bank_id)
        cancel_b = client.post(f"/api/sales/{sale_b}/cancel?cash_handling=refund", headers=H)
        assert cancel_b.status_code == 200, cancel_b.text
        assert "已实际退款" in cancel_b.json()["summary"]

        sig_a = _cash_signature(db, order_id=sale_a, cash_id=receipt_a, kind="receipt")
        sig_b = _cash_signature(db, order_id=sale_b, cash_id=receipt_b, kind="receipt")
        assert sig_a == sig_b, f"两条路径签名不一致: A={sig_a} B={sig_b}"
        assert sig_b["mirror_amounts"] == [Decimal("-202.00")]
        assert sig_b["order_reversal_moves"] == 1
        assert sig_b["cash_original_moves"] == 1
        assert sig_b["cash_reversal_moves"] == 1
        assert sig_b["reversal_tx_count"] == 1

        final = _snapshot(db)
        assert final["sales"] == [
            (sale_a, OrderStatus.CANCELLED, "unpaid"),
            (sale_b, OrderStatus.CANCELLED, "unpaid"),
        ]
        assert final["stock"] == [
            (100, Decimal("5000.00")),
            (100, Decimal("5000.00")),
        ]
        assert final["bank"] == [Decimal("1000.00")]
        assert final["net"] == {
            "1002": Decimal("1000.00"),
            "1405": Decimal("10000.00"),
            "3001": Decimal("-11000.00"),
        }
        assert final["bank_txs"] == 4  # 两笔收款流入 + 两笔退款流出
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="10000.00", receivable="0", payable="0")

    def test_采购单_逐笔冲销后取消与整单退款结果一致(self, client, db):
        bank_id = _seed_opening(client)
        supplier_id, _ = api_create_supplier(client, H)
        product_a, _ = api_create_product(client, H)
        product_b, _ = api_create_product(client, H)

        # 路径 A：先逐笔冲销付款，再取消
        purchase_a, payment_a, _ = _new_paid_purchase(
            client, product_id=product_a, supplier_id=supplier_id, bank_id=bank_id)
        assert client.post(f"/api/payments/{payment_a}/reverse", headers=H).status_code == 200
        cancel_a = client.post(f"/api/purchases/{purchase_a}/cancel", headers=H)
        assert cancel_a.status_code == 200, cancel_a.text

        # 路径 B：整单取消并显式声明已实际退款
        purchase_b, payment_b, _ = _new_paid_purchase(
            client, product_id=product_b, supplier_id=supplier_id, bank_id=bank_id)
        cancel_b = client.post(f"/api/purchases/{purchase_b}/cancel?cash_handling=refund", headers=H)
        assert cancel_b.status_code == 200, cancel_b.text
        assert "已实际退款" in cancel_b.json()["summary"]

        sig_a = _cash_signature(db, order_id=purchase_a, cash_id=payment_a, kind="payment")
        sig_b = _cash_signature(db, order_id=purchase_b, cash_id=payment_b, kind="payment")
        assert sig_a == sig_b, f"两条路径签名不一致: A={sig_a} B={sig_b}"
        assert sig_b["mirror_amounts"] == [Decimal("-100.00")]
        assert sig_b["order_reversal_moves"] == 1
        assert sig_b["cash_original_moves"] == 1
        assert sig_b["cash_reversal_moves"] == 1
        assert sig_b["reversal_tx_count"] == 1

        final = _snapshot(db)
        assert final["purchases"] == [
            (purchase_a, OrderStatus.CANCELLED, "unpaid"),
            (purchase_b, OrderStatus.CANCELLED, "unpaid"),
        ]
        assert final["stock"] == [
            (0, Decimal("0.00")),
            (0, Decimal("0.00")),
        ]
        assert final["bank"] == [Decimal("1000.00")]
        assert final["net"] == {
            "1002": Decimal("1000.00"),
            "3001": Decimal("-1000.00"),
        }
        assert final["bank_txs"] == 4  # 两笔付款流出 + 两笔退款流入
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="0", receivable="0", payable="0")


class Test全部入口支持显式退款:
    def test_销售单五个入口都支持显式退款(self, client, db, mcp):
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_id, "quantity": 200, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)
        account_id = get_account_id()

        def assert_refunded(sale_id, receipt_id):
            db.expire_all()
            assert db.get(models.SaleOrder, sale_id).status == OrderStatus.CANCELLED
            mirrors = db.query(models.Receipt).filter(
                models.Receipt.account_id == account_id,
                models.Receipt.amount_l1 < 0,
                models.Receipt.description == f"冲销收款 #{receipt_id}",
            ).all()
            assert len(mirrors) == 1
            assert db.query(AccountMove).filter(
                AccountMove.source_type == "receipt",
                AccountMove.source_id == receipt_id,
                AccountMove.is_reversal == True,
            ).count() == 1
            assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("1000.00")

        # 1) 专用取消入口
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        resp = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=refund", headers=H)
        assert resp.status_code == 200, resp.text
        assert_refunded(sale_id, receipt_id)

        # 2) 网页 PUT 改状态
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        resp = client.put(f"/api/sales/{sale_id}", headers=H,
                          json={"status": "cancelled", "cash_handling": "refund"})
        assert resp.status_code == 200, resp.text
        assert_refunded(sale_id, receipt_id)

        # 3) 批量入口 items=[] 整单作废
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        resp = client.put(f"/api/sales/{sale_id}", headers=H,
                          json={"items": [], "cash_handling": "refund"})
        assert resp.status_code == 200, resp.text
        assert_refunded(sale_id, receipt_id)

        # 4) 助手 MCP cancel_sale_order
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        result = mcp.cancel_sale_order({"order_id": sale_id, "cash_handling": "refund"})
        assert result["ok"] is True
        assert result["cash_handling"] == "refund"
        assert result["order"]["status"] == OrderStatus.CANCELLED
        assert_refunded(sale_id, receipt_id)

        # 5) 普通修改状态：直接派发 UpdateOrderFields
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        order = dispatch(UpdateOrderFields(
            order_type="sale", account_id=account_id, operator="user",
            order_id=sale_id, status="cancelled", cash_handling="refund",
        ), db)
        assert order.status == OrderStatus.CANCELLED
        assert_refunded(sale_id, receipt_id)

        db.expire_all()
        assert db.query(models.Inventory).filter_by(product_id=product_id).one().quantity_l4 == 200

    def test_采购单五个入口都支持显式退款(self, client, db, mcp):
        bank_id = _seed_opening(client)
        supplier_id, _ = api_create_supplier(client, H)
        product_id, _ = api_create_product(client, H)
        account_id = get_account_id()

        def assert_refunded(purchase_id, payment_id):
            db.expire_all()
            assert db.get(models.PurchaseOrder, purchase_id).status == OrderStatus.CANCELLED
            assert db.get(models.PurchaseOrder, purchase_id).payment_status == "unpaid"
            mirrors = db.query(models.Payment).filter(
                models.Payment.account_id == account_id,
                models.Payment.amount_l1 < 0,
                models.Payment.description == f"冲销付款 #{payment_id}",
            ).all()
            assert len(mirrors) == 1
            assert db.query(AccountMove).filter(
                AccountMove.source_type == "payment",
                AccountMove.source_id == payment_id,
                AccountMove.is_reversal == True,
            ).count() == 1
            assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("1000.00")

        # 1) 专用取消入口
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        resp = client.post(f"/api/purchases/{purchase_id}/cancel?cash_handling=refund", headers=H)
        assert resp.status_code == 200, resp.text
        assert "已实际退款" in resp.json()["summary"]
        assert_refunded(purchase_id, payment_id)

        # 2) 网页 PUT 改状态
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        resp = client.put(f"/api/purchases/{purchase_id}", headers=H,
                          json={"status": "cancelled", "cash_handling": "refund"})
        assert resp.status_code == 200, resp.text
        assert_refunded(purchase_id, payment_id)

        # 3) 批量入口 items=[] 整单作废
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        resp = client.put(f"/api/purchases/{purchase_id}", headers=H,
                          json={"items": [], "cash_handling": "refund"})
        assert resp.status_code == 200, resp.text
        assert_refunded(purchase_id, payment_id)

        # 4) 助手 MCP cancel_purchase_order
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        result = mcp.cancel_purchase_order({"order_id": purchase_id, "cash_handling": "refund"})
        assert result["ok"] is True
        assert result["cash_handling"] == "refund"
        assert result["order"]["status"] == OrderStatus.CANCELLED
        assert_refunded(purchase_id, payment_id)

        # 5) 普通修改状态：直接派发 UpdateOrderFields
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        order = dispatch(UpdateOrderFields(
            order_type="purchase", account_id=account_id, operator="user",
            order_id=purchase_id, status="cancelled", cash_handling="refund",
        ), db)
        assert order.status == OrderStatus.CANCELLED
        assert_refunded(purchase_id, payment_id)

        # 6) 批量入口 items 非空同时改状态取消：无票单明细编辑本身被拒 → 整事务回滚，不留半笔
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        before_rejected = _snapshot(db)
        resp = client.put(f"/api/purchases/{purchase_id}", headers=H, json={
            "items": [{"product_id": product_id, "quantity": 2,
                       "unit_price": "50.00", "tax_rate": "0"}],
            "status": "cancelled", "cash_handling": "refund",
        })
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
        after_rejected = _snapshot(db)
        assert after_rejected == before_rejected
        assert len([row for row in after_rejected["payments"] if row[1] < 0]) == \
            len([row for row in before_rejected["payments"] if row[1] < 0])

    def test_非法口径与默认拒绝都不落库(self, client, db, mcp):
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_id, "quantity": 20, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        before = _snapshot(db)

        # 非法值：HTTP 422、POST 取消 422、MCP VALIDATION_ERROR，均列出合法值 reject、refund
        bad_put = client.put(f"/api/sales/{sale_id}", headers=H,
                             json={"status": "cancelled", "cash_handling": "retain"})
        assert bad_put.status_code == 422, bad_put.text
        bad_cancel = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=retain", headers=H)
        assert bad_cancel.status_code == 422, bad_cancel.text
        assert "reject、refund" in bad_cancel.json()["error"]["message"]
        with pytest.raises(BusinessError) as caught:
            mcp.cancel_sale_order({"order_id": sale_id, "cash_handling": "retain"})
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "reject、refund" in caught.value.message

        # 显式 reject 与默认不传一样仍拒绝
        explicit = client.put(f"/api/sales/{sale_id}", headers=H,
                              json={"status": "cancelled", "cash_handling": "reject"})
        assert explicit.status_code == 409, explicit.text
        assert explicit.json()["error"]["code"] == "ORDER_HAS_ACTIVE_CASH_RECORDS"
        assert _snapshot(db) == before


class Test不重复冲销与失败回滚:
    def test_已冲销的收款不重复冲销_混合状态(self, client, db):
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_id, "quantity": 200, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)
        sale_id, receipt_a, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id)
        second = client.post("/api/receipts", json={
            "sale_order_id": sale_id, "amount": "50.00",
            "receipt_date": "2026-06-09T00:00:00",
            "receipt_method": "company", "bank_account_id": bank_id,
            "description": "虚构第二笔收款",
        }, headers=H)
        assert second.status_code in (200, 201), second.text
        receipt_b = field(second.json(), "entity_id")

        # 第一笔单独冲销，且重复调用红冲接口不生成第二条反向记录/凭证
        first_reverse = client.post(f"/api/receipts/{receipt_a}/reverse", headers=H)
        assert first_reverse.status_code == 200, first_reverse.text
        first_reversal_id = first_reverse.json()["reversal_id"]
        again = client.post(f"/api/receipts/{receipt_a}/reverse", headers=H)
        assert again.status_code == 200, again.text
        assert again.json()["reversal_id"] == first_reversal_id
        db.expire_all()
        assert db.query(models.Receipt).filter(
            models.Receipt.account_id == get_account_id(),
            models.Receipt.amount_l1 < 0,
            models.Receipt.description == f"冲销收款 #{receipt_a}",
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "receipt",
            AccountMove.source_id == receipt_a,
            AccountMove.is_reversal == True,
        ).count() == 1

        # 整单取消并已实际退款：只冲第二笔，已冲销的第一笔不重冲
        cancel = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=refund", headers=H)
        assert cancel.status_code == 200, cancel.text
        final = _snapshot(db)
        negatives = [row for row in final["receipts"] if row[1] < 0]
        assert sorted((row[1], row[4]) for row in negatives) == [
            (Decimal("-202.00"), f"冲销收款 #{receipt_a}"),
            (Decimal("-50.00"), f"冲销收款 #{receipt_b}"),
        ]
        assert sum(1 for st, rev, _ in final["journal"] if st == "receipt" and rev) == 2
        assert sum(1 for st, rev, _ in final["journal"] if st == "sale_order" and rev) == 1
        assert final["sales"] == [(sale_id, OrderStatus.CANCELLED, "unpaid")]
        assert final["stock"] == [(200, Decimal("10000.00"))]
        assert final["bank"] == [Decimal("1000.00")]
        assert final["net"] == {
            "1002": Decimal("1000.00"),
            "1405": Decimal("10000.00"),
            "3001": Decimal("-11000.00"),
        }
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="10000.00", receivable="0", payable="0")

    def test_失败时保留原业务状态_无半笔记录(self, client, db):
        bank_id = _seed_opening(client)
        supplier_id, _ = api_create_supplier(client, H)
        product_id, _ = api_create_product(client, H)
        purchase_id, payment_id, _ = _new_paid_purchase(
            client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id)
        customer_id, _ = api_create_customer(client, H)
        sold = client.post("/api/sales/no-invoice", json={
            "business_date": "2026-06-10", "payment_status": "unpaid",
            "customer_id": customer_id,
            "items": [{"product_id": product_id, "quantity": 1, "gross_unit_price": "60.00"}],
            "idempotency_key": uuid.uuid4().hex,
        }, headers=H)
        assert sold.status_code == 200, sold.text

        before = _snapshot(db)
        # 退款冲销先写、随后采购取消的库存池守卫失败 → 整事务回滚，不留半笔记录
        resp = client.post(f"/api/purchases/{purchase_id}/cancel?cash_handling=refund", headers=H)
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "PURCHASE_CANCEL_COST_POOL_INSUFFICIENT"
        after = _snapshot(db)
        assert after == before
        assert len([row for row in after["payments"] if row[1] < 0]) == 0
        assert sum(1 for st, rev, _ in after["journal"] if st == "payment" and rev) == 0
        assert sum(1 for st, rev, _ in after["journal"] if st == "purchase_order" and rev) == 0
        assert after["purchases"] == [(purchase_id, OrderStatus.COMPLETED, "paid")]
        assert after["bank"] == [Decimal("900.00")]


class Test级联冲红逐笔冲红凭证:
    def test_红字发票级联冲红也逐笔冲红收款凭证(self, client, db):
        product_id, _ = api_create_product(client, H, track_inventory=False)
        customer_id, _ = api_create_customer(client, H)
        name = client.get(f"/api/customers/{customer_id}", headers=H).json()["name"]
        bank_id, _ = api_create_bank_account(client, H)
        opening = client.post("/api/opening-balances", json={
            "date": "2026-01-01",
            "cash_balance": "0", "bank_balance": "1000.00",
            "accounts_receivable": "0", "inventory_value": "0",
            "fixed_assets_original": "0", "accumulated_depreciation": "0",
            "intangible_assets_original": "0", "accumulated_amortization": "0",
            "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
            "paid_in_capital": "1000.00", "retained_earnings": "0", "force": False,
        }, headers=H)
        assert opening.status_code == 200, opening.text
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=1, unit_price="100.00",
            tax_rate=0, business_date="2026-07-10",
            counterparty_name=name, buyer_name=name,
        )
        invoice = db.query(models.Invoice).filter(
            models.Invoice.related_order_type == "sale_order",
            models.Invoice.related_order_id == order_id,
            models.Invoice.direction == "out",
        ).first()
        assert invoice is not None
        receipt = client.post("/api/receipts", json={
            "receipt_type": "sale", "related_entity_type": "invoice",
            "related_entity_id": invoice.id, "amount": "100.00",
            "receipt_date": "2026-07-20T00:00:00", "receipt_method": "company",
            "bank_account_id": bank_id, "description": "挂票收款",
        }, headers=H)
        assert receipt.status_code in (200, 201), receipt.text
        receipt_id = field(receipt.json(), "entity_id")

        db.expire_all()
        original = db.get(models.Invoice, invoice.id)
        # 无行红票走整单级联（有行红票走行级退货），才能验证级联冲红收款凭证
        red = client.post("/api/invoices", json={
            "invoice_no": f"INV-RED-{_tag()}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "-100.00", "tax_amount": "0.00",
            "amount_without_tax": "-100.00", "tax_rate": None,
            "counterparty_name": original.counterparty_name,
            "issue_date": "2026-07-31T00:00:00",
            "certification_status": "n_a",
            "is_red_invoice": True,
            "related_original_invoice_id": invoice.id, "change_type": "correction",
            "notes": "开票错误红冲", "items": [],
        }, headers=H)
        assert red.status_code == 200, red.text
        red_id = red.json()["entity_id"]
        resp = client.post(f"/api/invoices/{invoice.id}/reverse",
                           json={"red_invoice_id": red_id, "reason": "开票错误"}, headers=H)
        assert resp.status_code == 200, resp.text

        db.expire_all()
        assert db.query(models.Receipt).filter(
            models.Receipt.account_id == get_account_id(),
            models.Receipt.amount_l1 < 0,
            models.Receipt.description == f"冲销收款 #{receipt_id}",
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "receipt",
            AccountMove.source_id == receipt_id,
            AccountMove.is_reversal == True,
        ).count() == 1
        assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("1000.00")
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="0", receivable="0", payable="0")
