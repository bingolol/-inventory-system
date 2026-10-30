"""付款单与个人垫付明细的唯一关联入口。

- 新付款（payment_method=private_advance）在付款凭证之外生成一条垫付明细，
  明细不单独过账，避免 2241 重复挂账。
- 旧付款可通过补建入口挂接明细，但必须先核对原付款凭证确实贷记 2241。
"""
from datetime import date
from decimal import Decimal
from typing import Optional

import models
from enums import PERSONAL_ADVANCE_DEBIT_ACCOUNTS
from errors import BusinessError, ErrorCode
from finance_integration import get_or_create_ledger_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from utils import Q2, _d
from utils.sequencer import next_advance_no

LINKED_ENTITY_TYPE = "payment"
LINKED_EXPENSE_TYPE = "expense_direct"


def get_linked_expense_advance(db, account_id: int, expense_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_EXPENSE_TYPE,
        models.PersonalAdvance.settled_entity_id == expense_id,
    ).first()


def create_linked_expense_advance(db, account_id: int, expense, advancer_name: str, debit_account_code: str):
    if get_linked_expense_advance(db, account_id, expense.id):
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"费用 #{expense.id} 已关联个人垫付明细"})
    advance = models.PersonalAdvance(
        account_id=account_id, advance_no=next_advance_no(db, account_id),
        advancer_name=advancer_name.strip(), amount_l1=_d(expense.amount_l1).quantize(Q2),
        advance_date_l1=expense.expense_date_l1, debit_account_code=debit_account_code,
        settled_entity_type=LINKED_EXPENSE_TYPE, settled_entity_id=expense.id,
        description=f"由个人垫付费用 #{expense.id} 生成", image_url="",
        repayment_status="unpaid", paid_amount_l4=Decimal("0"), is_reversed=False,
    )
    db.add(advance)
    db.flush()
    return advance


def get_linked_advance(db, account_id: int, payment_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_ENTITY_TYPE,
        models.PersonalAdvance.settled_entity_id == payment_id,
    ).first()


def linked_advances_by_payment_ids(db, account_id: int, payment_ids: list[int]) -> dict:
    if not payment_ids:
        return {}
    rows = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_ENTITY_TYPE,
        models.PersonalAdvance.settled_entity_id.in_(payment_ids),
    ).all()
    return {row.settled_entity_id: row for row in rows}


def create_linked_advance(db, account_id: int, payment, *, advancer_name: str,
                          debit_account_code: str, description: str = ""):
    existing = get_linked_advance(db, account_id, payment.id)
    if existing:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 已有垫付明细 #{existing.id}（{existing.advance_no}），不能重复建单",
                  "payment_id": payment.id, "advance_id": existing.id},
            ai_instruction="STOP_RETRYING. 该付款已关联垫付明细，请直接偿还或冲红原记录。",
        )
    name = (advancer_name or "").strip()
    if not name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款必须明确填写实际垫付人姓名"},
            ai_instruction="STOP_RETRYING. 请由用户提供实际垫付人，不得使用默认姓名。",
        )
    advance = models.PersonalAdvance(
        account_id=account_id,
        advance_no=next_advance_no(db, account_id),
        advancer_name=name[:100],
        amount_l1=_d(payment.amount_l1).quantize(Q2),
        advance_date_l1=payment.payment_date_l1,
        debit_account_code=debit_account_code,
        settled_entity_type=LINKED_ENTITY_TYPE,
        settled_entity_id=payment.id,
        description=(description or f"由付款单 #{payment.id} 生成")[:500],
        image_url="",
        repayment_status="unpaid",
        paid_amount_l4=Decimal("0"),
        is_reversed=False,
    )
    db.add(advance)
    db.flush()
    return advance


def _payment_journal_rows(db, account_id: int, payment_id: int):
    ledger_id = get_or_create_ledger_id(db, account_id)
    move = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == "payment",
        AccountMove.source_id == payment_id,
        AccountMove.is_reversal == False,
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.desc()).first()
    if not move:
        return None
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return [
        (account.code, _d(line.debit_l2), _d(line.credit_l2))
        for line, account in rows
    ]


def _advance_debit_code(rows) -> Optional[str]:
    debit_codes = [code for code, debit, _ in rows if debit > 0]
    for code in debit_codes:
        if code in PERSONAL_ADVANCE_DEBIT_ACCOUNTS:
            return code
    return debit_codes[0] if debit_codes else None


def link_existing_payment(db, account_id: int, payment, *, advancer_name: str,
                          amount: Decimal, advance_date: date,
                          description: str = ""):
    if payment.payment_method != "private_advance":
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 不是个人垫付付款，不能补建垫付明细"},
        )
    if payment.bank_account_id is not None or payment.bank_transaction_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 仍带公司银行账户/流水，不属于个人垫付，不能补建垫付明细"},
            ai_instruction="STOP_RETRYING. 请先核对并更正该付款的银行流水。",
        )
    if _d(payment.amount_l1).quantize(Q2) != _d(amount).quantize(Q2):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"补建金额 {amount} 与付款金额 {payment.amount_l1} 不一致"},
        )
    if payment.payment_date_l1.date() != advance_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"补建日期 {advance_date} 与付款日期 {payment.payment_date_l1.date()} 不一致"},
        )
    if _d(payment.amount_l1) <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 不是有效正向付款，不能补建垫付明细"},
        )
    existing_reversal = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.amount_l1 < 0,
        models.Payment.description == f"冲销付款 #{payment.id}",
    ).first()
    if existing_reversal:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 已冲红，不能补建垫付明细"},
        )
    rows = _payment_journal_rows(db, account_id, payment.id)
    if not rows:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未找到付款单 #{payment.id} 的已过账凭证，不能补建垫付明细"},
        )
    credit_2241 = sum((credit for code, _, credit in rows if code.startswith("2241")), Decimal("0"))
    credit_cash = sum((credit for code, _, credit in rows if code.startswith(("1001", "1002"))), Decimal("0"))
    if credit_2241.quantize(Q2) != _d(payment.amount_l1).quantize(Q2) or credit_cash != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 的凭证未按个人垫付贷记 2241（2241 贷方 {credit_2241}，现金/银行贷方 {credit_cash}），不能补建；请先冲红并按正确方式重记",
                  "payment_id": payment.id},
            ai_instruction="STOP_RETRYING. 旧错误扣款必须先冲红，不能用垫付明细掩盖银行错账。",
        )
    debit_code = _advance_debit_code(rows)
    if not debit_code:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 的凭证没有可识别的借方科目，不能补建垫付明细"},
        )
    return create_linked_advance(
        db, account_id, payment,
        advancer_name=advancer_name, debit_account_code=debit_code,
        description=description or f"由付款单 #{payment.id} 补建垫付明细",
    )
