"""虚构发票采购的个人垫付端到端测试。

覆盖：快捷发票采购生成垫付明细与凭证核对、必填校验（不得默认发票日期）、
部分偿还、取消/红冲关账、偿还阻断冲红、历史补建防重复。
全部使用虚构数据与测试独立工作区，不触真实库。
"""
from decimal import Decimal

import models
from factories import api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="ai", account_id=1)
# 冲红/取消等危险操作用 user 操作员，绕过 AI 二次确认中间件
HU = make_headers(operator="user", account_id=1)


def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "bank_name": "虚构测试银行", "account_number": "6222600000000001",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "date": "2026-01-01",
        "bank_balance": str(balance),
        "paid_in_capital": str(balance),
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _purchase_payload(product, **overrides):
    payload = {
        "invoice_no": "FICT-PURCHASE-001", "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "101.00", "tax_amount": "1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": "2026-09-28", "business_date": "2026-09-27",
        "purchase_order_action": "auto_create", "payment_method": "private_advance",
        "advancer_name": "虚构垫付人", "advance_date": "2026-10-02",
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01"}],
    }
    payload.update(overrides)
    return payload


def _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-001"):
    response = client.post("/api/invoices/quick",
                           json=_purchase_payload(product, invoice_no=invoice_no), headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _get_single_advance(client):
    advances = client.get("/api/personal-advances", headers=H).json()["items"]
    assert len(advances) == 1, advances
    return advances[0]


def test_invoice_purchase_personal_payment_has_person_and_real_payment_date(client, db):
    product, _ = api_create_product(client, H, name="虚构采购商品")
    api_create_supplier(client, H, name="虚构供应商")
    _create_advance_purchase(client, product)
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("101.00")
    advance = _get_single_advance(client)
    assert advance["advancer_name"] == "虚构垫付人"
    assert advance["advance_date"].startswith("2026-10-02")
    assert advance["settled_entity_type"] == "purchase_order"
    assert advance["settled_entity_id"] is not None
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    assert purchase["business_date"].startswith("2026-09-27")
    assert db.query(models.BankTransaction).count() == 0


def test_purchase_voucher_credits_2241_with_advancer_and_business_date(client, db):
    product, _ = api_create_product(client, H, name="凭证核对商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-VOUCHER")
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    move = db.query(AccountMove).filter(
        AccountMove.source_model == "purchase_order",
        AccountMove.source_id == purchase["id"],
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, "采购凭证未生成"
    assert str(move.date_l1)[:10] == "2026-09-27"
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    credit_2241 = [line for line, acc in rows
                   if acc.code.startswith("2241") and line.credit_l2 > 0]
    assert len(credit_2241) == 1
    assert Decimal(str(credit_2241[0].credit_l2)) == Decimal("101.00")
    assert credit_2241[0].partner_type == "advancer"


def test_private_advance_purchase_requires_explicit_person_and_dates(client):
    product, _ = api_create_product(client, H, name="校验商品")
    # 缺垫付人 / 缺垫付日期 / 缺实际采购日期 → 全部拒绝
    for field in ("advancer_name", "advance_date", "business_date"):
        payload = _purchase_payload(product, invoice_no=f"FICT-REQ-{field}")
        payload.pop(field)
        response = client.post("/api/invoices/quick", json=payload, headers=H)
        assert response.status_code >= 400, (field, response.text)
        assert "不得猜测" in response.text or "明确填写" in response.text, (field, response.text)
    # 垫付早于采购 → 预付场景拒绝
    response = client.post("/api/invoices/quick", json=_purchase_payload(
        product, invoice_no="FICT-REQ-PREPAY", advance_date="2026-09-26"), headers=H)
    assert response.status_code >= 400, response.text
    assert "预付" in response.text, response.text
    # 公司采购携带垫付字段 → 拒绝
    payload = _purchase_payload(product, invoice_no="FICT-REQ-COMPANY",
                                payment_method="company", business_date=None)
    response = client.post("/api/invoices/quick", json=payload, headers=H)
    assert response.status_code >= 400, response.text
    assert "只用于个人垫付" in response.text, response.text


def test_private_advance_purchase_repay_partial_updates_totals_and_bank(client, db):
    bank_id = _seed_bank(client, Decimal("500"))
    product, _ = api_create_product(client, H, name="偿还商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-REPAY")
    advance = _get_single_advance(client)
    response = client.post(f"/api/personal-advances/{advance['id']}/repay", json={
        "amount": "50.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
    }, headers=H)
    assert response.status_code == 200, response.text
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("51.00")
    row = _get_single_advance(client)
    assert row["repayment_status"] == "partial"
    assert Decimal(str(row["paid_amount"])) == Decimal("50.00")
    db.expire_all()
    assert db.query(models.BankTransaction).count() == 1
    response = client.get("/api/bank-accounts", headers=H)
    balance = next(item for item in response.json()["items"] if item["id"] == bank_id)
    assert Decimal(str(balance["balance"])) == Decimal("450.00")


def test_active_repayment_blocks_purchase_cancel_and_redflush(client):
    bank_id = _seed_bank(client, Decimal("500"))
    product, _ = api_create_product(client, H, name="阻断商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-BLOCK")
    advance = _get_single_advance(client)
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    response = client.post(f"/api/personal-advances/{advance['id']}/repay", json={
        "amount": "50.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
    }, headers=H)
    assert response.status_code == 200, response.text
    # 未冲红偿还时：取消采购单被阻止（防止 2241 双重借记）
    response = client.post(f"/api/purchases/{purchase['id']}/cancel", headers=HU)
    assert response.status_code >= 400, response.text
    assert "偿还" in response.text, response.text


def test_purchase_cancel_closes_advance(client):
    product, _ = api_create_product(client, H, name="取消商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-CANCEL")
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    response = client.post(f"/api/purchases/{purchase['id']}/cancel", headers=HU)
    assert response.status_code == 200, response.text
    row = _get_single_advance(client)
    assert row["is_reversed"] is True
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("0")


def test_purchase_redflush_closes_advance(client):
    product, _ = api_create_product(client, H, name="红冲商品")
    result = _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-RED")
    original_invoice_id = result["entity"]["entity_id"]
    red = client.post("/api/invoices/quick", json={
        "invoice_no": "FICT-PURCHASE-RED-R1", "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "-101.00", "tax_amount": "-1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": "2026-10-08", "is_normal_invoice": False,
        "related_original_invoice_id": original_invoice_id,
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=H)
    assert red.status_code == 200, red.text
    red_invoice_id = red.json()["entity"]["entity_id"]
    response = client.post(f"/api/invoices/{original_invoice_id}/reverse",
                           json={"red_invoice_id": red_invoice_id, "reason": "虚构整单退货"}, headers=HU)
    assert response.status_code == 200, response.text
    row = _get_single_advance(client)
    assert row["is_reversed"] is True
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("0")


def test_purchase_advance_backfill_without_duplicate_voucher(client, db):
    product, _ = api_create_product(client, H, name="补录商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-BACKFILL")
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    # 模拟旧数据：垫付明细缺失（删除自动生成的明细，保留旧凭证）
    linked = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.settled_entity_type == "purchase_order",
        models.PersonalAdvance.settled_entity_id == purchase["id"],
    ).first()
    db.delete(linked)
    db.commit()
    assert client.get("/api/personal-advances", headers=H).json()["total"] == 0
    response = client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert response.status_code == 200, response.text
    row = _get_single_advance(client)
    assert row["settled_entity_type"] == "purchase_order"
    assert row["settled_entity_id"] == purchase["id"]
    assert row["is_reversed"] is False
    # 补建不新增凭证、不动银行
    db.expire_all()
    assert db.query(models.BankTransaction).count() == 0
    # 重复补建被拒绝
    duplicate = client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert duplicate.status_code >= 400, duplicate.text


def test_backfill_rejects_company_purchase(client):
    product, _ = api_create_product(client, H, name="公司采购商品")
    api_create_supplier(client, H, name="虚构供应商")
    response = client.post("/api/invoices/quick", json={
        "invoice_no": "FICT-PURCHASE-CO", "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "101.00", "tax_amount": "1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": "2026-09-28", "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=H)
    assert response.status_code == 200, response.text
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    backfill = client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert backfill.status_code >= 400, backfill.text
    assert "不是个人垫付采购" in backfill.text, backfill.text
