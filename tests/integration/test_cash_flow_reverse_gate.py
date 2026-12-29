"""现金流冲红的闸门布局：记录级的入口闸只在命令层；凭证公共入口只按分录是否碰库存现金兜底。

命令层的入口闸（HTTP 与 MCP）由 test_router_write_primitive_271、test_error_standards_r2a、
test_mcp_ledger_and_flows 三处钉住；本文件钉凭证公共入口这一侧的边界。
"""
from datetime import date, datetime
from decimal import Decimal

import models
import pytest
from account_codes import ADMINISTRATIVE_EXPENSES, CASH_ON_HAND
from enums import FlowCategory
from engine_receivable import ReceivableEngine
from errors import BusinessError, ErrorCode
from finance_integration import get_or_create_ledger_id, reverse_journal
from helpers import get_account_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


def _cash_flow(db, *, description):
    tx = models.CashFlowTransaction(
        account_id=get_account_id(), type="outflow", amount_l1=Decimal("100.00"),
        flow_category_l2=FlowCategory.OPERATING, is_reversed=False,
        transaction_date_l1=datetime(2026, 6, 1), description=description,
    )
    db.add(tx)
    db.flush()
    db.commit()
    return tx


def _legacy_cash_voucher(db, tx):
    """插库布景：手工现金入口关闭后造不出带正向凭证的现金流，历史数据直接插入。

    分录为借库存现金、贷管理费用，与入口关闭前的现金付款凭证同形。
    """
    ledger_id = get_or_create_ledger_id(db, tx.account_id)

    def account(code):
        return db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code=code).one()

    move = AccountMove(ledger_id=ledger_id, name=f"虚构历史现金凭证#{tx.id}",
                       move_type=EntityType.CASH_FLOW.value, date_l1=date(2026, 6, 1),
                       state="draft", source_type=EntityType.CASH_FLOW.value,
                       source_id=tx.id)
    db.add(move)
    db.flush()
    for code, debit, credit in ((CASH_ON_HAND, Decimal("100.00"), Decimal("0")),
                                (ADMINISTRATIVE_EXPENSES, Decimal("0"), Decimal("100.00"))):
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=account(code).id,
                               debit_l2=debit, credit_l2=credit,
                               amount_residual_l2=debit or credit))
    db.flush()
    move.state = "posted"
    db.commit()
    return move


def test_legacy_cash_voucher_reverse_rejected_before_any_write(db, monkeypatch):
    """原凭证含库存现金分录：凭证公共入口在撤销核销等任何写入之前拒绝。

    凭证引擎在过账时还有一道按分录兜底的闸，结论相同；所以这里钉的是「没走到撤销核销」，
    只看抛错会分不清是哪一道拦的。
    """
    tx = _cash_flow(db, description="虚构：历史现金付款")
    move = _legacy_cash_voucher(db, tx)
    moves_before = db.query(AccountMove).count()
    unreconciled = []
    real_unreconcile = ReceivableEngine.unreconcile_move

    def spy(self, ledger_id, move_id):
        unreconciled.append(move_id)
        return real_unreconcile(self, ledger_id, move_id)

    monkeypatch.setattr(ReceivableEngine, "unreconcile_move", spy)

    with pytest.raises(BusinessError) as rejected:
        reverse_journal(db, tx.account_id, EntityType.CASH_FLOW.value, tx.id)

    assert rejected.value.code == ErrorCode.VALIDATION_ERROR
    assert "冲红未开放" in rejected.value.data["details"]
    assert unreconciled == [], "拒绝必须发生在撤销核销之前"
    assert db.query(AccountMove).count() == moves_before
    db.expire_all()
    assert db.get(models.CashFlowTransaction, tx.id).is_reversed is False


def test_voucherless_cash_flow_is_left_to_the_command_gate(db):
    """没有正向凭证的现金流：凭证公共入口无事可做，不报错也不动记录。

    「冲红未开放」对这类记录只由命令层入口闸把关。
    """
    tx = _cash_flow(db, description="虚构：无凭证现金流水")

    assert reverse_journal(db, tx.account_id, EntityType.CASH_FLOW.value, tx.id) is None

    db.expire_all()
    assert db.get(models.CashFlowTransaction, tx.id).is_reversed is False
