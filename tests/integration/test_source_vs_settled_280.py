"""收付款单「来源」与「核销对象」分列（#280）的验收用例。

口径（§2.11 来源引用归属）：
- 来源＝这笔钱真正从哪来（银行流水）：source_type=bank_entry + source_id=bank_transactions.id；
  无银行流水（现金/私人垫付）两列留 NULL，是显式缺口，不许用核销对象顶替、不许写 'none' 字面量；
- 核销对象＝这笔钱冲的是哪张单（销售单/采购单/费用/固定资产）：settled_entity_type/settled_entity_id。

本文件钉住四件事：
1. 有银行流水的收款/付款：来源指向那条流水，核销对象指向业务单，两者互不兼作；
2. 无银行流水的路径：来源两列为 NULL（显式缺口），核销对象照常；
3. 对外契约：related_entity_* 映射核销对象、保持必填档；source_type/source_id 是新开的两列；
4. 反证：把来源写回核销对象（旧写法）必须被下面的断言抓住。
"""
import uuid

import pytest

from helpers import make_headers
from factories import api_create_customer, api_create_product, api_create_supplier
from models import BankTransaction, Payment, Receipt
from schemas.payment import PaymentOut
from schemas.receipt import ReceiptOut

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")


def _tag():
    return uuid.uuid4().hex[:8]


def _supplier(client):
    sid, _ = api_create_supplier(client, HEADERS, name=f"来源供应商-{_tag()}")
    return sid, client.get(f"/api/suppliers/{sid}", headers=HEADERS).json()["name"]


def _customer(client):
    cid, _ = api_create_customer(client, HEADERS, name=f"来源客户-{_tag()}")
    return cid, client.get(f"/api/customers/{cid}", headers=HEADERS).json()["name"]


def _service(client, label="来源商品"):
    pid, _ = api_create_product(client, HEADERS, name=f"{label}-{_tag()}",
                                track_inventory=False)
    return pid


def _purchase(client, supplier_name, product_id):
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-SRC-IN-{_tag()}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "101.00", "tax_rate": "0.01", "tax_amount": "1.00",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["data"]["related_order_id"]


def _sale(client, customer_name, product_id):
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-SRC-OUT-{_tag()}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "101.00", "tax_rate": "0.01", "tax_amount": "1.00",
        "counterparty_name": customer_name,
        "seller_name": "本公司", "buyer_name": customer_name,
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["sale_order_id"]


def _bank_account(client):
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "来源银行", "account_number": f"SRC{_tag()}", "balance": 0,
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    bank_id = resp.json()["id"]
    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": "5000.00",
        "transaction_date": "2026-01-01T00:00:00",
        "description": "来源测试资金",
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return bank_id


def _create_receipt(client, sale_id, bank_id):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": "101.00",
        "receipt_method": "company",
        "receipt_date": "2026-06-20T00:00:00",
        "bank_account_id": bank_id,
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["entity_id"]


