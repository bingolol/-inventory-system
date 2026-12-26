"""跨测试文件共用的对账/月结夹具（避免各测试文件各抄一份）。"""
import uuid
from decimal import Decimal

import models
from commands.reversal_ops import reverse_single_receipt
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
)
from helpers import field, get_account_id, make_headers
from models import BankTransaction, Receipt
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from test_support.journal_bypass import suppress_cash_journal_reversal


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="fix"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", items=None):
    payload = {
        "date": date_str,
        "cash_balance": "0", "bank_balance": bank, "accounts_receivable": "0",
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": "0",
        "force": False,
    }
    if items is not None:
        payload["items"] = [
            {"product_id": pid, "quantity": qty, "unit_cost": str(cost)}
            for pid, qty, cost in items
        ]
    resp = client.post("/api/opening-balances", json=payload, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _no_invoice_sale(client, product_id, qty, gross_unit_price,
                     date_str="2026-06-10", customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": date_str,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": qty,
                   "gross_unit_price": str(gross_unit_price)}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _receipt(client, sale_id, bank_id, amount, date_str="2026-06-20"):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": str(amount),
        "receipt_method": "company",
        "receipt_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def dup_move(db, orig_move, *, name_suffix="DUP"):
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == orig_move.id).all()
    dup = AccountMove(
        ledger_id=orig_move.ledger_id,
        journal_id=orig_move.journal_id,
        name=f"{orig_move.name or 'M'}-{name_suffix}-{uuid.uuid4().hex[:4]}",
        move_type=orig_move.move_type,
        date_l1=orig_move.date_l1,
        state="posted",
        ref=orig_move.ref,
        source_type=orig_move.source_type,
        source_id=orig_move.source_id,
        amount_total_l2=float(orig_move.amount_total_l2),
        amount_untaxed_l2=float(orig_move.amount_untaxed_l2),
        amount_tax_l2=float(orig_move.amount_tax_l2),
        is_reversal=False,
    )
    db.add(dup)
    db.flush()
    for line in lines:
        db.add(AccountMoveLine(
            move_id=dup.id,
            ledger_account_id=line.ledger_account_id,
            debit_l2=float(line.debit_l2),
            credit_l2=float(line.credit_l2),
            name=line.name,
            partner_id=line.partner_id,
            partner_type=line.partner_type,
        ))
    return dup


def setup_202_error(client, db):
    """已知错例：202 元收款后冲销，只冲流水不冲原收款凭证。"""
    h = _h()
    pid, _ = api_create_product(client, h)
    customer_id, _ = api_create_customer(client, h)
    bank_id, _ = api_create_bank_account(client, h)
    _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
    sale_id = _no_invoice_sale(
        client, pid, 1, "202.00", date_str="2026-06-10", customer_id=customer_id)
    receipt_id = _receipt(client, sale_id, bank_id, "202.00", date_str="2026-06-20")
    with suppress_cash_journal_reversal():
        reverse_single_receipt(db, get_account_id(), receipt_id)
    db.commit()
    db.expire_all()
    reversal = db.query(Receipt).filter(
        Receipt.description == f"冲销收款 #{receipt_id}").one()
    mirror_tx = db.query(BankTransaction).filter(
        BankTransaction.source_type == EntityType.RECEIPT.value,
        BankTransaction.source_id == reversal.id,
    ).one()
    original_voucher = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt_id,
        AccountMove.is_reversal == False,  # noqa: E712
    ).order_by(AccountMove.id).first()
    assert original_voucher is not None
    return {
        "pid": pid,
        "customer_id": customer_id,
        "bank_id": bank_id,
        "sale_id": sale_id,
        "receipt_id": receipt_id,
        "reversal_id": reversal.id,
        "mirror_tx_id": mirror_tx.id,
        "voucher_id": original_voucher.id,
        "voucher_name": original_voucher.name,
        "voucher_date": original_voucher.date_l1.isoformat(),
    }


def business_snapshot(db):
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
