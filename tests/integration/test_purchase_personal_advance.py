"""虚构发票采购的个人垫付端到端测试。

覆盖：快捷发票采购生成垫付明细与凭证核对、必填校验（不得默认发票日期）、
部分偿还、取消/红冲关账、偿还阻断冲红、历史补建防重复。
全部使用虚构数据与测试独立工作区，不触真实库。
"""
from decimal import Decimal

import models
from factories import api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers, field, uniq
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, LedgerAccountBalance
from services.accounting_periods import get_ledger

H = make_headers(operator="user", account_id=1)
# 冲红/取消等危险操作用 user 操作员，绕过 AI 二次确认中间件
HU = make_headers(operator="user", account_id=1)



def _err_code(resp):
    """兼容两种错误包装：裸 {error:...} 与 {entity:{error:...}}。"""
    body = resp.json()
    return (body.get("entity") or body)["error"]["code"]

def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行", "account_number": "6222600000000001",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        "date": "2026-01-01",
        "bank_balance": str(balance),
        "paid_in_capital": str(balance),
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _purchase_payload(product, **overrides):
    payload = {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": "FICT-PURCHASE-001", "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "101.00", "tax_amount": "1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": "2026-09-28", "business_date": "2026-09-27",
        "purchase_order_action": "auto_create", "payment_method": "private_advance", "purpose": "resale",
        "advancer_name": "虚构垫付人", "advance_date": "2026-10-02",
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01"}],
    }
    payload.update(overrides)
    return payload


