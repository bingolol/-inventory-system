"""Real HTTP probe: already posted purchase/invoice cannot be posted again as project cost."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from account_codes import ACCOUNTS_PAYABLE, PRODUCTION_COST, RAW_MATERIALS
from errors import BusinessError, ErrorCode
from models import BankTransaction, Invoice, InvoiceItem, Inventory, Payment, ProjectCostEntry, PurchaseItem, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.general_ledger_identity import get_existing_ledger_id
from tests.factories import api_create_product, api_create_supplier
from tests.integration.test_ledger_identity import _headers, _mcp_auth, _new, _scoped
from helpers import get_entity_id

AMOUNT = Decimal("1010.00")
DAY = date(2026, 6, 10)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _voucher(db, ledger_id, source_type, source_id):
    return db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type=source_type,
        source_id=source_id, state="posted", is_reversal=False).one()


def _journal_rows(db, move_id, ledger_id):
    return tuple(db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
        AccountMoveLine.credit_l2, AccountMoveLine.partner_id, AccountMoveLine.partner_type)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(AccountMoveLine.move_id == move_id, LedgerAccount.ledger_id == ledger_id)
        .order_by(AccountMoveLine.id).all())


def _balances(db, ledger_id):
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2) \
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id) \
        .join(AccountMove, AccountMove.id == AccountMoveLine.move_id).filter(
            LedgerAccount.ledger_id == ledger_id, AccountMove.ledger_id == ledger_id,
            AccountMove.state == "posted", LedgerAccount.code.in_((PRODUCTION_COST, ACCOUNTS_PAYABLE))).all()
    cost = sum((debit-credit for code,debit,credit in rows if code == PRODUCTION_COST), Decimal("0"))
    payables = sum((credit-debit for code,debit,credit in rows if code == ACCOUNTS_PAYABLE), Decimal("0"))
    return cost, payables


def _financial_snapshot(db):
    tables = (
        PurchaseOrder.__table__, PurchaseItem.__table__, Invoice.__table__, InvoiceItem.__table__,
        Inventory.__table__, StockMove.__table__, ProjectCostEntry.__table__, Payment.__table__,
        BankTransaction.__table__, AccountMove.__table__, AccountMoveLine.__table__,
    )
    return tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id)))
                 for table in tables)


@pytest.mark.parametrize("source_kind", [EntityType.PURCHASE_ORDER.value, EntityType.INVOICE.value])
def test_real_posted_source_cannot_duplicate_supplier_debt_and_project_cost(client, db, monkeypatch, source_kind):
    book = _new(client, "project-posted-source-" + source_kind)
    account_id = book["id"]
    headers = _headers(book)
    supplier_name = "合成实体材料供应商"
    supplier_id, _ = api_create_supplier(client, headers, name=supplier_name)
    product_id, _ = api_create_product(client, headers, name="合成实物材料")
    project = _ok(_scoped(client, "POST", "/api/projects", book,
        json={"name": "合成项目重复来源检查", "status": "active"}))
    project_id = get_entity_id(project)
    if source_kind == EntityType.PURCHASE_ORDER.value:
        purchased = _ok(_scoped(client, "POST", "/api/purchases/no-invoice", book, json={
            "supplier_id": supplier_id, "business_date": DAY.isoformat(),
            "payment_method": "company", "payment_status": "unpaid", "purpose": "materials",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": str(AMOUNT)}],
            "idempotency_key": "actual-purchase-original", "evidence": "合成实际无票采购收货",
        }))
        purchase_id = source_id = get_entity_id(purchased)
        assert type(purchase_id) is int and purchase_id > 0
    else:
        # A real blue invoice HAS an actual purchase order. Do not seed
        # an impossible unassociated blue invoice to get past the gate.
        invoiced = _ok(_scoped(client, "POST", "/api/invoices/quick", book, json={
            "invoice_no": "PROJECT-POSTED-REAL-BLUE", "direction": "in", "invoice_type": "ordinary",
            "certification_status": "n_a", "is_red_invoice": False, "tax_rate": "0.01",
            "amount_with_tax": str(AMOUNT), "tax_amount": "10.00",
            "counterparty_name": supplier_name, "seller_name": supplier_name, "buyer_name": book["name"],
            "issue_date": DAY.isoformat(), "business_date": DAY.isoformat(), "partner_id": supplier_id,
            "purchase_order_action": "auto_create", "payment_method": "company", "purpose": "materials",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "1000.00",
                       "tax_rate": "0.01"}],
        }))
        source_id = get_entity_id(invoiced)
        db.expire_all()
        invoice = db.query(Invoice).filter_by(id=source_id, account_id=account_id).one()
        assert invoice.related_order_type == EntityType.PURCHASE_ORDER.value and invoice.direction == "in"
        assert invoice.amount_with_tax_l1 == AMOUNT and not invoice.is_red_invoice
        purchase_id = invoice.related_order_id

    db.expire_all()
    purchase = db.query(PurchaseOrder).filter_by(id=purchase_id, account_id=account_id).one()
    assert purchase.supplier_id == supplier_id and purchase.status == "completed"
    assert purchase.total_price_l1 == AMOUNT and purchase.payment_status == "unpaid"
    ledger_id = get_existing_ledger_id(db, account_id)
    original = _voucher(db, ledger_id, EntityType.PURCHASE_ORDER.value, purchase_id)
    original_id = original.id
    original_rows = _journal_rows(db, original_id, ledger_id)
    assert original.date_l1 == DAY
    assert {row[0]:(row[1], row[2]) for row in original_rows} == {
        RAW_MATERIALS:(AMOUNT, Decimal("0")), ACCOUNTS_PAYABLE:(Decimal("0"),AMOUNT)}
    assert next(row[3] for row in original_rows if row[0] == ACCOUNTS_PAYABLE) == supplier_id
    assert _balances(db, ledger_id) == (Decimal("0"), AMOUNT)
    before = _financial_snapshot(db)
    db.rollback()

    proposed = {
        "project_id": project_id, "entry_type": "outsource_services", "amount": str(AMOUNT),
        "entry_date": DAY.isoformat(), "channel": "payable", "withholding_tax_amount": "0",
        "partner_id": supplier_id, "partner_type": "supplier",
        "source_type": source_kind, "source_id": source_id, "notes": "同一已经入账的原采购",
        "idempotency_key": "must-not-post-existing-source-again",
    }
    response = _scoped(client, "POST", "/api/projects/cost-entries", book, json=proposed)
    db.expire_all()
    if response.status_code == 200:
        # Only diagnose duplicate posting from actual persisted facts. A
        # successful response by itself is NOT proof of a double posting.
        new_id = get_entity_id(response.json())
        entry = db.query(ProjectCostEntry).filter_by(account_id=account_id, id=new_id,
            project_id=project_id).one()
        assert (entry.source_type, entry.source_id, entry.amount_l1) == (source_kind, source_id, AMOUNT)
        duplicate = _voucher(db, ledger_id, EntityType.PROJECT_COST_ENTRY.value, entry.id)
        duplicate_rows = _journal_rows(db, duplicate.id, ledger_id)
        assert duplicate.id != original_id and entry.voucher_ref == duplicate.id
        assert {row[0]:(row[1], row[2]) for row in duplicate_rows} == {
            PRODUCTION_COST:(AMOUNT, Decimal("0")), ACCOUNTS_PAYABLE:(Decimal("0"), AMOUNT)}
        assert next(row[3] for row in duplicate_rows if row[0] == ACCOUNTS_PAYABLE) == supplier_id
        assert _journal_rows(db, original_id, ledger_id) == original_rows
        assert _balances(db, ledger_id) == (AMOUNT, 2 * AMOUNT)
        pytest.fail(f"已实写重复：原采购凭证#{original_id} 应付1010仍在；同原件项目凭证#{duplicate.id}"
                    "再次借4001/贷2202各1010，应付变为2020。")
    else:
        # A meaningful source-level rejection and full financial zero-write
        # is required. Unrelated validation/auth/setup failures do not pass.
        code = response.json()["error"]["code"]
        assert code == ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY.value
        assert response.status_code == 422, response.text
        assert _financial_snapshot(db) == before
        assert _balances(db, ledger_id) == (Decimal("0"), AMOUNT)

    # The external assistant must not promise a second posting which the
    # authorized HTTP/dispatcher would refuse.
    from mcp_server import tools
    db.rollback()
    context = _mcp_auth(db, monkeypatch)
    selected = tools.set_current_account({"account_id": account_id,
        "instance_id": context["identity"]["instance_id"], "ledger_uid": book["ledger_uid"]})
    assert selected["current_account"]["id"] == account_id
    with pytest.raises(BusinessError) as preview_error:
        tools.create_project_cost_entry({**proposed, "dry_run": True})
    assert preview_error.value.code is ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY
    db.expire_all()
    assert _financial_snapshot(db) == before
    db.rollback()

    if source_kind == EntityType.PURCHASE_ORDER.value:
        # A different legitimately created account cannot nominate this
        # purchase as its own source, even with its own project and supplier.
        other = _new(client, "project-posted-source-other")
        other_project = get_entity_id(_ok(_scoped(client, "POST", "/api/projects", other,
            json={"name": "另一合成项目", "status": "active"})))
        other_supplier, _ = api_create_supplier(client, _headers(other), name="另一实际供应商")
        db.expire_all()
        before_foreign = _financial_snapshot(db)
        db.rollback()
        foreign = _scoped(client, "POST", "/api/projects/cost-entries", other, json={
            **proposed, "project_id": other_project, "partner_id": other_supplier,
            "idempotency_key": "foreign-source-must-not-post",
        })
        assert foreign.status_code == 409, foreign.text
        assert foreign.json()["error"]["code"] == ErrorCode.DATA_INTEGRITY_ERROR.value
        assert "原采购不属于当前账本或不存在" in foreign.json()["error"]["message"]
        db.expire_all()
        assert _financial_snapshot(db) == before_foreign
        db.rollback()
    else:
        assert source_kind == EntityType.INVOICE.value

    # Use the original material issue path instead: stock decreases one,
    # debit 4001 / credit 1403 and no second supplier payable.
    issue_body = {"project_id": project_id, "product_id": product_id, "quantity": 1,
                  "issue_date": (DAY+timedelta(days=1)).isoformat(),
                  "idempotency_key": "actual-project-material-issue"}
    issue = _ok(_scoped(client, "POST", "/api/projects/issues", book, json=issue_body))
    issue_id = get_entity_id(issue)
    db.expire_all()
    issue_move = _voucher(db, ledger_id, EntityType.PROJECT_ISSUE.value, issue_id)
    issue_rows = _journal_rows(db, issue_move.id, ledger_id)
    assert {row[0]:(row[1], row[2]) for row in issue_rows} == {
        PRODUCTION_COST:(AMOUNT, Decimal("0")), RAW_MATERIALS:(Decimal("0"),AMOUNT)}
    stock = db.query(StockMove).filter_by(account_id=account_id, source_type=EntityType.PROJECT_ISSUE.value,
        source_id=issue_id, product_id=product_id).one()
    assert stock.quantity_l1 == -1 and stock.total_cost_l2 == AMOUNT
    assert _balances(db, ledger_id) == (AMOUNT, AMOUNT)
    issued_facts = _financial_snapshot(db)
    db.rollback()
    issue_retry = _ok(_scoped(client, "POST", "/api/projects/issues", book, json=issue_body))
    assert get_entity_id(issue_retry) == issue_id and issue_retry["data"]["idempotent_replay"] is True
    db.expire_all()
    assert _financial_snapshot(db) == issued_facts
    db.rollback()

    # A genuinely separate unpaid outsourced service with NO original
    # document reference remains payable once. Exact replay is historical.
    outsource = {"project_id": project_id, "entry_type": "outsource_services", "amount": "75.00",
        "entry_date": DAY.isoformat(), "channel": "payable", "withholding_tax_amount": "0",
        "partner_id": supplier_id, "partner_type": "supplier", "notes": "独立实际外包安装服务，无原采购引用",
        "idempotency_key": "new-distinct-outsource"}
    selected = tools.set_current_account({"account_id": account_id,
        "instance_id": context["identity"]["instance_id"], "ledger_uid": book["ledger_uid"]})
    assert selected["current_account"]["id"] == account_id
    dry_run = tools.create_project_cost_entry({**outsource, "dry_run": True})
    assert dry_run["dry_run"] is True and Decimal(str(dry_run["amount_with_tax"])) == Decimal("75.00")
    db.expire_all()
    assert _financial_snapshot(db) == issued_facts
    db.rollback()
    new_service = _ok(_scoped(client, "POST", "/api/projects/cost-entries", book, json=outsource))
    service_id = get_entity_id(new_service)
    db.expire_all()
    service = db.query(ProjectCostEntry).filter_by(account_id=account_id, id=service_id).one()
    assert service.source_type is None and service.source_id is None and service.amount_l1 == Decimal("75.00")
    service_move = _voucher(db, ledger_id, EntityType.PROJECT_COST_ENTRY.value, service.id)
    service_rows = _journal_rows(db, service_move.id, ledger_id)
    assert {row[0]:(row[1], row[2]) for row in service_rows} == {
        PRODUCTION_COST:(Decimal("75.00"), Decimal("0")), ACCOUNTS_PAYABLE:(Decimal("0"), Decimal("75.00"))}
    assert _balances(db, ledger_id) == (AMOUNT+Decimal("75.00"), AMOUNT+Decimal("75.00"))
    final_facts = _financial_snapshot(db)
    db.rollback()
    again = _ok(_scoped(client, "POST", "/api/projects/cost-entries", book, json=outsource))
    assert get_entity_id(again) == service_id and again["data"]["idempotent_replay"] is True
    db.expire_all()
    assert _financial_snapshot(db) == final_facts
    assert _journal_rows(db, original_id, ledger_id) == original_rows