class Test来源与核销对象分列:
    """有银行流水的收付款：来源=bank_entry，核销对象=业务单。"""

    def test_收款来源指向银行流水核销对象指向销售单(self, client, db):
        _, customer_name = _customer(client)
        product_id = _service(client)
        sale_id = _sale(client, customer_name, product_id)
        bank_id = _bank_account(client)
        receipt_id = _create_receipt(client, sale_id, bank_id)

        row = db.query(Receipt).filter(Receipt.id == receipt_id).first()
        assert row is not None
        assert row.source_type == "bank_entry", (
            f"收款来源应为 bank_entry（真银行流水），实际 {row.source_type!r}"
            "——用 sale_order 顶替来源即本票要消灭的语义错误")
        assert row.source_id == row.bank_transaction_id
        assert db.query(BankTransaction).filter(
            BankTransaction.id == row.source_id).first() is not None
        assert row.settled_entity_type == "sale_order"
        assert row.settled_entity_id == sale_id

    def test_付款来源指向银行流水核销对象指向采购单(self, client, db):
        _, supplier_name = _supplier(client)
        product_id = _service(client)
        purchase_id = _purchase(client, supplier_name, product_id)
        bank_id = _bank_account(client)

        resp = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": purchase_id,
            "amount": "101.00",
            "payment_date": "2026-06-20T00:00:00",
            "bank_account_id": bank_id,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        payment_id = resp.json()["entity"]["entity_id"]

        row = db.query(Payment).filter(Payment.id == payment_id).first()
        assert row is not None
        assert row.source_type == "bank_entry", (
            f"付款来源应为 bank_entry（真银行流水），实际 {row.source_type!r}")
        assert row.source_id == row.bank_transaction_id
        assert db.query(BankTransaction).filter(
            BankTransaction.id == row.source_id).first() is not None
        assert row.settled_entity_type == "purchase_order"
        assert row.settled_entity_id == purchase_id

    def test_对外契约核销对象映射到settled列且必填档不变(self, client, db):
        assert PaymentOut.model_fields["related_entity_type"].is_required() is True
        assert PaymentOut.model_fields["related_entity_id"].is_required() is True
        assert str(PaymentOut.model_fields["related_entity_type"].validation_alias) \
            == "settled_entity_type"
        assert str(PaymentOut.model_fields["related_entity_id"].validation_alias) \
            == "settled_entity_id"
        assert "source_type" in PaymentOut.model_fields
        assert PaymentOut.model_fields["source_type"].is_required() is False
        assert "source_type" in ReceiptOut.model_fields
        assert str(ReceiptOut.model_fields["related_entity_type"].validation_alias) \
            == "settled_entity_type"

    def test_接口回显来源与核销对象两个字段都不为空(self, client, db):
        _, customer_name = _customer(client)
        product_id = _service(client)
        sale_id = _sale(client, customer_name, product_id)
        bank_id = _bank_account(client)
        receipt_id = _create_receipt(client, sale_id, bank_id)

        listing = client.get("/api/receipts", headers=HEADERS).json()
        row = next(item for item in listing["items"] if item["id"] == receipt_id)
        assert row["related_entity_type"] == "sale_order"
        assert row["related_entity_id"] == sale_id
        assert row["source_type"] == "bank_entry"
        assert row["source_id"] is not None


class Test无银行流水时来源落显式缺口:
    """独立测试类：class 级夹具重置数据库，账本内没有银行账户，收款走现金路径。"""

    def test_收款来源为空核销对象照常(self, client, db):
        # 前置条件必须实测钉住：账本里没有任何银行账户，收款才不会回落生成流水。
        # 若这条断言失守，下面「来源为空」就成了假绿（实际是走了默认银行账户）。
        from models import BankAccount
        assert db.query(BankAccount).count() == 0, (
            "本类要求账本内无银行账户，否则 cash_commands 会回落到默认账户并生成流水")
        _, customer_name = _customer(client)
        product_id = _service(client)
        sale_id = _sale(client, customer_name, product_id)

        resp = client.post("/api/receipts", json={
            "receipt_type": "sale",
            "related_entity_type": "sale_order",
            "related_entity_id": sale_id,
            "amount": "101.00",
            "receipt_method": "private_advance",
            "receipt_date": "2026-06-20T00:00:00",
            "bank_account_id": None,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        receipt_id = resp.json()["entity"]["entity_id"]

        row = db.query(Receipt).filter(Receipt.id == receipt_id).first()
        assert row.bank_transaction_id is None
        # 显式缺口＝两列都空，不是编造链接、不是 'none' 字面量、不是核销对象
        assert row.source_type is None, (
            f"无银行流水的收款来源应为空（显式缺口），实际 {row.source_type!r}")
        assert row.source_id is None
        assert row.settled_entity_type == "sale_order"
        assert row.settled_entity_id == sale_id
