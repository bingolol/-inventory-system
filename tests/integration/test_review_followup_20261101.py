"""2026-11-01 复审修复回归：订正预填的数据源、MCP 付款提示科目、待核状态口径。"""
from datetime import date, datetime
from decimal import Decimal
import uuid

import pytest
from pydantic import ValidationError

from commands.base import dispatch
from commands.orders import CreateOrder
from enums import INVOICE_LINK_ORDER_TYPE_VALUES
from errors import BusinessError, ErrorCode
from helpers import get_account_id, get_entity_id, headers
from models_finance import SurchargeDeclaration, VATDeclaration
from routers.tax_declaration import list_declarations
from factories import api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from test_support.command_session import signed_in
from test_support.ledger_binding import discovered_test_selection
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_source_history_protected_deletions import _snap
from tests.integration.test_tax_declaration_revision_sources import _vat


def test_declaration_list_returns_evidence_for_correction_prefill(client, db):
    """订正弹窗预填依赖列表返回证据；待核标记依赖 verification_status 而不是日期有无。"""
    account_id = get_account_id()
    vat = VATDeclaration(
        account_id=account_id, period="2026-Q1", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("0"), output_tax_l1=Decimal("0"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("0"),
        declared_vat_l1=Decimal("71.28"), declared_at=datetime(2026, 4, 7, 9, 0),
        source_evidence="电子税务局申报查询页", verification_status="verified",
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
    )
    db.add(vat)
    db.flush()
    db.add(SurchargeDeclaration(
        account_id=account_id, period="2026-Q1", vat_declaration_id=vat.id,
        urban_construction_tax_l1=Decimal("7.00"), education_surcharge_l1=Decimal("3.00"),
        local_education_surcharge_l1=Decimal("2.00"), total_l1=Decimal("12.00"),
        # 存量记录：declared_at 有值（旧语义=录入时间），但证据未核实 → 仍须标待核
        declared_at=datetime(2026, 4, 7, 9, 0), source_evidence="",
        verification_status="pending", status="posted",
    ))
    db.commit()

    rows = list_declarations(account_id=account_id, db=db)
    db.rollback()
    response = client.get("/api/tax/declarations", headers=headers(account_id))
    assert response.status_code == 200, response.text
    assert response.json() == rows

    assert rows[0]["vat_source_evidence"] == "电子税务局申报查询页"
    assert rows[0]["vat_declared_at"] == "2026-04-07T09:00:00"
    assert rows[0]["surcharge_source_evidence"] == ""
    assert rows[0]["surcharge_verification_status"] == "pending"
    assert rows[0]["surcharge_notes"] == ""


def _purchase_facts(client, db):
    import models
    aid = get_account_id()
    pid, _ = api_create_product(client, headers(aid), track_inventory=True, purchase_price="100.00")
    sid, _ = api_create_supplier(client, headers(aid), name=f"合成供应商-{uuid.uuid4().hex[:8]}")
    db.expire_all()
    assert db.query(models.Product).filter_by(account_id=aid, id=pid).one()
    supplier = db.query(models.Supplier).filter_by(account_id=aid, id=sid).one()
    name = supplier.name
    db.rollback()
    return aid, pid, sid, name


def _create_actual_purchase(client, db, *, purpose="resale", method="company"):
    aid, pid, sid, _ = _purchase_facts(client, db)
    payload = {
        "supplier_id": sid, "business_date": "2026-11-01",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": "100.00"}],
        "payment_method": method, "payment_status": "unpaid", "purpose": purpose,
        "idempotency_key": f"REVIEW-PURCHASE-{uuid.uuid4().hex}",
    }
    if method == "private_advance":
        payload.update(payment_status="paid", advancer_name="测试垫付人", advance_date="2026-11-01")
    response = client.post("/api/purchases/no-invoice", headers=headers(aid), json=payload)
    assert response.status_code == 200, response.text
    return aid, pid, sid, response.json()["data"]["purchase_id"]


def _historical_draft(client, db, *, inventory_code=None):
    """A genuine unposted legacy shape with real master data and original line.

    The modern order entry never manufactures incomplete drafts. This initial
    fixture represents the allowed old unposted record: no voucher or stock
    movement exists. Every subsequent edit/cancel/confirm uses actual HTTP.
    """
    import models
    aid, pid, sid, _ = _purchase_facts(client, db)
    order = models.PurchaseOrder(
        account_id=aid, order_no=f"CG-DRAFT-{uuid.uuid4().hex[:12]}",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("0"), status="pending", order_type="retail",
        source_type="no_invoice", payment_method="company", payment_status="unpaid",
        inventory_account_code_l3=inventory_code, supplier_id=sid,
    )
    db.add(order)
    db.flush()
    db.add(models.PurchaseItem(
        order_id=order.id, product_id=pid, quantity_l1=1, unit_price_l1=Decimal("100.00"),
        tax_rate_l1=Decimal("0"), total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("0"), amount_with_tax_l1=Decimal("100.00"),
    ))
    db.commit()
    oid = order.id
    assert not _purchase_moves(db, aid, oid)
    assert not db.query(models.StockMove).filter_by(
        account_id=aid, source_type="purchase_order", source_id=oid,
    ).count()
    return aid, pid, sid, oid


def _purchase_moves(db, aid, oid):
    from models_finance import AccountMove
    ledger = get_existing_ledger_id(db, aid)
    return db.query(AccountMove).filter_by(
        ledger_id=ledger, source_type="purchase_order", source_id=oid, state="posted",
    ).order_by(AccountMove.id).all()


def _journal_lines(db, move):
    from models_finance import AccountMoveLine, LedgerAccount
    return {code: debit-credit for code, debit, credit in db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id==LedgerAccount.id).filter(
        AccountMoveLine.move_id==move.id, LedgerAccount.ledger_id==move.ledger_id,
    ).all()}


