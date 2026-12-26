"""凭证冲红正式接口 — 已过账原凭证的更正入口。

走 commands.finance_commands.ReverseJournal（确认闸 + 审计日志），保留原凭证、
生成冲红凭证并写入操作审计；命令层按原凭证日期检查月结闸门，已结账月份不直接回写，
不自动改日期、不自动添加平账分录。
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands import dispatch
from commands.finance_commands import ReverseJournal
from database import get_db
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from services.accounting_periods import get_ledger

router = APIRouter()


@router.post("/journal/moves/{move_id}/reverse")
def reverse_journal_move(
    move_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """冲红一张已过账的原凭证（保留原凭证与冲红凭证，写审计）。

    只接受当前账本总账下的已过账、非冲红且未被冲红的有效原凭证：
    - 不存在或不属于当前账本 → 404 JOURNAL_MOVE_NOT_FOUND；
    - 冲红凭证/未过账/非当前有效原凭证 → 422 VALIDATION_ERROR；
    - 已冲红 → 409 REVERSAL_ALREADY_DONE；
    - 已结账月份 → 命令层月结闸门 409 PERIOD_CLOSED（不自动改日期）。
    """
    ledger = get_ledger(db, account_id)
    move = db.query(AccountMove).filter(AccountMove.id == move_id).first()
    if ledger is None or move is None or move.ledger_id != ledger.id:
        raise BusinessError(
            code=ErrorCode.JOURNAL_MOVE_NOT_FOUND, data={"move_id": move_id})
    if move.is_reversal:
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details": (
                f"凭证 #{move_id} 是冲红凭证，冲红凭证不能再冲红；"
                "请冲红原凭证或按原单正式流程处理"
            )},
        )
    if move.state != "posted":
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details": f"凭证 #{move_id} 当前状态为 {move.state}，未过账凭证不能冲红"},
        )
    existing = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.is_reversal == True,
        AccountMove.reversed_entry_id == move.id,
    ).first()
    if existing is not None:
        raise BusinessError(
            code=ErrorCode.REVERSAL_ALREADY_DONE,
            data={"entity_label": "凭证", "entity_id": move.id},
        )
    latest_original = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == move.source_type,
        AccountMove.source_id == move.source_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    if latest_original is None or latest_original.id != move.id:
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details": (
                f"凭证 #{move_id} 不是来源 {move.source_type}#{move.source_id} "
                "当前有效的原凭证；请核对凭证链后处理"
            )},
        )
    prior_reversal = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == move.source_type,
        AccountMove.source_id == move.source_id,
        AccountMove.is_reversal == True,
    ).first()
    source_type = move.source_type
    source_id = move.source_id

    result = dispatch(ReverseJournal(
        account_id=account_id,
        operator=operator,
        source_type=source_type,
        source_id=source_id,
        force=prior_reversal is not None,
    ), db)
    reversal_move_id = result.get("reversal_move_id")
    if reversal_move_id is None:
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details": "未生成冲红凭证：原凭证可能已冲红或不可冲红，请核对凭证链"},
        )
    return {
        "status": "reversed",
        "original_move_id": move_id,
        "reversal_move_id": reversal_move_id,
        "source_type": source_type,
        "source_id": source_id,
        "message": "凭证已冲红：原凭证保留，冲红凭证已生成并写入审计日志",
    }
