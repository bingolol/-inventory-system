"""Original purchase voucher and responsibility facts shared by purchase consumers.

This lower read boundary neither derives effective supplemental valuation nor
resolves return allocations. Both need the same original source identities.
"""
from collections import defaultdict

from account_codes import ACCOUNTS_PAYABLE, INVENTORY_ACCOUNT_CODES, OTHER_PAYABLES
from enums import AccountMoveState, PaymentMethod
from errors import BusinessError, ErrorCode
from lineage import reads
from models import PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


def _invalid(details):
    return BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
        "field": "purchase_return_source", "field_label": "采购退货原单及实际原凭证科目", "details": details,
    }, ai_instruction="STOP_RETRYING. 核对实际原采购、原凭证、退货来源和垫付/退款情况；不猜科目或另记资金。")


@reads(PurchaseOrder.inventory_account_code_l3)
def resolve_original_purchase_accounts(db, account_id, order_id, *, as_of=None):
    """One authority for actual original purchase account and counterparty identity.

    Shared source identities may be consumed by precommit checks and the independent
    auditor; no expected or actual return amount is calculated here.
    """
    from services.general_ledger_identity import get_existing_ledger_id
    from policy.business_date import as_business_date
    order = db.query(PurchaseOrder).filter_by(account_id=account_id, id=order_id).one_or_none()
    ledger = get_existing_ledger_id(db, account_id)
    if order is None or ledger is None or order.inventory_account_code_l3 not in INVENTORY_ACCOUNT_CODES:
        raise _invalid("原采购归属或已确认存货用途不明")
    cutoff=as_business_date(as_of) if as_of is not None else None
    query=db.query(AccountMove).filter_by(ledger_id=ledger,source_type=EntityType.PURCHASE_ORDER.value,
                                         source_id=order.id,state=AccountMoveState.POSTED)
    if cutoff is not None:query=query.filter(AccountMove.date_l1<=cutoff)
    posted=query.all()
    originals=[m for m in posted if not m.is_reversal]
    ids={m.id for m in originals}
    if any(m.is_reversal and (m.reversed_entry_id is None or m.reversed_entry_id not in ids) for m in posted):
        raise _invalid("原采购反向凭证指向未知原凭证")
    if ids:
        reversals=db.query(AccountMove).filter(AccountMove.is_reversal==True,AccountMove.state=="posted",
                                             AccountMove.reversed_entry_id.in_(ids))
        if cutoff is not None:reversals=reversals.filter(AccountMove.date_l1<=cutoff)
        grouped=defaultdict(list)
        for reversal in reversals:
            if reversal.ledger_id!=ledger or reversal.date_l1 is None:
                raise _invalid("原凭证反向归属与期间无法核对")
            grouped[reversal.reversed_entry_id].append(reversal)
        if any(len(rows)!=1 for rows in grouped.values()):
            raise _invalid("原采购存在重复冲红凭证")
        originals=[m for m in originals if m.id not in grouped]
    if len(originals) != 1 or originals[0].move_type != EntityType.PURCHASE_ORDER.value:
        raise _invalid("原采购当前有效原凭证非唯一")
    move = originals[0]
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger).all()
    credits = [(line, account.code) for line, account in lines if line.credit_l2 > 0]
    if len(lines) != len(move.line_ids) or len(credits) != 1 or credits[0][1] not in (ACCOUNTS_PAYABLE, OTHER_PAYABLES):
        raise _invalid("原采购贷方付款责任存在歧义或缺少当前账本权威凭证")
    liability, liability_code = credits[0]
    expected_liability = OTHER_PAYABLES if order.payment_method == PaymentMethod.PRIVATE_ADVANCE else (
        ACCOUNTS_PAYABLE if order.payment_method == PaymentMethod.COMPANY else None)
    if expected_liability != liability_code:
        raise _invalid("原采购付款方式与已过账原贷方不一致")
    if liability_code == ACCOUNTS_PAYABLE:
        if liability.partner_type != "supplier" or liability.partner_id != (order.supplier_id or 0):
            raise _invalid("原采购供应商与原凭证往来归属冲突")
    elif liability.partner_type != "advancer":
        raise _invalid("原个人垫付责任归属冲突")
    source_debits = {account.code:line.debit_l2 for line, account in lines if line.debit_l2 > 0}
    if len(source_debits) != sum(line.debit_l2 > 0 for line, _ in lines):
        raise _invalid("原采购借方科目分组存在歧义")
    return liability_code, liability.partner_id, liability.partner_type, source_debits