def _require_order_lock(response, db, aid, oid, before):
    import models
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "ORDER_NOT_EDITABLE", response.text
    db.expire_all()
    assert error["data"]["order_no"] == db.query(models.PurchaseOrder).filter_by(account_id=aid, id=oid).one().order_no
    assert _snap(db) == before


def _invoice_payload(client, db):
    aid, pid, sid, supplier = _purchase_facts(client, db)
    import models
    buyer = db.get(models.Account, aid).name
    db.rollback()
    return aid, pid, sid, {
        "invoice_no": f"REVIEW-INV-{uuid.uuid4().hex[:12]}", "direction": "in",
        "invoice_type": "ordinary", "certification_status": "n_a", "is_red_invoice": False,
        "amount_with_tax": "113.00", "tax_rate": "0.13", "tax_amount": "13.00",
        "counterparty_name": supplier, "seller_name": supplier, "buyer_name": buyer,
        "issue_date": "2026-11-01", "business_date": "2026-11-01",
        "purchase_order_action": "auto_create", "payment_method": "company", "partner_id": sid,
        "items": [{"product_id": pid, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13",
                   "tax_amount": "13.00", "amount_with_tax": "113.00"}],
    }


def _historical_unlinked_invoice(client, db):
    """An older, actual face-shaped invoice with no linked posting yet."""
    import models
    aid, pid, _, payload = _invoice_payload(client, db)
    invoice = models.Invoice(
        account_id=aid, invoice_no=f"INV-HISTORY-{uuid.uuid4().hex[:10].upper()}",
        direction="in", invoice_type="ordinary", tax_rate_l1=Decimal("0.13"),
        amount_without_tax_l1=Decimal("100.00"), tax_amount_l1=Decimal("13.00"),
        amount_with_tax_l1=Decimal("113.00"), issue_date_l1=datetime(2026, 11, 1),
        counterparty_name=payload["counterparty_name"], seller_name=payload["seller_name"],
        buyer_name=payload["buyer_name"], certification_status_l3="n_a",
        change_type_l1="normal", is_red_invoice=False, review_status_l1="not_required",
    )
    db.add(invoice)
    db.flush()
    db.add(models.InvoiceItem(
        invoice_id=invoice.id, product_id=pid, quantity_l1=1, unit_price_l1=Decimal("100.00"),
        tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("13.00"), amount_with_tax_l1=Decimal("113.00"),
    ))
    db.commit()
    assert invoice.related_order_type is None and invoice.related_order_id is None
    return aid, invoice.id


