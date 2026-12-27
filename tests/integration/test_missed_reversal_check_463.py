"""#463 漏冲只读检查：定位「已取消 / 已冲销，但原凭证仍生效」的差异。

验收口径：
- 202 元销售收款后取消的历史样例能被只读检查发现，并定位到原收款凭证与缺失的反向记录；
- 采购付 100 后取消的同类样例同样能定位，方向为总账少计；
- 差异条目包含：账本、最早发生日期、原单及行、关联流水与凭证、应有值、实际值、
  差额方向、依据、处理入口；
- 缺失记录标「未找到」，不补零、不发假链接；
- 相反方向异常分开列出；同一根因只算一件；
- 检查只读，运行前后业务数据与凭证不变；
- 正常对照（先单独冲销收付款再取消）不报差异。
"""
import uuid
from decimal import Decimal

import pytest

import models
from account_codes import (
    ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, BANK_DEPOSITS, INVENTORY_GOODS,
)
from commands.reversal_ops import reverse_single_payment, reverse_single_receipt
from test_support.journal_bypass import suppress_cash_journal_reversal
from services.order_cancel_guard import active_payments_for_purchase, active_receipts_for_sale
from engine_finance import FinanceEngine
from enums import OrderStatus
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models_finance import AccountMove

H = make_headers(operator="user", account_id=get_account_id())
URL = "/api/accounting/missed-reversals"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始，期初余额日期不会互相冲突。"""
    yield


def _tag():
    return uuid.uuid4().hex[:8]


def _seed_opening(client, *, product_id=None, quantity=0, unit_cost="50.00", bank="1000.00"):
    """建银行账户并一次性建立期初：银行余额 +（可选）期初存货。"""
    bank_id, _ = api_create_bank_account(client, H)
    inventory_value = Decimal(str(quantity)) * Decimal(str(unit_cost))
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
    if product_id is not None and quantity:
        payload["items"] = [{
            "product_id": product_id, "quantity": quantity, "unit_cost": unit_cost,
        }]
    resp = client.post("/api/opening-balances", json=payload, headers=H)
    assert resp.status_code == 200, resp.text
    return bank_id


def _setup_paid_sale(client):
    """200 件 @50 期初库存 + 银行 1000；销售 2 件 @101 共 202；收款 202。"""
    product_id, _ = api_create_product(client, H)
    bank_id = _seed_opening(client, product_id=product_id, quantity=200, unit_cost="50.00")
    customer_id, _ = api_create_customer(client, H)
    created = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=H)
    assert created.status_code == 200, created.text
    sale_id = created.json()["data"]["sale_id"]
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "amount": "202.00",
        "receipt_date": "2026-06-08T00:00:00",
        "receipt_method": "company", "bank_account_id": bank_id,
        "description": "虚构收款",
    }, headers=H)
    assert receipt.status_code in (200, 201), receipt.text
    receipt_id = field(receipt.json(), "entity_id")
    return {
        "sale_id": sale_id, "receipt_id": receipt_id, "product_id": product_id,
        "customer_id": customer_id, "bank_id": bank_id,
    }


def _setup_paid_purchase(client):
    """银行 1000；无票采购 2 件 @50 共 100；付款 100。"""
    bank_id = _seed_opening(client)
    supplier_id, _ = api_create_supplier(client, H)
    product_id, _ = api_create_product(client, H)
    created = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
        "idempotency_key": f"seed-{_tag()}",
        "evidence": "虚构签收单 2026-06-01",
    }, headers=H)
    assert created.status_code == 200, created.text
    purchase_id = created.json()["data"]["purchase_id"]
    payment = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id, "amount": "100.00",
        "payment_date": "2026-10-05T00:00:00",
        "bank_account_id": bank_id, "description": "虚构付款",
    }, headers=H)
    assert payment.status_code in (200, 201), payment.text
    payment_id = field(payment.json(), "entity_id")
    return {
        "purchase_id": purchase_id, "payment_id": payment_id,
        "product_id": product_id, "supplier_id": supplier_id, "bank_id": bank_id,
    }


def _original_move(db, source_type: str, source_id: int):
    db.expire_all()
    return db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal.is_(False),
        AccountMove.state == "posted",
    ).order_by(AccountMove.id).first()


def _reversal_moves(db, original_id: int):
    db.expire_all()
    return db.query(AccountMove).filter(
        AccountMove.reversed_entry_id == original_id,
        AccountMove.is_reversal.is_(True),
        AccountMove.state == "posted",
    ).all()


def _make_historical_missed_reversal_sale(db, sale_id: int):
    """复现历史缺陷态：批量冲销收款不冲红原收款凭证，销售单取消（销售凭证正常冲红）。

    直接调内部原语而不是走取消接口：取消接口在 #462 守卫落地后会拒绝带有效收款的取消，
    业务路径的批量冲销在 #476 后一律逐笔冲红凭证；这里用测试旁路
    suppress_cash_journal_reversal 留下旧代码产生的数据（生产签名不设跳过开关）。
    """
    account_id = get_account_id()
    with suppress_cash_journal_reversal():
        for receipt in active_receipts_for_sale(db, account_id, sale_id):
            reverse_single_receipt(db, account_id, receipt.id)
    FinanceEngine(db, account_id).reverse_sale(sale_id, force=True)
    order = db.get(models.SaleOrder, sale_id)
    order.status = OrderStatus.CANCELLED
    db.commit()
    return order


def _make_historical_missed_reversal_purchase(db, purchase_id: int):
    """复现历史缺陷态：批量冲销付款不冲红原付款凭证，采购单取消（采购凭证正常冲红）。"""
    account_id = get_account_id()
    with suppress_cash_journal_reversal():
        for payment in active_payments_for_purchase(db, account_id, purchase_id):
            reverse_single_payment(db, account_id, payment.id)
    FinanceEngine(db, account_id).reverse_purchase(purchase_id, force=True)
    order = db.get(models.PurchaseOrder, purchase_id)
    order.status = OrderStatus.CANCELLED
    db.commit()
    return order


def _snapshot(db):
    """业务状态全量快照：只读检查运行前后应逐项相等。"""
    db.expire_all()
    moves = db.query(AccountMove).order_by(AccountMove.id).all()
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
            (move.id, move.source_type, bool(move.is_reversal), move.source_id,
             move.reversed_entry_id, move.state, Decimal(str(move.amount_total_l2)))
            for move in moves
        ],
        "move_lines": [
            (line.move_id, line.ledger_account_id, Decimal(str(line.debit_l2)),
             Decimal(str(line.credit_l2)))
            for line in db.query(models.AccountMoveLine).order_by(models.AccountMoveLine.id)
        ],
        "balances": [
            (row.ledger_account_id, Decimal(str(row.balance_l4)))
            for row in db.query(models.LedgerAccountBalance).order_by(
                models.LedgerAccountBalance.ledger_account_id)
        ],
        "sales": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.SaleOrder).order_by(models.SaleOrder.id)
        ],
        "purchases": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.PurchaseOrder).order_by(models.PurchaseOrder.id)
        ],
        "receipts": [
            (row.id, Decimal(str(row.amount_l1)), row.description)
            for row in db.query(models.Receipt).order_by(models.Receipt.id)
        ],
        "payments": [
            (row.id, Decimal(str(row.amount_l1)), row.description)
            for row in db.query(models.Payment).order_by(models.Payment.id)
        ],
        "bank_txs": [
            (row.id, row.transaction_type, Decimal(str(row.amount_l1)), row.description)
            for row in db.query(models.BankTransaction).order_by(models.BankTransaction.id)
        ],
        "stock_moves": db.query(models.StockMove).count(),
        "operation_logs": db.query(models.OperationLog).count(),
    }


def _get_check(client):
    resp = client.get(URL, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestHistoricalMissedReversal:
    def test_销售收款202后取消_检出并定位原收款凭证与缺失反向记录(self, client, db):
        setup = _setup_paid_sale(client)
        sale_id = setup["sale_id"]
        receipt_id = setup["receipt_id"]
        orig_move = _original_move(db, "receipt", receipt_id)
        assert orig_move is not None
        assert _reversal_moves(db, orig_move.id) == []

        _make_historical_missed_reversal_sale(db, sale_id)
        order = db.get(models.SaleOrder, sale_id)
        assert order.status == OrderStatus.CANCELLED
        sale_move = _original_move(db, "sale_order", sale_id)
        assert len(_reversal_moves(db, sale_move.id)) == 1

        before = _snapshot(db)
        data = _get_check(client)
        after = _snapshot(db)
        assert after == before

        assert data["check"] == "missed_reversal"
        assert data["read_only"] is True
        assert data["status"] == "differences_found"
        assert data["ledger"]["account_id"] == get_account_id()
        assert data["ledger"]["ledger_id"] is not None
        assert data["summary"]["total"] == 1
        assert data["summary"]["by_direction"]["overstated"]["count"] == 1
        assert data["summary"]["by_direction"]["overstated"]["amount"] == "202.00"
        assert data["summary"]["by_direction"]["understated"]["count"] == 0
        assert data["summary"]["by_direction"]["understated"]["amount"] is None
        assert data["coverage"]["scanned"][0]["count"] == 1

        item = data["items"][0]
        assert item["root_cause"] == "reversed_receipt_voucher_active"
        assert item["earliest_date"] == "2026-06-08"
        assert item["expected_value"] == "0.00"
        assert item["actual_value"] == "202.00"
        assert item["difference_amount"] == "202.00"
        assert item["difference_direction"] == "overstated"
        assert item["difference_direction_label"] == "总账多计"
        assert item["anchor_account"]["account_code"] == BANK_DEPOSITS
        assert "总账多计 202.00" in item["direction_summary"]
        assert "多计 202.00" in item["direction_summary"]
        assert "少计 202.00" in item["direction_summary"]
        assert "BR-6" in item["basis"]
        assert "0.00" in item["basis"]

        # 原单及行：销售单 + 明细行
        doc = item["source_document"]
        assert doc["kind"] == "sale_order"
        assert doc["id"] == sale_id
        assert doc["no"] == order.order_no
        assert doc["status"] == "cancelled"
        assert doc["status_label"] == "已取消"
        assert doc["found"] is True
        assert len(doc["lines"]) == 1
        line = doc["lines"][0]
        assert line["product_id"] == setup["product_id"]
        assert line["quantity"] == 2
        assert line["unit_price"] == "100.00"
        assert line["gross_unit_price"] == "101.00"
        assert line["amount"] == "200.00"
        assert doc["route"] == "/sales-customers"

        # 有效收付款：原收款已冲销，冲销记录金额为负
        assert len(item["cash_records"]) == 1
        cash = item["cash_records"][0]
        assert cash["kind"] == "receipt"
        assert cash["id"] == receipt_id
        assert cash["amount"] == "202.00"
        assert cash["status"] == "reversed"
        assert cash["status_label"] == "已冲销"
        assert cash["reversal"]["amount"] == "-202.00"
        assert cash["reversal"]["description"] == f"冲销收款 #{receipt_id}"
        assert cash["route"] == "/funds/transactions"

        # 关联流水：原收款流入 + 冲销流出
        by_role = {tx["role"]: tx for tx in item["related_transactions"]}
        assert len(item["related_transactions"]) == 2
        assert by_role["original"]["found"] is True
        assert by_role["original"]["transaction_type"] == "inflow"
        assert by_role["original"]["signed_amount"] == "202.00"
        assert by_role["reversal_entry"]["found"] is True
        assert by_role["reversal_entry"]["transaction_type"] == "outflow"
        assert by_role["reversal_entry"]["signed_amount"] == "-202.00"

        # 凭证：原收款凭证仍生效，应有反向凭证未找到（不补零、不发假链接）
        assert len(item["related_vouchers"]) == 2
        orig_v, missing_v = item["related_vouchers"]
        assert orig_v["role"] == "original"
        assert orig_v["found"] is True
        assert orig_v["id"] == orig_move.id
        assert orig_v["state"] == "posted"
        assert orig_v["amount"] == "202.00"
        assert orig_v["route"] == f"/finance/books?tab=journal&move_id={orig_move.id}"
        voucher_lines = {row["account_code"]: row for row in orig_v["lines"]}
        assert voucher_lines[BANK_DEPOSITS]["debit"] == "202.00"
        assert voucher_lines[BANK_DEPOSITS]["credit"] == "0.00"
        assert voucher_lines[ACCOUNTS_RECEIVABLE]["credit"] == "202.00"
        assert voucher_lines[ACCOUNTS_RECEIVABLE]["debit"] == "0.00"
        assert missing_v["role"] == "reversal_entry"
        assert missing_v["found"] is False
        assert missing_v["status_label"] == "未找到"
        assert missing_v["id"] is None
        assert missing_v["amount"] is None
        assert missing_v["date"] is None
        assert missing_v["lines"] == []
        assert missing_v["route"] is None

        # 科目影响：同一根因两项影响只出一条差异，金额只算一次
        effects = {row["account_code"]: row for row in item["account_effects"]}
        assert len(effects) == 2
        assert effects[BANK_DEPOSITS]["direction"] == "overstated"
        assert effects[BANK_DEPOSITS]["amount"] == "202.00"
        assert effects[ACCOUNTS_RECEIVABLE]["direction"] == "understated"
        assert effects[ACCOUNTS_RECEIVABLE]["amount"] == "202.00"

        # 处理入口：全部是真实路由，不指向未找到的反向凭证
        entries = item["handling_entry"]["entries"]
        routes = [entry["route"] for entry in entries if "route" in entry]
        assert f"/finance/books?tab=journal&move_id={orig_move.id}" in routes
        assert "/sales-customers" in routes
        assert "/funds/transactions" in routes
        assert all("None" not in route for route in routes)
        assert item["handling_entry"]["note"]
        assert any(entry.get("mcp_tool") == "list_journal_entries" for entry in entries)

    def test_采购付款100后取消_同样检出且方向为总账少计(self, client, db):
        setup = _setup_paid_purchase(client)
        purchase_id = setup["purchase_id"]
        payment_id = setup["payment_id"]
        orig_move = _original_move(db, "payment", payment_id)
        assert orig_move is not None
        assert _reversal_moves(db, orig_move.id) == []

        _make_historical_missed_reversal_purchase(db, purchase_id)
        purchase_move = _original_move(db, "purchase_order", purchase_id)
        assert len(_reversal_moves(db, purchase_move.id)) == 1

        before = _snapshot(db)
        data = _get_check(client)
        assert _snapshot(db) == before

        assert data["status"] == "differences_found"
        assert data["summary"]["total"] == 1
        assert data["summary"]["by_direction"]["overstated"]["count"] == 0
        assert data["summary"]["by_direction"]["understated"]["count"] == 1
        assert data["summary"]["by_direction"]["understated"]["amount"] == "100.00"

        item = data["items"][0]
        assert item["root_cause"] == "reversed_payment_voucher_active"
        # 采购单 2026-06-01，付款 2026-10-05；最早发生日期取差异涉及的付款/凭证日期
        assert item["earliest_date"] == "2026-10-05"
        assert item["expected_value"] == "0.00"
        assert item["actual_value"] == "-100.00"
        assert item["difference_amount"] == "-100.00"
        assert item["difference_direction"] == "understated"
        assert item["difference_direction_label"] == "总账少计"
        assert item["anchor_account"]["account_code"] == BANK_DEPOSITS
        assert "总账少计 100.00" in item["direction_summary"]
        assert "银行存款（1002）少计 100.00" in item["direction_summary"]
        assert "应付账款（2202）少计 100.00" in item["direction_summary"]
        assert "BR-6" in item["basis"]

        doc = item["source_document"]
        assert doc["kind"] == "purchase_order"
        assert doc["id"] == purchase_id
        assert doc["status"] == "cancelled"
        assert doc["status_label"] == "已取消"
        assert len(doc["lines"]) == 1
        line = doc["lines"][0]
        assert line["product_id"] == setup["product_id"]
        assert line["quantity"] == 2
        assert line["unit_price"] == "50.00"
        assert line["amount"] == "100.00"
        assert doc["route"] == f"/supply-chain?tab=purchases&order={purchase_id}"

        cash = item["cash_records"][0]
        assert cash["kind"] == "payment"
        assert cash["id"] == payment_id
        assert cash["amount"] == "100.00"
        assert cash["status"] == "reversed"
        assert cash["reversal"]["amount"] == "-100.00"
        assert cash["route"] == "/funds/transactions?tab=payment"

        by_role = {tx["role"]: tx for tx in item["related_transactions"]}
        assert by_role["original"]["transaction_type"] == "outflow"
        assert by_role["original"]["signed_amount"] == "-100.00"
        assert by_role["reversal_entry"]["transaction_type"] == "inflow"
        assert by_role["reversal_entry"]["signed_amount"] == "100.00"

        orig_v, missing_v = item["related_vouchers"]
        assert orig_v["found"] is True
        assert orig_v["id"] == orig_move.id
        voucher_lines = {row["account_code"]: row for row in orig_v["lines"]}
        assert voucher_lines[BANK_DEPOSITS]["credit"] == "100.00"
        assert voucher_lines[ACCOUNTS_PAYABLE]["debit"] == "100.00"
        assert missing_v["found"] is False
        assert missing_v["status_label"] == "未找到"
        assert missing_v["amount"] is None
        assert missing_v["route"] is None

        effects = {row["account_code"]: row for row in item["account_effects"]}
        assert effects[BANK_DEPOSITS]["direction"] == "understated"
        assert effects[BANK_DEPOSITS]["amount"] == "100.00"
        assert effects[ACCOUNTS_PAYABLE]["direction"] == "understated"
        assert effects[ACCOUNTS_PAYABLE]["amount"] == "100.00"

    def test_相反方向异常分开列出且同一根因只算一件(self, client, db):
        # 同一账本：一次期初（银行 1000 + 库存 200 件 @50），
        # 再做 202 销售收款取消（总账多计 202）与 100 采购付款取消（总账少计 100）
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, product_id=product_id, quantity=200, unit_cost="50.00")
        customer_id, _ = api_create_customer(client, H)
        sale_resp = client.post("/api/sales/no-invoice", json={
            "business_date": "2026-06-05", "payment_status": "unpaid",
            "customer_id": customer_id,
            "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
            "idempotency_key": uuid.uuid4().hex,
        }, headers=H)
        assert sale_resp.status_code == 200, sale_resp.text
        sale_id = sale_resp.json()["data"]["sale_id"]
        receipt = client.post("/api/receipts", json={
            "sale_order_id": sale_id, "amount": "202.00",
            "receipt_date": "2026-06-08T00:00:00",
            "receipt_method": "company", "bank_account_id": bank_id,
            "description": "虚构收款",
        }, headers=H)
        assert receipt.status_code in (200, 201), receipt.text

        supplier_id, _ = api_create_supplier(client, H)
        purchase_resp = client.post("/api/purchases/no-invoice", json={
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
            "idempotency_key": f"seed-{_tag()}",
            "evidence": "虚构签收单 2026-06-01",
        }, headers=H)
        assert purchase_resp.status_code == 200, purchase_resp.text
        purchase_id = purchase_resp.json()["data"]["purchase_id"]
        payment = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "purchase", "related_entity_type": "purchase_order",
            "related_entity_id": purchase_id, "amount": "100.00",
            "payment_date": "2026-10-05T00:00:00",
            "bank_account_id": bank_id, "description": "虚构付款",
        }, headers=H)
        assert payment.status_code in (200, 201), payment.text

        _make_historical_missed_reversal_sale(db, sale_id)
        _make_historical_missed_reversal_purchase(db, purchase_id)

        data = _get_check(client)
        assert data["status"] == "differences_found"
        assert data["summary"]["total"] == 2
        assert data["summary"]["by_direction"]["overstated"]["count"] == 1
        assert data["summary"]["by_direction"]["overstated"]["amount"] == "202.00"
        assert data["summary"]["by_direction"]["understated"]["count"] == 1
        assert data["summary"]["by_direction"]["understated"]["amount"] == "100.00"
        directions = sorted(item["difference_direction"] for item in data["items"])
        assert directions == ["overstated", "understated"]
        assert data["summary"]["by_root_cause"] == {
            "reversed_receipt_voucher_active": 1,
            "reversed_payment_voucher_active": 1,
        }

    def test_正常对照_先单独冲销收款再取消不报差异(self, client, db):
        setup = _setup_paid_sale(client)
        reversed_resp = client.post(
            f"/api/receipts/{setup['receipt_id']}/reverse", json={}, headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        cancelled = client.post(
            f"/api/sales/{setup['sale_id']}/cancel", json={}, headers=H)
        assert cancelled.status_code == 200, cancelled.text
        assert db.get(models.SaleOrder, setup["sale_id"]).status == OrderStatus.CANCELLED

        data = _get_check(client)
        assert data["status"] == "passed"
        assert data["summary"]["total"] == 0
        assert data["items"] == []
        assert data["summary"]["by_direction"]["overstated"]["amount"] is None
        assert data["summary"]["by_direction"]["understated"]["amount"] is None
        assert "未发现差异" in data["ai_instruction"]

    def test_正常对照_先单独冲销付款再取消不报差异(self, client, db):
        setup = _setup_paid_purchase(client)
        reversed_resp = client.post(
            f"/api/payments/{setup['payment_id']}/reverse", json={}, headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        cancelled = client.post(
            f"/api/purchases/{setup['purchase_id']}/cancel", json={}, headers=H)
        assert cancelled.status_code == 200, cancelled.text
        assert db.get(models.PurchaseOrder, setup["purchase_id"]).status == OrderStatus.CANCELLED

        data = _get_check(client)
        assert data["status"] == "passed"
        assert data["summary"]["total"] == 0
        assert data["items"] == []

    def test_正常收款未冲销与正常完成订单不误报(self, client, db):
        setup = _setup_paid_sale(client)
        data = _get_check(client)
        assert data["status"] == "passed"
        assert data["summary"]["total"] == 0
        assert data["items"] == []


class TestCancelledOrderVoucher:
    def test_已取消销售单原销售凭证仍生效被检出(self, client, db):
        setup = _setup_paid_sale(client)
        sale_id = setup["sale_id"]
        # 先单独冲销收款并冲红收款凭证，保证只有销售单凭证这一个根因
        reversed_resp = client.post(
            f"/api/receipts/{setup['receipt_id']}/reverse", json={}, headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        sale_move = _original_move(db, "sale_order", sale_id)
        assert sale_move is not None
        assert _reversal_moves(db, sale_move.id) == []
        # 导入历史遗留数据：订单已取消，但原销售凭证没有冲红
        order = db.get(models.SaleOrder, sale_id)
        db.load_history((order, {"status": OrderStatus.CANCELLED}))

        data = _get_check(client)
        assert data["status"] == "differences_found"
        assert data["summary"]["total"] == 1
        item = data["items"][0]
        assert item["root_cause"] == "cancelled_sale_order_voucher_active"
        assert item["source_document"]["kind"] == "sale_order"
        assert item["source_document"]["id"] == sale_id
        assert item["difference_direction"] == "overstated"
        assert item["anchor_account"]["account_code"] == ACCOUNTS_RECEIVABLE
        assert item["actual_value"] == "202.00"
        orig_v, missing_v = item["related_vouchers"]
        assert orig_v["found"] is True
        assert orig_v["id"] == sale_move.id
        assert missing_v["found"] is False
        assert missing_v["status_label"] == "未找到"
        assert missing_v["amount"] is None
        # 关联收款已冲销且已冲红：流水与收付款仍能追查
        assert len(item["cash_records"]) == 1
        assert item["cash_records"][0]["status"] == "reversed"

    def test_已取消采购单原采购凭证仍生效被检出(self, client, db):
        setup = _setup_paid_purchase(client)
        purchase_id = setup["purchase_id"]
        reversed_resp = client.post(
            f"/api/payments/{setup['payment_id']}/reverse", json={}, headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        purchase_move = _original_move(db, "purchase_order", purchase_id)
        assert purchase_move is not None
        assert _reversal_moves(db, purchase_move.id) == []
        order = db.get(models.PurchaseOrder, purchase_id)
        db.load_history((order, {"status": OrderStatus.CANCELLED}))

        data = _get_check(client)
        assert data["status"] == "differences_found"
        assert data["summary"]["total"] == 1
        item = data["items"][0]
        assert item["root_cause"] == "cancelled_purchase_order_voucher_active"
        assert item["source_document"]["kind"] == "purchase_order"
        assert item["source_document"]["id"] == purchase_id
        assert item["difference_direction"] == "overstated"
        assert item["anchor_account"]["account_code"] == INVENTORY_GOODS
        orig_v, missing_v = item["related_vouchers"]
        assert orig_v["found"] is True
        assert orig_v["id"] == purchase_move.id
        assert missing_v["found"] is False
        assert missing_v["status_label"] == "未找到"