def _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-001", supplier_id=None, **facts):
    if supplier_id is None:
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商")
    response = client.post("/api/invoices/quick",
                           json=_purchase_payload(product, invoice_no=invoice_no, partner_id=supplier_id, **facts), headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _get_single_advance(client):
    advances = client.get("/api/personal-advances", headers=H).json()["items"]
    assert len(advances) == 1, advances
    return advances[0]


def test_invoice_purchase_personal_payment_has_person_and_real_payment_date(client, db):
    product, _ = api_create_product(client, H, name="虚构采购商品")
    supplier_id, _ = api_create_supplier(client, H, name="虚构供应商")
    _create_advance_purchase(client, product, supplier_id=supplier_id)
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
        AccountMove.source_type == "purchase_order",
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


def _physical_state(db, *, accounting_only=False):
    db.expire_all()
    tables = (models.PurchaseOrder, models.PurchaseItem, models.Invoice, models.InvoiceItem,
              models.Inventory, models.StockMove, models.BankAccount, models.BankTransaction,
              AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance)
    if not accounting_only:
        tables += (models.PersonalAdvance, models.PersonalAdvanceRepayment, models.PersonalAdvanceRepaymentAllocation)
    return tuple(tuple(db.execute(model.__table__.select().order_by(*model.__table__.primary_key.columns)).all())
                 for model in tables)


def test_private_advance_purchase_requires_explicit_person_and_dates(client, db):
    product, _ = api_create_product(client, H, name="校验商品")
    supplier_id, _ = api_create_supplier(client, H, name="虚构供应商")
    # 合法的真实采购用途/主体全部就绪，逐次只缺个人垫付人/垫付日期/实际采购日期。
    before = _physical_state(db)
    for field_name in ("advancer_name", "advance_date", "business_date"):
        payload = _purchase_payload(product, invoice_no=f"FICT-REQ-{field_name}", partner_id=supplier_id)
        payload.pop(field_name)
        response = client.post("/api/invoices/quick", json=payload, headers=H)
        assert response.status_code == 422, (field_name, response.text)
        assert field(response.json(), "error", "code") == "VALIDATION_ERROR", (field_name, response.text)
        assert "不得猜测" in response.text or "明确填写" in response.text, (field_name, response.text)
        assert _physical_state(db) == before
    # 垫付早于采购 → 预付场景拒绝
    response = client.post("/api/invoices/quick", json=_purchase_payload(
        product, invoice_no="FICT-REQ-PREPAY", partner_id=supplier_id, advance_date="2026-09-26"), headers=H)
    assert response.status_code == 422, response.text
    assert field(response.json(), "error", "code") == "VALIDATION_ERROR", response.text
    assert "预付" in response.text, response.text
    assert _physical_state(db) == before
    # 公司采购携带垫付字段 → 拒绝；实际采购日期仍明确，不以第二个缺事实掩盖矛盾。
    payload = _purchase_payload(product, invoice_no="FICT-REQ-COMPANY", partner_id=supplier_id,
                                payment_method="company")
    response = client.post("/api/invoices/quick", json=payload, headers=H)
    assert response.status_code == 422, response.text
    assert field(response.json(), "error", "code") == "VALIDATION_ERROR", response.text
    assert "只用于个人垫付" in response.text, response.text
    assert _physical_state(db) == before


def test_private_advance_purchase_repay_partial_updates_totals_and_bank(client, db):
    bank_id = _seed_bank(client, Decimal("500"))
    product, _ = api_create_product(client, H, name="偿还商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-REPAY")
    advance = _get_single_advance(client)
    url = f"/api/personal-advances/{advance['id']}/repay"
    payload = {"amount": "50.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
               "request_id": uniq("PURCHASE-REPAY")}
    response = client.post(url, json=payload, headers=H)
    assert response.status_code == 200, response.text
    repayment_id = response.json()["data"]["repayment"]["id"]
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
    ledger_id = get_ledger(db, 1).id
    move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="personal_advance_repay",
                                           source_id=repayment_id, is_reversal=False, state="posted").one()
    assert str(move.date_l1)[:10] == "2026-10-05"
    rows = db.query(AccountMoveLine, LedgerAccount).join(LedgerAccount,
        AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(AccountMoveLine.move_id == move.id).all()
    assert any(acc.code == "2241" and line.debit_l2 == Decimal("50.00") for line, acc in rows)
    assert any(acc.code == "1002" and line.credit_l2 == Decimal("50.00") for line, acc in rows)
    allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter_by(
        account_id=1, repayment_id=repayment_id, advance_id=advance["id"], is_reversed=False).one()
    assert allocation.amount_l1 == Decimal("50.00")
    before = _physical_state(db)
    replay = client.post(url, json=payload, headers=H)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["repayment"]["id"] == repayment_id
    assert _physical_state(db) == before


def test_active_repayment_blocks_purchase_cancel_and_redflush(client, db):
    bank_id = _seed_bank(client, Decimal("500"))
    product, _ = api_create_product(client, H, name="阻断商品")
    # 同日实际采购/原票/垫付/偿还与红票，隔离验收偿还活跃而非异日镜像闸。
    result = _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-BLOCK",
        business_date="2026-10-05", issue_date="2026-10-05", advance_date="2026-10-05")
    advance = _get_single_advance(client)
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    response = client.post(f"/api/personal-advances/{advance['id']}/repay", json={
        "amount": "50.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
    }, headers=H)
    assert response.status_code == 200, response.text
    # 未冲红偿还时：取消采购单和整单红票入账都被阻止（防止2241双重借记）。
    original_id, red_id = _create_red_invoice(client, result, product, "FICT-PURCHASE-BLOCK-R1", red_date="2026-10-05")
    before = _physical_state(db)
    response = client.post(f"/api/purchases/{purchase['id']}/cancel", headers=HU)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "VALIDATION_ERROR", response.text
    assert "偿还" in response.text, response.text
    assert _physical_state(db) == before
    reverse = client.post(f"/api/invoices/{original_id}/reverse", json={
        "red_invoice_id": red_id, "reason": "合成整单退货"}, headers=HU)
    assert reverse.status_code == 422, reverse.text
    assert _err_code(reverse) == "VALIDATION_ERROR", reverse.text
    assert "偿还" in reverse.text, reverse.text
    assert _physical_state(db) == before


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