def test_create_purchase_order_requires_inventory_account(client, db):
    """采购用途不能猜；建票父必须确认用途，裸子命令也不能绕过。"""
    import models
    aid, pid, sid, payload = _invoice_payload(client, db)
    before = _snap(db)
    for body, detail in (
        (payload, "自动采购须明确实际采购用途"),
        ({**payload, "purpose": "9999"}, "不支持的采购用途"),
    ):
        rejected = client.post("/api/invoices/quick", headers=headers(aid), json=body)
        assert rejected.status_code == 422, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "VALIDATION_ERROR" and detail in error["data"]["details"]
        assert _snap(db) == before
    created = client.post("/api/invoices/quick", headers=headers(aid), json={**payload, "purpose": "materials"})
    assert created.status_code == 200, created.text
    oid = created.json()["data"]["related_order_id"]
    db.expire_all()
    order = db.query(models.PurchaseOrder).filter_by(account_id=aid, id=oid).one()
    assert order.inventory_account_code_l3 == "1403"
    assert order.source_invoice_id == get_entity_id(created.json())
    assert _journal_lines(db, _purchase_moves(db, aid, oid)[0]) == {"1403": Decimal("113.00"), "2202": Decimal("-113.00")}
    invoice_no, invoice_id = order.auto_generated_from, order.source_invoice_id
    # Check the obsolete direct child path with a real signed-in session and
    # a real invoice. It is not an authorized substitute for CreateInvoice.
    with signed_in(db, aid):
        persisted = _snap(db)
        with pytest.raises(BusinessError) as direct:
            dispatch(CreateOrder(
                order_type="purchase", account_id=aid, operator="user", supplier_id=sid,
                business_date=datetime(2026, 11, 1), items=[{"product_id": pid,
                    "quantity_l1": 1, "unit_price_l1": Decimal("100.00"), "tax_rate_l1": Decimal("0.13")}],
                auto_generated_from=invoice_no, source_invoice_id=invoice_id,
                deduct_inventory=True, has_invoice=True, payment_method="company", payment_status="unpaid",
            ), db)
        assert direct.value.code == ErrorCode.VALIDATION_ERROR
        assert "必须由实际建票命令派发" in direct.value.data["details"]
        assert _snap(db) == persisted

def test_invoice_update_rejects_invalid_related_order_type():
    """发票更新接口的关联单据类型也接同一 pattern，不能绕过校验。"""
    from schemas.invoice import InvoiceUpdate

    with pytest.raises(ValidationError):
        InvoiceUpdate(related_order_type="banana")


def test_surcharge_correction_saves_notes_without_amount_change(client, db):
    """金额不变只补真实备注/申报依据，原版本及所有财务分录不变。"""
    aid = get_account_id()
    vat = _vat(client, "2026-Q2", "100.00", "合成增值税申报原件", "2026-07-07")
    assert vat.status_code == 200, vat.text
    vat_id = vat.json()["data"]["id"]
    payload = {
        "period": "2026-Q2", "vat_declaration_id": vat_id, "notes": "旧备注",
        "urban_construction_tax_l1": "7.00", "education_surcharge_l1": "3.00",
        "local_education_surcharge_l1": "2.00",
    }
    first = client.post("/api/tax/surcharge-declaration", headers=headers(aid), json=payload)
    assert first.status_code == 200, first.text
    old_id = first.json()["data"]["id"]
    db.expire_all()
    old = db.get(SurchargeDeclaration, old_id)
    assert old.notes == "旧备注" and old.verification_status == "pending"
    assert old.total_l1 == Decimal("12.00") and old.vat_declaration_id == vat_id
    before = _snap(db)
    corrected = client.post("/api/tax/surcharge-declaration", headers=headers(aid), json={
        **payload, "expected_current_id": old_id, "revision_reason": "核实原申报回执",
        "notes": "补录申报回执", "declared_at": "2026-07-08",
        "source_evidence": "合成附加税正式申报回执",
    })
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["data"]["posted"] == "no_change"
    db.expire_all()
    row = db.query(SurchargeDeclaration).filter_by(account_id=aid, period="2026-Q2", is_current=True).one()
    original = db.get(SurchargeDeclaration, old_id)
    assert row.id == corrected.json()["data"]["id"] and row.supersedes_id == old_id
    assert not original.is_current and original.notes == "旧备注"
    assert original.verification_status == "pending" and original.declared_at is None
    assert row.notes == "补录申报回执" and row.verification_status == "verified"
    assert row.source_evidence == "合成附加税正式申报回执"
    # Public BusinessDate represents the actual calendar date, not time of day.
    assert row.declared_at == datetime(2026, 7, 8)
    assert row.vat_declaration_id == vat_id
    assert (row.urban_construction_tax_l1,row.education_surcharge_l1,row.local_education_surcharge_l1,row.total_l1) == (
        Decimal("7.00"),Decimal("3.00"),Decimal("2.00"),Decimal("12.00"))
    after = _snap(db)
    assert {table for table in before if before[table] != after[table]} == {"surcharge_declarations"}

