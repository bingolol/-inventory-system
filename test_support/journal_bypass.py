"""只在测试账本构造银行已冲、会计凭证漏冲的历史样本。"""
from engine_bank import BankEngine
from enums import TransactionType
from models import BankTransaction, Payment, Receipt
from models_finance import AccountMove
from operation_result import EntityType
from services.payable_status import recalculate_payment_status
from services.receivable_status import recalculate_sale_order_status


def seed_unposted_cash_reversal(db, account_id, identity, *, payment=False):
    """历史样本只有反向资金记录和银行流水。原单凭证保留，完整性约束始终生效。"""
    model = Payment if payment else Receipt
    kind = EntityType.PAYMENT if payment else EntityType.RECEIPT
    row = db.query(model).filter_by(id=identity, account_id=account_id).one()
    bank = db.query(BankTransaction).filter_by(
        id=row.bank_transaction_id, account_id=account_id).one()
    original = db.query(AccountMove).filter_by(
        source_type=kind.value, source_id=identity, is_reversal=False, state="posted").one()
    assert row.amount_l1 > 0 and bank.amount_l1 == row.amount_l1
    label = "付款" if payment else "收款"
    if payment:
        when = row.payment_date_l1
        mirror = Payment(payment_type=row.payment_type, payment_date_l1=when,
                         payment_method=row.payment_method,
                         withholding_tax_amount_l1=-row.withholding_tax_amount_l1)
    else:
        when = row.receipt_date_l1
        mirror = Receipt(receipt_type=row.receipt_type, receipt_date_l1=when,
                         receipt_method=row.receipt_method)
    mirror.account_id = account_id
    mirror.amount_l1 = -row.amount_l1
    mirror.bank_account_id = bank.bank_account_id
    mirror.source_type, mirror.source_id = row.source_type, row.source_id
    mirror.settled_entity_type, mirror.settled_entity_id = row.settled_entity_type, row.settled_entity_id
    mirror.description = f"冲销{label} #{identity}"
    db.add(mirror)
    db.flush()
    tx = BankEngine(db, account_id).record_transaction(
        bank_account_id=bank.bank_account_id, amount=row.amount_l1, transaction_date=when,
        transaction_type=TransactionType.INFLOW if payment else TransactionType.OUTFLOW,
        source_type=kind, source_id=mirror.id, description=f"冲销{label}: {mirror.description}",
        flow_category=bank.flow_category_l2, allow_overdraft=True,
    )
    mirror.bank_transaction_id = tx.id
    db.flush()
    if payment:
        recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, row.settled_entity_id)
    else:
        recalculate_sale_order_status(db, account_id, row.settled_entity_id)
    db.flush()
    assert db.query(AccountMove).filter_by(reversed_entry_id=original.id).count() == 0
