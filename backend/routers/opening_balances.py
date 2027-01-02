from decimal import Decimal
from fastapi import APIRouter, Depends
from fastapi.encoders import jsonable_encoder
from schemas.action_receipts import (
    OpeningBalanceReadOut, OpeningBankBindingOut, OpeningBalanceCreatedOut, OpeningBalancePreviewOut,
)
from sqlalchemy.orm import Session
from database import get_db
import models
from models_finance import AccountMove
from services.finance_reads import existing_ledger_id
from account_dep import get_account_id, get_operator
import schemas, crud
from commands.base import dispatch_safe
from commands.finance_commands import CreateOpeningBalance, BindOpeningBankAllocations
from errors import BusinessError, ErrorCode
from lineage import reads
from operation_result import OperationResult, EntityType, OperationType

router = APIRouter()


def _journal_move_ids(db: Session, account_id: int, opening_ids) -> dict:
    """期初记录 → 原期初凭证 id（已过账、非冲红）。查不到的不出现，不编造链接。"""
    ids = [opening_id for opening_id in opening_ids if opening_id]
    if not ids:
        return {}
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        return {}
    rows = db.query(AccountMove.source_id, AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.OPENING_BALANCE.value,
        AccountMove.source_id.in_(ids),
        AccountMove.state == "posted",
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.asc()).all()
    mapping = {}
    for source_id, move_id in rows:
        mapping.setdefault(source_id, move_id)
    return mapping


@reads(models.BankAccount.balance_l4)
def _build_ob_out(db, opening_balance, journal_move_id=None):
    """保留原始期初和唯一真实银行分配，旧未知不从余额反推。"""
    from services.opening_bank_allocations import (
        read_allocations, validate_binding_source, require_zero_unallocated_banks, PENDING,
    )
    can_bind = False
    reason = "not_pending"
    evidence_status = "known" if opening_balance.bank_allocation_status is not None else "unknown"
    try:
        bank_items = [
            {"allocation_id": row.id, "bank_account_id": row.bank_account_id, "amount": str(row.amount_l1)}
            for row in read_allocations(db, opening_balance)
        ]
    except BusinessError:
        bank_items = []
        evidence_status = "conflict"
        reason = "allocation_evidence_conflict"
    if evidence_status == "unknown":
        reason = "historical_source_unknown"
    elif evidence_status == "known" and opening_balance.bank_allocation_status == PENDING:
        try:
            validate_binding_source(db, opening_balance.account_id, opening_balance.id)
            banks = db.query(models.BankAccount).filter_by(account_id=opening_balance.account_id).all()
            if banks:
                require_zero_unallocated_banks([(bank.id, bank.balance_l4) for bank in banks])
                can_bind, reason = True, None
            else:
                reason = "bank_account_required"
        except BusinessError as error:
            reason = error.code.value
    return {
        "id": opening_balance.id,
        "account_id": opening_balance.account_id,
        "date": opening_balance.date_l1.isoformat() if opening_balance.date_l1 else None,
        "cash_balance": opening_balance.cash_balance_l1,
        "bank_balance": opening_balance.bank_balance_l1,
        "bank_allocation_status": opening_balance.bank_allocation_status,
        "bank_allocation_evidence_status": evidence_status,
        "bank_items": bank_items,
        "can_bind": can_bind,
        "bind_reason_code": reason,
        "accounts_receivable": opening_balance.accounts_receivable_l1,
        "inventory_value": opening_balance.inventory_value_l1,
        "fixed_assets_original": opening_balance.fixed_assets_original_l1,
        "accumulated_depreciation": opening_balance.accumulated_depreciation_l1,
        "intangible_assets_original": opening_balance.intangible_assets_original_l1,
        "accumulated_amortization": opening_balance.accumulated_amortization_l1,
        "accounts_payable": opening_balance.accounts_payable_l1,
        "tax_payable": opening_balance.tax_payable_l1,
        "long_term_borrowings": opening_balance.long_term_borrowings_l1,
        "paid_in_capital": opening_balance.paid_in_capital_l1,
        "retained_earnings": opening_balance.retained_earnings_l1,
        "journal_move_id": journal_move_id,
        "created_at": opening_balance.created_at.isoformat() if opening_balance.created_at else None,
        "updated_at": opening_balance.updated_at.isoformat() if opening_balance.updated_at else None
    }