def test_purchase_inventory_account_can_be_filled_before_completion(client, db):
    """历史未完成采购单可补齐存货科目；已完成单必须走冲红/取消。"""
    import models
    aid, _, _, pending_id = _historical_draft(client, db)
    _, _, _, completed_id = _create_actual_purchase(client, db)
    db.expire_all()
    pending = db.get(models.PurchaseOrder, pending_id)
    completed = db.get(models.PurchaseOrder, completed_id)
    assert pending.inventory_account_code_l3 is None and pending.status == "pending"
    assert completed.status == "completed" and completed.inventory_account_code_l3 == "1405"
    before = _snap(db)
    changed = client.put(f"/api/purchases/{pending_id}", headers=headers(aid), json={
        "inventory_account_code": "1403",
    })
    assert changed.status_code == 200, changed.text
    db.expire_all()
    pending = db.get(models.PurchaseOrder, pending_id)
    assert pending.inventory_account_code_l3 == "1403" and pending.status == "pending"
    assert not _purchase_moves(db, aid, pending_id)
    after = _snap(db)
    assert {table for table in before if before[table] != after[table]} == {"purchase_orders"}
    locked = client.put(f"/api/purchases/{completed_id}", headers=headers(aid), json={
        "inventory_account_code": "1403",
    })
    _require_order_lock(locked, db, aid, completed_id, after)
    from commands.orders import RestoreOrder
    with signed_in(db, aid):
        persisted = _snap(db)
        with pytest.raises(BusinessError) as restore:
            dispatch(RestoreOrder(order_type="purchase", account_id=aid, operator="user", order_id=pending_id), db)
        assert restore.value.code == ErrorCode.ORDER_NOT_EDITABLE
        assert _snap(db) == persisted

def test_pending_purchase_completed_posts_journal_with_filled_account(client, db):
    """补齐存货科目后把未完成单置完成，必须真正入账且用补齐后的科目。"""
    import models
    aid, pid, _, oid = _historical_draft(client, db)
    response = client.put(f"/api/purchases/{oid}", headers=headers(aid), json={
        "inventory_account_code": "1403", "status": "completed",
    })
    assert response.status_code == 200, response.text
    db.expire_all()
    order = db.get(models.PurchaseOrder, oid)
    assert order.status == "completed" and order.inventory_account_code_l3 == "1403"
    moves = _purchase_moves(db, aid, oid)
    assert len(moves) == 1 and not moves[0].is_reversal
    assert moves[0].date_l1 == date(2026,11,1)
    assert _journal_lines(db, moves[0]) == {"1403": Decimal("100.00"), "2202": Decimal("-100.00")}
    stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert stock.quantity_l4 == 1 and stock.total_value_l4 == Decimal("100.00")
    before = _snap(db)
    again = client.put(f"/api/purchases/{oid}", headers=headers(aid), json={
        "inventory_account_code": "1403", "status": "completed",
    })
    _require_order_lock(again, db, aid, oid, before)

