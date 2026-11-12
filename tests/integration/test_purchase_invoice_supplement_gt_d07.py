"""GT-D07：无票采购后补专票，认证时必须补记价税分离，票账同源。

验收购径（一般纳税人验收 B01/B02）：
- B01 无票采购 1130（10 件×113），后补专票 净额 1000 + 税 130 已认证：
  存货成本应变为 1000、222102 进项 130、应付仍 1130（不重复）；
- B02 无票采购 500，后补专票 净额 500 + 税 65（含税 565）：
  存货仍 500、进项 65、应付增加到 565，差额行 pending；
- 重复认证幂等，进项不得翻倍。
"""
import uuid
from datetime import date
from decimal import Decimal

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import (Account, Inventory, Invoice, PurchaseInvoiceDiscrepancy,
                    PurchaseOrder, StockMove, TaxpayerTypeHistory)
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.taxpayer_history import record_type_change

GENERAL_FROM = date(2026, 1, 1)


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _switch_to_general(db):
    account_id = get_account_id()
    account = db.query(Account).filter(Account.id == account_id).one()
    if account.taxpayer_type_l3 == "general":
        return
    record_type_change(db, account, "general", effective_date=GENERAL_FROM,
                       basis="测试：2026-01-01 起为一般纳税人")
    db.commit()


def _supplier_and_product(client):
    supplier_id, supplier = api_create_supplier(client, _headers())
    supplier_name = supplier["data"]["name"] if "data" in supplier else supplier["name"]
    product_id, _ = api_create_product(client, _headers())
    return supplier_id, supplier_name, product_id


def _no_invoice_purchase(db, client, *, supplier_id, product_id, unit_price, quantity=10):
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-02-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price}],
        "idempotency_key": f"gt07-{uuid.uuid4().hex[:12]}",
    }, headers=_headers())
    assert response.status_code == 200, response.text
    db.expire_all()
    return db.query(PurchaseOrder).order_by(PurchaseOrder.id.desc()).first().id


def _link_special_invoice(db, client, *, supplier_name, product_id, net, tax, gross,
                          order_id, issue_date="2026-02-03", quantity=10):
    invoice_no = f"GT07-{uuid.uuid4().hex[:10].upper()}"
    response = client.post("/api/invoices/quick", json={
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "special",
        "tax_rate": "0.13",
        "amount_with_tax": str(gross),
        "tax_amount": str(tax),
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "本账本",
        "issue_date": issue_date,
        "is_red_invoice": False,
        "certification_status": "n_a",
        "purchase_order_action": "link_existing",
        "related_order_id": order_id,
        "related_order_type": "purchase_order",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": str(net / quantity), "tax_rate": "0.13"}],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    db.rollback()
    invoice_id = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one().id
    return invoice_id, invoice_no, response.json()


def _certify(client, invoice_id, cert_date="2026-02-03"):
    response = client.post(f"/api/invoices/{invoice_id}/certify",
                           json={"certification_date": cert_date}, headers=_headers())
    assert response.status_code == 200, response.text


def _ledger_net(db, code):
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(LedgerAccount.code == code).all()
    debit = sum((Decimal(str(row[0] or 0)) for row in rows), Decimal("0"))
    credit = sum((Decimal(str(row[1] or 0)) for row in rows), Decimal("0"))
    return debit, credit


def test_identity_unresolved_fails_instead_of_dropping_input_vat(client, db):
    """审查整改：身份未确定不得按不可抵扣静默入账，必须 409 拒绝。"""
    _switch_to_general(db)
    supplier_id, supplier_name, product_id = _supplier_and_product(client)
    order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                    product_id=product_id, unit_price="100.00")
    invoice_id, _, _ = _link_special_invoice(
        db, client, supplier_name=supplier_name, product_id=product_id,
        net=Decimal("500.00"), tax=Decimal("65.00"), gross=Decimal("565.00"),
        order_id=order_id, quantity=5)

    # 清空身份记录：认证时无法解析 2026-02-03 的身份段
    db.query(TaxpayerTypeHistory).filter(
        TaxpayerTypeHistory.account_id == get_account_id()).delete()
    db.commit()

    response = client.post(f"/api/invoices/{invoice_id}/certify",
                           json={"certification_date": "2026-02-03"}, headers=_headers())
    assert response.status_code == 409, response.text
    body = response.json()
    code = ((body.get("entity") or {}).get("error") or body.get("error")
            or body.get("detail") or {}).get("code")
    assert code == "TAXPAYER_IDENTITY_UNCONFIRMED", body

    # 不得留下半张补票凭证或已认证状态
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_invoice_supplement").count() == 0


def _stock_value(db, product_id):
    row = db.query(Inventory).filter(Inventory.product_id == product_id).one()
    return Decimal(str(row.total_value_l4))


def test_b01_tax_split_from_inventory_and_input_vat_posted(client, db):
    _switch_to_general(db)
    supplier_id, supplier_name, product_id = _supplier_and_product(client)
    order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                    product_id=product_id, unit_price="113.00")
    assert _stock_value(db, product_id) == Decimal("1130.00")

    invoice_id, invoice_no, _ = _link_special_invoice(
        db, client, supplier_name=supplier_name, product_id=product_id,
        net=Decimal("1000.00"), tax=Decimal("130.00"), gross=Decimal("1130.00"),
        order_id=order_id)
    _certify(client, invoice_id)

    # 存货按票面不含税成本 1000；进项 130；应付不重复（仍 1130）
    assert _stock_value(db, product_id) == Decimal("1000.00")
    debit, credit = _ledger_net(db, "222102")
    assert debit - credit == Decimal("130.00")
    debit, credit = _ledger_net(db, "2202")
    assert credit - debit == Decimal("1130.00")

    moves = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_invoice_supplement").all()
    assert len(moves) == 1
    adjust = db.query(StockMove).filter(
        StockMove.source_type == "purchase_invoice_supplement",
        StockMove.product_id == product_id).one()
    assert adjust.quantity_l1 == 0
    assert Decimal(str(adjust.total_cost_l2)) == Decimal("-130.00")

    # 幂等：重复认证不重复入账
    _certify(client, invoice_id)
    debit, credit = _ledger_net(db, "222102")
    assert debit - credit == Decimal("130.00")
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_invoice_supplement").count() == 1


