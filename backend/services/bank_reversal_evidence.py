"""Proof of actual funds reversal for voucher-only historical repair.

This read-only boundary verifies the persisted original, opposite cash document
and bank event. Current bank claim eligibility and historical voucher
ownership are separate predicates. The command's existing validation,
authorization, transaction and impact contract govern the actual repair.
"""
from domain.ledger_sign import signed_by_side
from errors import BusinessError, ErrorCode
from models import BankTransaction
from operation_result import EntityType


def _read_bank_transaction(db, account_id, tx_id):
    """Evidence uses an explicit same-account read, never a claim/write lock."""
    return db.query(BankTransaction).filter_by(account_id=account_id, id=tx_id).first()


def require_bank_voucher_reversal_evidence(db, account_id, source_type, source_id, original, reversal_date=None):
    """Voucher-only repair is allowed only after the matching bank event was reversed."""
    from account_codes import BANK_DEPOSITS
    from enums import TransactionType
    from models import Payment, Receipt
    from models_finance import AccountMoveLine, LedgerAccount
    from utils import _d

    if original is None or source_type not in (
        EntityType.BANK_ENTRY.value,
        EntityType.RECEIPT.value,
        EntityType.PAYMENT.value,
    ):
        return
    lines = (
        db.query(AccountMoveLine)
        .join(
            LedgerAccount,
            LedgerAccount.id == AccountMoveLine.ledger_account_id,
        )
        .filter(
            AccountMoveLine.move_id == original.id,
            LedgerAccount.ledger_id == original.ledger_id,
            LedgerAccount.code.like(BANK_DEPOSITS + "%"),
        )
        .all()
    )
    # Only bank-backed receipt/payment vouchers are in scope. Fail closed on a
    # partly missing bank link, but leave genuinely non-bank sources alone.
    doc = None
    if source_type != EntityType.BANK_ENTRY.value:
        model = Receipt if source_type == EntityType.RECEIPT.value else Payment
        doc = db.query(model).filter_by(account_id=account_id, id=source_id).first()
        if not lines and (doc is None or (doc.bank_account_id is None and doc.bank_transaction_id is None)):
            return

    def fail():
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={
                "details": "该银行来源凭证不能单独冲红：未证明对应原资金已完整冲销。"
                "请使用原收付款/银行流水的正式冲红入口；只有已确认资金镜像漏冲凭证"
                "才可从凭证补冲。",
                "source_type": source_type,
                "source_id": source_id,
            },
        )

    if not lines:
        fail()
    if source_type == EntityType.BANK_ENTRY.value:
        tx = _read_bank_transaction(db, account_id, source_id)
        if tx is None or not tx.is_reversed or tx.source_type is not None:
            fail()
        mirrors = (
            db.query(BankTransaction)
            .filter_by(
                account_id=account_id, source_type=EntityType.REVERSAL.value, source_id=source_id, is_reversed=False
            )
            .all()
        )
        if len(mirrors) != 1:
            fail()
        mirror = mirrors[0]
    else:
        is_receipt = source_type == EntityType.RECEIPT.value
        model = Receipt if is_receipt else Payment
        date_field = "receipt_date_l1" if is_receipt else "payment_date_l1"
        type_field = "receipt_type" if is_receipt else "payment_type"
        method_field = "receipt_method" if is_receipt else "payment_method"
        direction = TransactionType.INFLOW if is_receipt else TransactionType.OUTFLOW
        label = "收款" if is_receipt else "付款"
        if doc is None or doc.amount_l1 <= 0:
            fail()
        tx = _read_bank_transaction(db, account_id, doc.bank_transaction_id)
        if (
            tx is None
            or tx.source_type != source_type
            or tx.source_id != doc.id
            or tx.bank_account_id != doc.bank_account_id
            or tx.transaction_type != direction
            or tx.amount_l1 != doc.amount_l1
            or tx.transaction_date_l1.date() != getattr(doc, date_field).date()
        ):
            fail()
        docs = db.query(model).filter_by(account_id=account_id, description=f"冲销{label} #{source_id}").all()
        if len(docs) != 1:
            fail()
        reverse_doc = docs[0]
        if (
            reverse_doc.amount_l1 != -doc.amount_l1
            or reverse_doc.bank_account_id != doc.bank_account_id
            or getattr(reverse_doc, type_field) != getattr(doc, type_field)
            or getattr(reverse_doc, method_field) != getattr(doc, method_field)
            or reverse_doc.settled_entity_type != doc.settled_entity_type
            or reverse_doc.settled_entity_id != doc.settled_entity_id
        ):
            fail()
        if not is_receipt and (
            doc.withholding_tax_amount_l1 is None
            or reverse_doc.withholding_tax_amount_l1 != -doc.withholding_tax_amount_l1
        ):
            fail()
        mirror = _read_bank_transaction(db, account_id, reverse_doc.bank_transaction_id)
        if (
            mirror is None
            or mirror.source_type != source_type
            or mirror.source_id != reverse_doc.id
            or mirror.transaction_date_l1.date() != getattr(reverse_doc, date_field).date()
        ):
            fail()

    if (
        mirror.id == tx.id
        or mirror.is_reversed
        or mirror.bank_account_id != tx.bank_account_id
        or mirror.amount_l1 != tx.amount_l1
        or tx.amount_l1 <= 0
        or tx.transaction_type not in (TransactionType.INFLOW, TransactionType.OUTFLOW)
        or mirror.transaction_type
        != (TransactionType.OUTFLOW if tx.transaction_type == TransactionType.INFLOW else TransactionType.INFLOW)
        or tx.transaction_date_l1.date() != original.date_l1
        or mirror.transaction_date_l1.date() != (reversal_date or original.date_l1)
    ):
        fail()
    signed_amount = _d(tx.amount_l1) if tx.transaction_type == TransactionType.INFLOW else -_d(tx.amount_l1)
    bank_amount = sum((signed_by_side(_d(line.debit_l2), _d(line.credit_l2), "net") for line in lines), _d(0))
    if bank_amount != signed_amount:
        fail()