def test_cancelled_purchase_restore_cannot_generate_entry(client, db):
    """完成入账后取消并冲红，恢复请求不能新增正向凭证。"""
    import models
    aid, pid, _, oid = _create_actual_purchase(client, db)
    moves = _purchase_moves(db, aid, oid)
    assert len(moves) == 1 and not moves[0].is_reversal
    original_id = moves[0].id
    original_lines = _journal_lines(db, moves[0])
    assert original_lines == {"1405": Decimal("100.00"), "2202": Decimal("-100.00")}
    cancelled = client.post(f"/api/purchases/{oid}/cancel", headers=headers(aid))
    assert cancelled.status_code == 200, cancelled.text
    db.expire_all()
    assert db.get(models.PurchaseOrder, oid).status == "cancelled"
    moves = _purchase_moves(db, aid, oid)
    assert len(moves) == 2
    original = next(m for m in moves if not m.is_reversal)
    reversal = next(m for m in moves if m.is_reversal)
    assert original.id == original_id and _journal_lines(db, original) == original_lines
    assert reversal.reversed_entry_id == original_id
    assert _journal_lines(db, reversal) == {code: -amount for code, amount in original_lines.items()}
    stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert stock.quantity_l4 == 0 and stock.total_value_l4 == 0
    before = _snap(db)
    restore = client.put(f"/api/purchases/{oid}", headers=headers(aid), json={"status": "completed"})
    _require_order_lock(restore, db, aid, oid, before)
    assert len([m for m in _purchase_moves(db, aid, oid) if not m.is_reversal]) == 1

def test_cancelled_unposted_purchase_cannot_be_activated(client, db):
    """从未入账的采购草稿取消后同样不能恢复。"""
    import models
    aid, pid, _, oid = _historical_draft(client, db, inventory_code="1405")
    cancel = client.post(f"/api/purchases/{oid}/cancel", headers=headers(aid))
    assert cancel.status_code == 200, cancel.text
    db.expire_all()
    assert db.get(models.PurchaseOrder, oid).status == "cancelled"
    assert not _purchase_moves(db, aid, oid)
    assert not db.query(models.StockMove).filter_by(account_id=aid, product_id=pid).count()
    before = _snap(db)
    restore = client.put(f"/api/purchases/{oid}", headers=headers(aid), json={"status": "completed"})
    _require_order_lock(restore, db, aid, oid, before)
    assert db.get(models.PurchaseOrder, oid).status == "cancelled"
    assert not _purchase_moves(db, aid, oid)

def test_invoice_update_rejects_half_related_link(client, db):
    """关联类型与 ID 必须同时提供，不能落半条关联。"""
    aid, iid = _historical_unlinked_invoice(client, db)
    before = _snap(db)
    for half_link in ({"related_order_id": 123}, {"related_order_type": "purchase_order"}):
        rejected = client.put(f"/api/invoices/{iid}", headers=headers(aid), json=half_link)
        assert rejected.status_code == 422, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "必须同时提供" in error["data"]["details"]
        assert _snap(db) == before