def test_b02_difference_adjusts_payable_not_cost(client, db):
    _switch_to_general(db)
    supplier_id, supplier_name, product_id = _supplier_and_product(client)
    order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                    product_id=product_id, unit_price="100.00",
                                    quantity=5)
    assert _stock_value(db, product_id) == Decimal("500.00")

    invoice_id, _, body = _link_special_invoice(
        db, client, supplier_name=supplier_name, product_id=product_id,
        net=Decimal("500.00"), tax=Decimal("65.00"), gross=Decimal("565.00"),
        order_id=order_id, quantity=5)

    # SS-D04：差额必须回显到创建响应，并给出可执行动作，而不是只说“发票已创建”
    echo = body["data"]["purchase_invoice_discrepancy"]
    assert echo["status"] == "pending"
    assert echo["invoice_total"] == 565.0
    assert echo["purchase_total"] == 500.0
    assert echo["difference"] == 65.0
    assert echo["action_required"] is True
    assert echo["todo_key"] == f"invoice_discrepancy:{echo['id']}"
    assert any(action["action"] == "resolve_invoice_discrepancy"
               and action["endpoint"] for action in echo["available_actions"])
    assert "65.00" in body["ai_hint"] and "发票已创建" not in body["ai_hint"]
    _certify(client, invoice_id)

    assert _stock_value(db, product_id) == Decimal("500.00")
    debit, credit = _ledger_net(db, "222102")
    assert debit - credit == Decimal("65.00")
    debit, credit = _ledger_net(db, "2202")
    assert credit - debit == Decimal("565.00")

    discrepancy = db.query(PurchaseInvoiceDiscrepancy).filter(
        PurchaseInvoiceDiscrepancy.invoice_id == invoice_id).one()
    assert discrepancy.difference_l1 == Decimal("65.00")
    assert discrepancy.status == "pending"


def test_ordinary_link_keeps_no_supplement_voucher(client, db):
    """普通发票不抵扣：沿用只登记关联、不生成补票凭证的原行为。"""
    _switch_to_general(db)
    supplier_id, supplier_name, product_id = _supplier_and_product(client)
    order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                    product_id=product_id, unit_price="50.00")
    response = client.post("/api/invoices/quick", json={
        "invoice_no": f"GT07-OD-{uuid.uuid4().hex[:8]}",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": "0.00",
        "amount_with_tax": "500.00",
        "tax_amount": "0.00",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "本账本",
        "issue_date": "2026-02-03",
        "is_red_invoice": False,
        "certification_status": "n_a",
        "purchase_order_action": "link_existing",
        "related_order_id": order_id,
        "related_order_type": "purchase_order",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "50.00", "tax_rate": "0.00"}],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    # 金额一致不登记差额，响应里也不出现差额字段（SS-D04 只回显真实登记）
    assert "purchase_invoice_discrepancy" not in (response.json().get("data") or {})
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_invoice_supplement").count() == 0
    assert _stock_value(db, product_id) == Decimal("500.00")