@router.post("/preview", response_model=OpeningBalancePreviewOut, response_model_exclude_unset=True)
def preview_opening_balance(data: schemas.OpeningBalancePreviewRequest, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """期初更正前后影响预览（只读）：不落库、不写日志；判断与 POST 提交共用同一入口。"""
    from commands.opening_balance_commands import preview_opening_command
    cmd = CreateOpeningBalance(
        account_id=account_id,
        operator=operator,
        date=data.date,
        cash_balance=data.cash_balance,
        bank_balance=data.bank_balance,
        accounts_receivable=data.accounts_receivable,
        inventory_value=data.inventory_value,
        fixed_assets_original=data.fixed_assets_original,
        accumulated_depreciation=data.accumulated_depreciation,
        intangible_assets_original=data.intangible_assets_original,
        accumulated_amortization=data.accumulated_amortization,
        accounts_payable=data.accounts_payable,
        tax_payable=data.tax_payable,
        long_term_borrowings=data.long_term_borrowings,
        paid_in_capital=data.paid_in_capital,
        retained_earnings=data.retained_earnings,
        force=False,
        items=data.items,
        bank_items=data.bank_items,
    )
    return preview_opening_command(db, account_id, cmd)


@router.post("", response_model=OpeningBalanceCreatedOut)
def create_opening_balance(data: schemas.OpeningBalanceCreate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """创建期初余额"""
    # M15: 防止全部字段为 0 的静默空期初（通常意味着前端漏传）
    numeric_fields = [
        data.cash_balance, data.bank_balance, data.accounts_receivable,
        data.inventory_value, data.fixed_assets_original, data.accumulated_depreciation,
        data.intangible_assets_original, data.accumulated_amortization,
        data.accounts_payable, data.tax_payable, data.long_term_borrowings,
        data.paid_in_capital, data.retained_earnings,
    ]
    if all(f == Decimal('0') for f in numeric_fields):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "期初余额全部为 0，本次未登记。若新账确实从零开始，跳过期初，直接记第一笔实际业务。"},
            ai_instruction="STOP_RETRYING. 若遗漏余额，请核实后再填。已确认新账全零就跳过，别重复询问或虚填非零金额。",
        )
    cmd = CreateOpeningBalance(
        account_id=account_id,
        operator=operator,
        date=data.date,
        cash_balance=data.cash_balance,
        bank_balance=data.bank_balance,
        accounts_receivable=data.accounts_receivable,
        inventory_value=data.inventory_value,
        fixed_assets_original=data.fixed_assets_original,
        accumulated_depreciation=data.accumulated_depreciation,
        intangible_assets_original=data.intangible_assets_original,
        accumulated_amortization=data.accumulated_amortization,
        accounts_payable=data.accounts_payable,
        tax_payable=data.tax_payable,
        long_term_borrowings=data.long_term_borrowings,
        paid_in_capital=data.paid_in_capital,
        retained_earnings=data.retained_earnings,
        force=data.force,
        expected_current_ids=data.expected_current_ids,
        expected_preview_fingerprint=data.expected_preview_fingerprint,
        items=data.items,
        bank_items=data.bank_items,
    )
    opening_balance = dispatch_safe(cmd, db, "创建期初余额失败，请检查输入数据")
    db.refresh(opening_balance)
    move_ids = _journal_move_ids(db, account_id, [opening_balance.id])

    # 返回 OperationResult 格式；精确现存事实回读不声称历史确认身份。
    readback = getattr(opening_balance, "_opening_existing_fact_readback", False) is True
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.OPENING_BALANCE,
        entity_id=opening_balance.id,
        summary=("已核对现有同事实期初，未重复登记" if readback else f"期初余额创建成功，日期 {opening_balance.date_l1}"),
        ai_hint=("仅返回现存事实，不代表验证了历史确认身份" if readback else "期初余额已创建。可以开始录入业务数据。"),
        data={**_build_ob_out(db, opening_balance, move_ids.get(opening_balance.id)),
              "existing_fact_readback": readback},
    changes={}, success=True)
    return result.to_dict()


@router.get("")
def list_opening_balances(account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    """获取所有期初余额"""
    balances = crud.list_opening_balances(db, account_id)
    move_ids = _journal_move_ids(db, account_id, [balance.id for balance in balances])
    return [_build_ob_out(db, balance, move_ids.get(balance.id)) for balance in balances]


@router.get("/latest")
def get_latest_opening_balance(date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    """获取最新的期初余额（指定日期之前最新的）"""
    opening_balance = crud.get_latest_opening_balance(db, account_id, date)
    if not opening_balance:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "期初余额", "order_id": 0})
    move_ids = _journal_move_ids(db, account_id, [opening_balance.id])
    return _build_ob_out(db, opening_balance, move_ids.get(opening_balance.id))


@router.get("/{opening_balance_id}", response_model=OpeningBalanceReadOut)
def get_opening_balance(opening_balance_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    """获取指定期初余额"""
    opening_balance = crud.get_opening_balance(db, account_id, opening_balance_id)
    move_ids = _journal_move_ids(db, account_id, [opening_balance.id])
    return jsonable_encoder(_build_ob_out(db, opening_balance, move_ids.get(opening_balance.id)))


@router.post("/{opening_balance_id}/bind-banks", response_model=OpeningBankBindingOut)
def bind_opening_bank_allocations(
    opening_balance_id: int,
    data: schemas.OpeningBankBindRequest,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    return dispatch_safe(BindOpeningBankAllocations(
        account_id=account_id, operator=operator, opening_id=opening_balance_id,
        bank_items=data.bank_items,
    ), db, "绑定期初银行分配失败")


@router.put("/{opening_balance_id}")
def update_opening_balance(opening_balance_id: int, data: schemas.OpeningBalanceUpdate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """期初余额不允许直接修改：更正走 POST /api/opening-balances 新建期初。

    本路由平时被只读中间件拦下（READONLY_DATA 403），函数体不执行；
    这条引导性 raise 是中间件被绕过时的兜底，不静默改账。
    """
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": "期初余额不支持直接修改，请使用 POST /api/opening-balances 创建新期初"},
        ai_instruction="STOP_RETRYING. 期初余额已锁定，请使用新建期初接口。",
    )


@router.delete("/{opening_balance_id}")
def delete_opening_balance(opening_balance_id: int, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    """期初余额不允许物理删除：更正走 POST /api/opening-balances 新建期初。

    本路由平时被只读中间件拦下（READONLY_DATA 403），函数体不执行；
    这条引导性 raise 是中间件被绕过时的兜底，不静默删账。
    """
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": "期初余额不支持物理删除，请使用 POST /api/opening-balances 创建新期初"},
        ai_instruction="STOP_RETRYING. 期初余额已锁定，请使用新建期初接口。",
    )