def _create_red_invoice(client, result, product, red_number, *, red_date="2026-10-08"):
    original_invoice_id = field(result, "entity_id")
    original_body = client.get(f"/api/invoices/{original_invoice_id}", headers=H)
    assert original_body.status_code == 200, original_body.text
    original_invoice = original_body.json().get("entity", original_body.json())
    original_item_id = original_invoice["items"][0]["id"]
    red = client.post("/api/invoices/quick", json={
        "certification_status": 'n_a',
        "invoice_no": red_number, "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "-101.00", "tax_amount": "-1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": red_date, "is_red_invoice": True, "change_type": "correction",
        "related_original_invoice_id": original_invoice_id,
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.01", "amount_without_tax": "-100.00",
                   "tax_amount": "-1.00", "amount_with_tax": "-101.00",
                   "original_invoice_item_id": original_item_id}],
    }, headers=H)
    assert red.status_code == 200, red.text
    return original_invoice_id, field(red.json(), "entity_id")


def test_purchase_redflush_closes_advance(client, db):
    """原四日期真实异期场景：不能把异日红票变成AS-15普通原券镜像；必须零写。"""
    product, _ = api_create_product(client, H, name="异期红冲商品")
    result = _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-RED")
    original_invoice_id, red_invoice_id = _create_red_invoice(client, result, product, "FICT-PURCHASE-RED-R1")
    original_invoice = db.get(models.Invoice, original_invoice_id)
    order = db.get(models.PurchaseOrder, original_invoice.related_order_id)
    advance = db.query(models.PersonalAdvance).filter_by(account_id=1,
        settled_entity_type="purchase_order", settled_entity_id=order.id).one()
    red = db.get(models.Invoice, red_invoice_id)
    assert str(order.purchase_date_l1)[:10] == "2026-09-27"
    assert str(original_invoice.issue_date_l1)[:10] == "2026-09-28"
    assert str(advance.advance_date_l1)[:10] == "2026-10-02"
    assert str(red.issue_date_l1)[:10] == "2026-10-08"
    assert red.booked_date_l1 is None
    before = _physical_state(db)
    response = client.post(f"/api/invoices/{original_invoice_id}/reverse",
                           json={"red_invoice_id": red_invoice_id, "reason": "虚构整单退货"}, headers=HU)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "VALIDATION_ERROR", response.text
    assert "2026-10-08" in response.text and "2026-09-27" in response.text
    assert "独立正式更正" in response.text and "不自动关原垫付" in response.text
    assert _physical_state(db) == before
    assert _get_single_advance(client)["is_reversed"] is False
    assert Decimal(str(client.get("/api/personal-advances/totals", headers=H).json()["remaining_amount"])) == Decimal("101.00")
    assert db.get(models.Invoice, red_invoice_id).booked_date_l1 is None