def test_invoice_update_rejects_nonexistent_related_order(client, db):
    """更新关联必须是实际同账目标；缺失/异账同码且零写，真实补票可通过。"""
    import models
    aid, iid = _historical_unlinked_invoice(client, db)
    db.expire_all()
    invoice = db.query(models.Invoice).filter_by(account_id=aid, id=iid).one()
    party = invoice.counterparty_name
    supplier = db.query(models.Supplier).filter_by(account_id=aid, name=party).one().id
    product = invoice.items[0].product_id
    db.rollback()

    def purchase(book, sid, pid):
        response = client.post("/api/purchases/no-invoice", headers=headers(book), json={
            "supplier_id": sid, "business_date": "2026-11-01", "purpose": "resale",
            "payment_method": "company", "payment_status": "unpaid",
            "items": [{"product_id": pid, "quantity": 1, "unit_price": "113.00"}],
            "idempotency_key": f"REVIEW-LINK-{uuid.uuid4().hex}",
        })
        assert response.status_code == 200, response.text
        return response.json()["data"]["purchase_id"]

    same_id = purchase(aid, supplier, product)
    foreign = client.post("/api/accounts", headers=headers(aid), json={
        "name": "合成票务外账", "type": "company",
        "code": f"REVIEW-OTHER-{uuid.uuid4().hex[:8]}",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
        "initial_effective_date": "2020-01-01",
    })
    assert foreign.status_code == 200, foreign.text
    other = foreign.json()["id"]
    other_sid, _ = api_create_supplier(client, headers(other), name=party)
    other_pid, _ = api_create_product(client, headers(other), track_inventory=True)
    other_id = purchase(other, other_sid, other_pid)
    assert same_id != other_id
    before = _snap(db)
    for bad in (999999, other_id):
        rejected = client.put(f"/api/invoices/{iid}", headers=headers(aid), json={
            "related_order_type": "purchase_order", "related_order_id": bad,
        })
        assert rejected.status_code == 404, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "ORDER_NOT_FOUND"
        assert error["data"] == {"order_type": "purchase_order", "order_id": bad}
        assert party not in error["message"] and "合成票务外账" not in error["message"]
        assert _snap(db) == before
    linked = client.put(f"/api/invoices/{iid}", headers=headers(aid), json={
        "related_order_type": "purchase_order", "related_order_id": same_id,
    })
    assert linked.status_code == 200, linked.text
    db.expire_all()
    actual = db.query(models.Invoice).filter_by(account_id=aid, id=iid).one()
    assert (actual.related_order_type, actual.related_order_id) == ("purchase_order", same_id)
    assert actual.amount_with_tax_l1 == Decimal("113.00") and actual.tax_amount_l1 == Decimal("13.00")
    assert len(actual.items) == 1 and actual.items[0].product_id == product
    after = _snap(db)
    assert {table for table, rows in before.items() if rows != after[table]} == {"invoices"}


def test_invoice_link_order_types_match_enums():
    """关联校验集合与 schema pattern 共用 enums 真相源。"""
    from crud.invoice_linkage import VALID_ORDER_TYPES

    assert tuple(item.value for item in VALID_ORDER_TYPES) == INVOICE_LINK_ORDER_TYPE_VALUES




def test_private_advance_purchase_uses_2241_and_cannot_be_paid_again(client, db, authenticated_cash_mcp):
    """真实个人垫付采购的付款借方仍是2241，但不能重复付款，应走按人偿还。"""
    import models
    from finance_integration import resolve_payment_debit_account
    from mcp_server import tools

    aid, pid, _, oid = _create_actual_purchase(client, db, method="private_advance")
    db.expire_all()
    order = db.get(models.PurchaseOrder, oid)
    assert order.payment_status == "paid" and order.payment_method == "private_advance"
    assert resolve_payment_debit_account("purchase", purchase_order=order) == "2241"
    moves = _purchase_moves(db, aid, oid)
    assert len(moves) == 1 and _journal_lines(db, moves[0]) == {"1405": Decimal("100.00"), "2241": Decimal("-100.00")}
    advance = db.query(models.PersonalAdvance).filter_by(
        account_id=aid, settled_entity_type="purchase_order", settled_entity_id=oid,
    ).one()
    assert advance.advancer_name == "测试垫付人" and advance.advance_date_l1.date() == date(2026,11,1)
    assert advance.amount_l1 is None and advance.amount_l2 == Decimal("100.00")
    assert advance.remaining_amount == Decimal("100.00") and not advance.is_reversed
    stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert stock.quantity_l4 == 1 and stock.total_value_l4 == Decimal("100.00")
    identity = tools.get_connection_context({})["identity"]
    selected = discovered_test_selection(tools, {"account_id": aid, "instance_id": identity["instance_id"]})
    bound = tools.set_current_account(selected)
    assert bound["current_account"]["ledger_uid"] == selected["ledger_uid"]
    before = _snap(db)
    for dry in (True, False):
        with pytest.raises(BusinessError) as caught:
            tools.create_payment({
                "payment_method": "company", "withholding_tax_amount": 0,
                "payment_type": "purchase", "related_entity_type": "purchase_order",
                "related_entity_id": oid, "amount": 10, "payment_date": "2026-11-01",
                "dry_run": dry,
            })
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "垫付明细偿还" in caught.value.ai_instruction
        assert _snap(db) == before