def test_same_day_purchase_redflush_closes_advance(client, db):
    """另一个真实合法同日原票/采购/垫付/全额红票，101元原券完整镜像并关原人台账。"""
    product, _ = api_create_product(client, H, name="同日红冲商品")
    result = _create_advance_purchase(client, product, invoice_no="FICT-SAMEDAY-RED",
        business_date="2026-10-08", issue_date="2026-10-08", advance_date="2026-10-08")
    original_invoice_id, red_invoice_id = _create_red_invoice(client, result, product, "FICT-SAMEDAY-RED-R1")
    url = f"/api/invoices/{original_invoice_id}/reverse"
    payload = {"red_invoice_id": red_invoice_id, "reason": "虚构整单退货"}
    response = client.post(url, json=payload, headers=HU)
    assert response.status_code == 200, response.text
    row = _get_single_advance(client)
    assert row["is_reversed"] is True and row["advancer_name"] == "虚构垫付人"
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("0")
    db.expire_all()
    invoice = db.get(models.Invoice, original_invoice_id)
    assert invoice.is_reversed and str(db.get(models.Invoice, red_invoice_id).booked_date_l1)[:10] == "2026-10-08"
    purchase_id = invoice.related_order_id
    original = db.query(AccountMove).filter_by(ledger_id=get_ledger(db, 1).id,
        source_type="purchase_order", source_id=purchase_id, is_reversal=False, state="posted").one()
    reverse = db.query(AccountMove).filter_by(ledger_id=original.ledger_id, reversed_entry_id=original.id,
        state="posted", is_reversal=True).one()
    assert original.date_l1 == reverse.date_l1 and str(original.date_l1)[:10] == "2026-10-08"
    assert reverse.amount_total_l2 == original.amount_total_l2 == Decimal("101.00")
    rows = db.query(AccountMoveLine, LedgerAccount).join(LedgerAccount,
        AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(AccountMoveLine.move_id == reverse.id).all()
    assert any(acc.code == "2241" and line.debit_l2 == Decimal("101.00") for line, acc in rows)
    assert any(acc.code == "1405" and line.credit_l2 == Decimal("101.00") for line, acc in rows)
    assert db.query(models.BankTransaction).count() == 0
    after = _physical_state(db)
    replay = client.post(url, json=payload, headers=HU)
    assert replay.status_code == 200, replay.text
    assert _physical_state(db) == after


def test_purchase_advance_backfill_without_duplicate_voucher(client, db):
    product, _ = api_create_product(client, H, name="补录商品")
    _create_advance_purchase(client, product, invoice_no="FICT-PURCHASE-BACKFILL")
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    # 历史样本有原始凭证，缺少配套的垫付明细。
    linked = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.settled_entity_type == "purchase_order",
        models.PersonalAdvance.settled_entity_id == purchase["id"],
    ).first()
    db.load_history((linked, None))
    assert client.get("/api/personal-advances", headers=H).json()["total"] == 0
    before = _physical_state(db, accounting_only=True)
    response = client.post("/api/personal-advances", json={
        "debit_account_code": "1405",
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert response.status_code == 200, response.text
    row = _get_single_advance(client)
    assert row["settled_entity_type"] == "purchase_order"
    assert row["settled_entity_id"] == purchase["id"]
    assert row["is_reversed"] is False
    assert row["debit_account_code"] == "1405"
    assert row["advancer_name"] == "虚构垫付人" and row["advance_date"].startswith("2026-10-02")
    assert Decimal(str(row["amount"])) == Decimal("101.00")
    assert _physical_state(db, accounting_only=True) == before
    after = _physical_state(db)
    # 补建不新增凭证、不动银行
    db.expire_all()
    assert db.query(models.BankTransaction).count() == 0
    # 重复补建被拒绝
    duplicate = client.post("/api/personal-advances", json={
        "debit_account_code": "1405",
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert duplicate.status_code == 409, duplicate.text
    assert field(duplicate.json(), "error", "code") == "DUPLICATE_ENTRY", duplicate.text
    assert _physical_state(db) == after


def test_backfill_rejects_company_purchase(client, db):
    product, _ = api_create_product(client, H, name="公司采购商品")
    supplier_id, _ = api_create_supplier(client, H, name="虚构供应商")
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FICT-PURCHASE-CO", "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.01", "amount_with_tax": "101.00", "tax_amount": "1.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商", "buyer_name": "虚构公司",
        "issue_date": "2026-09-28", "purchase_order_action": "auto_create",
        "business_date": "2026-09-28",
        "payment_method": "company", "purpose": "resale", "partner_id": supplier_id,
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=H)
    assert response.status_code == 200, response.text
    purchase = client.get("/api/purchases", headers=H).json()["items"][0]
    before = _physical_state(db)
    backfill = client.post("/api/personal-advances", json={
        "debit_account_code": '6601',
        "advancer_name": "虚构垫付人", "amount": "101.00", "advance_date": "2026-10-02",
        "purchase_order_id": purchase["id"],
    }, headers=H)
    assert backfill.status_code == 422, backfill.text
    assert field(backfill.json(), "error", "code") == "VALIDATION_ERROR", backfill.text
    assert "不是个人垫付采购" in backfill.text, backfill.text
    assert _physical_state(db) == before


def _intake_company_purchase_with_personal_settlement(client, invoice_no="FICT-INTAKE-ADV.pdf"):
    """走真实收件业务入口生成公司采购（贷 2202）+ 个人代付垫付明细。"""
    response = client.post("/api/intakes/upload", files={
        "file": (invoice_no, b"%PDF-fictional-intake-advance", "application/pdf")}, headers=HU)
    assert response.status_code == 200, response.text
    intake_id = response.json()["id"]
    supplier_id, _ = api_create_supplier(client, H, name="虚构收件供应商")
    product_id, _ = api_create_product(client, H, name="虚构收件商品")
    draft = client.patch(f"/api/intakes/{intake_id}", json={

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": invoice_no, "direction": "in", "invoice_type": "special",
        "counterparty_name": "虚构收件供应商", "issue_date": "2026-10-02",
        "tax_rate": "0.13", "amount_with_tax": "113.00", "tax_amount": "13.00",
    }, headers=H)
    assert draft.status_code == 200, draft.text
    facts = {
             "business_kind": "purchase", "purpose": "materials", "actual_date": "2026-09-28",
             "delivery_completed": True, "partner_id": supplier_id, "amount_with_tax": "113.00",
             "tax_amount": "13.00", "input_tax_deducted": False,
             "items": [{"product_id": product_id, "quantity": 2, "unit_price": "56.50", "tax_rate": "0.13"}],
             "settlement": "personal", "settlement_date": "2026-09-29", "settlement_amount": "113.00",
             "advancer_name": "虚构垫付人"}
    saved = client.patch(f"/api/intakes/{intake_id}/business/facts",
                         json={"expected_revision": 0, "changes": facts}, headers=HU)
    assert saved.status_code == 200, saved.text
    preview = client.post(f"/api/intakes/{intake_id}/business/preview", headers=HU)
    assert preview.status_code == 200, preview.text
    result = client.post(f"/api/intakes/{intake_id}/business/execute",
                         json={"preview_token": preview.json()["preview_token"]}, headers=HU)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "executed", body
    return body["result"]["business_id"], body["result"]["personal_advance_id"]


def test_intake_company_purchase_cancel_cascades_2202_advance(client, db):
    """取消收件确认的公司采购单：2202 垫付明细关账且其"借 2202 / 贷 2241"凭证被红冲。"""
    order_id, advance_id = _intake_company_purchase_with_personal_settlement(client)
    advance = client.get(f"/api/personal-advances/{advance_id}", headers=H).json()
    assert advance["debit_account_code"] == "2202"
    assert advance["is_reversed"] is False
    advance_move = db.query(AccountMove).filter(
        AccountMove.source_type == "personal_advance",
        AccountMove.source_id == advance_id,
        AccountMove.is_reversal == False,
    ).first()
    assert advance_move is not None, "收件代付垫付凭证未生成"

    response = client.post(f"/api/purchases/{order_id}/cancel", headers=HU)
    assert response.status_code == 200, response.text

    row = client.get(f"/api/personal-advances/{advance_id}", headers=H).json()
    assert row["is_reversed"] is True
    db.expire_all()
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "personal_advance",
        AccountMove.source_id == advance_id,
        AccountMove.is_reversal == True,
    ).first() is not None, "垫付凭证未被红冲，2241 会悬挂"
    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("0.00")


def test_intake_company_purchase_cancel_blocked_with_active_repayment(client, db):
    """有未冲红偿还时取消收件公司采购被阻断；冲红偿还后可取消并级联关账。"""
    bank_id = _seed_bank(client, Decimal("500"))
    order_id, advance_id = _intake_company_purchase_with_personal_settlement(client)
    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "113.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
    }, headers=H)
    assert repaid.status_code == 200, repaid.text

    blocked = client.post(f"/api/purchases/{order_id}/cancel", headers=HU)
    assert blocked.status_code == 422, blocked.text
    assert _err_code(blocked) == "VALIDATION_ERROR", blocked.text
    assert "偿还" in blocked.text, blocked.text
    row = client.get(f"/api/personal-advances/{advance_id}", headers=H).json()
    assert row["is_reversed"] is False

    repayment = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == 1,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).first().repayment
    reversed_repayment = client.post(
        f"/api/personal-advances/{advance_id}/repayments/{repayment.id}/reverse", headers=HU)
    assert reversed_repayment.status_code == 200, reversed_repayment.text

    ok = client.post(f"/api/purchases/{order_id}/cancel", headers=HU)
    assert ok.status_code == 200, ok.text
    final = client.get(f"/api/personal-advances/{advance_id}", headers=H).json()
    assert final["is_reversed"] is True
