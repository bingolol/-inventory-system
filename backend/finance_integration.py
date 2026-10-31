"""财务引擎集成层 — 带防御性检查的 JournalEngine 封装

所有业务入口通过此模块调用会计引擎，而不是直接调用 JournalEngine。
"""
from decimal import Decimal
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from crud.base import get_account
from accounting_engine import AccountingError
from account_codes import (
    CHART_OF_ACCOUNTS,  # 科目代码唯一真相源；转出保持旧引用可用
    SELLING_EXPENSES, ADMINISTRATIVE_EXPENSES, FINANCIAL_EXPENSES,
    TAXES_AND_SURCHARGES_EXPENSE, INCOME_TAX_EXPENSE,
)
from models_finance import (
    Ledger, LedgerAccount, LedgerAccountBalance, AccountMove,
)
from engine_journal import JournalEngine
from errors import BusinessError, ErrorCode
from utils import Q2
from lineage import writes, reads, TIER_L1, TIER_L2, TIER_L3
from rules import enforce_rules


EXPENSE_ACCOUNT_CODE_MAP = {
    "销售费用": SELLING_EXPENSES,
    "管理费用": ADMINISTRATIVE_EXPENSES,
    "财务费用": FINANCIAL_EXPENSES,
    "税金及附加": TAXES_AND_SURCHARGES_EXPENSE,
    "所得税": INCOME_TAX_EXPENSE,
}


@reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
@writes("Ledger.taxpayer_type_l3", tier=TIER_L3, source="policy")
def get_or_create_ledger_id(db: Session, account_id: int) -> int:
    """获取 account_id 对应的 ledger_id，不存在则自动创建"""
    account = get_account(db, account_id)
    if not account:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"账本不存在: account_id={account_id}"},
        )
    ledger = db.query(Ledger).filter(Ledger.code == account.code).first()
    if not ledger:
        if not account.type:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "账本类型(account.type)未配置"})
        if not account.taxpayer_type_l3:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "纳税人类型(account.taxpayer_type_l3)未配置"})
        ledger = Ledger(
            name=account.name,
            type=account.type,
            code=account.code,
            taxpayer_type_l3=account.taxpayer_type_l3,
        )
        db.add(ledger)
        db.flush()
        for code, name, atype in CHART_OF_ACCOUNTS:
            la = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
            db.add(la)
            db.flush()
            db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0, debit_total_l4=0, credit_total_l4=0))
    else:
        # 如果 ledger 已存在但缺少 LedgerAccount，自动补齐（科目表扩展后同步）
        existing_codes = {la.code for la in db.query(LedgerAccount.code).filter(LedgerAccount.ledger_id == ledger.id)}
        for code, name, atype in CHART_OF_ACCOUNTS:
            if code not in existing_codes:
                la = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
                db.add(la)
                db.flush()
                db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0, debit_total_l4=0, credit_total_l4=0))
    return ledger.id


get_ledger_id = get_or_create_ledger_id  # 向下兼容


def get_existing_ledger_id(db: Session, account_id: int) -> Optional[int]:
    """只读获取 ledger_id；账簿尚未初始化时返回 None。

    GET 接口不能落库：调用 get_or_create_ledger_id 会在读取时建账，
    被 SecureSession 写入守卫拦成 403。
    """
    account = get_account(db, account_id)
    if not account:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"账本不存在: account_id={account_id}"},
        )
    row = db.query(Ledger.id).filter(Ledger.code == account.code).first()
    return row[0] if row else None


@writes("AccountMove.date_l1", tier=TIER_L1, source="external")
@writes("AccountMove.amount_total_l2", tier=TIER_L2, source="engine")
@writes("AccountMoveLine.debit_l2", tier=TIER_L2, source="engine")
@writes("AccountMoveLine.credit_l2", tier=TIER_L2, source="engine")
@writes("AccountMoveLine.amount_residual_l2", tier=TIER_L2, source="engine")
def post_journal(
    db: Session,
    account_id: int,
    move_type: str,
    source: dict,
    force: bool = False,
) -> AccountMove:
    """过账（带重复过账防御）

    若相同 source_model + source_id 且非冲红的凭证已存在，直接返回旧凭证。
    force=True 时跳过此防御，用于冲红后重建凭证（如订单明细更新、状态恢复）。
    会计错误转为 BusinessError 保证事务回滚。
    """
    sm = source.get("source_model")
    si = source.get("source_id")
    if sm and si is not None and not force:
        ledger_id = get_or_create_ledger_id(db, account_id)
        existing = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_model == sm,
            AccountMove.source_id == si,
            AccountMove.is_reversal == False,
        ).first()
        if existing:
            return existing

    ledger_id = get_or_create_ledger_id(db, account_id)
    try:
        engine = JournalEngine(db)
        return engine.post(ledger_id, move_type, source)
    except AccountingError as e:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            
            data={**{"accounting_code": e.code}, "details": e.message},
        )


def reverse_journal(
    db: Session,
    account_id: int,
    source_model: str,
    source_id: int,
    reversal_date: Optional[date] = None,
    force: bool = False,
) -> Optional[AccountMove]:
    """冲红原凭证（带幂等防御）

    查找相同 source_model + source_id 的原凭证，借贷互换生成冲红凭证。
    已冲红过 → 返回 None；无原凭证 → 返回 None。

    force=True 时允许冲红重建后的最新正向凭证；若最近一条仍是冲红凭证，
    说明没有新的正向凭证可冲，返回 None，避免重复冲红同一张原凭证。
    """
    ledger_id = get_or_create_ledger_id(db, account_id)
    existing_reversal = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == source_model,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == True,
    ).order_by(AccountMove.id.desc()).first()
    if existing_reversal and not force:
        return None

    orig_query = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == source_model,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,
    )
    if force:
        original = orig_query.order_by(AccountMove.id.desc()).first()
        if original is not None and existing_reversal is not None \
                and existing_reversal.id > original.id:
            return None
    else:
        original = orig_query.first()
    if not original:
        return None

    # 先撤销原凭证参与的核销：冲红后由新分录重新对冲，
    # 收款退款才能把原发票恢复为未结，而不是留下孤立贷方行。
    from engine_receivable import ReceivableEngine
    ReceivableEngine(db).unreconcile_move(original.ledger_id, original.id)

    engine = JournalEngine(db)

    # D-8 / BR-21: 默认用原凭证日期作为冲红日期，与 InventoryEngine.reverse 的 StockMove
    # 反向流水 move_date（也是从原单据取业务日期）保持一致。否则 BS 报表按 cutoff
    # 过滤时，StockMove 反向流水会进表但 AccountMove 反向凭证不会进表，
    # 造成"库存值包含冲回、利润不含冲回"的资产与权益错配（典型 diff=40000 不平）。
    source = {
        "original_move_id": original.id,
        "date": reversal_date or original.date_l1,
        "source_model": source_model,
        "source_id": source_id,
        "is_reversal": True,
        "reversed_entry_id": original.id,
        "move_name": f"冲红-{original.name}",
    }
    # 通过 JournalEngine.post 统一 seam 生成冲红凭证，
    # 使 @writes 声明覆盖全部凭证路径，并复用 post 内部的 AS-01 校验与余额更新。
    move = engine.post(original.ledger_id, "reverse_entry", source)
    enforce_rules(db, ["AS-15"], {"move_id": move.id})
    return move


def reverse_fixed_asset_purchase_journal(
    db: Session,
    account_id: int,
    asset_id: int,
    force: bool = False,
) -> Optional[AccountMove]:
    """冲红固定资产采购凭证：直接路由（fixed_asset）与采购路径
    （fixed_asset_purchase）两种来源并存，逐一尝试；都无则返回 None。
    """
    from operation_result import EntityType
    for source_model in (EntityType.FIXED_ASSET_PURCHASE.value, EntityType.FIXED_ASSET.value):
        move = reverse_journal(db, account_id, source_model, asset_id, force=force)
        if move is not None:
            return move
    return None


def post_bank_fee_journal(
    db: Session,
    account_id: int,
    amount: Decimal,
    direction: str,
    transaction_date: str,
    source_model: str,
    source_id: int,
) -> AccountMove:
    """银行手续费/利息过账 seam

    构建 bank_fee_entry 所需 dict 并调用 post_journal。
    被 CreateBankEntryHandler 和 BankReconcileEngine.generate_entries 共享。
    """
    return post_journal(db, account_id, "bank_fee_entry", {
        "amount": amount,
        "direction": direction,
        "date": transaction_date,
        "source_model": source_model,
        "source_id": source_id,
    })
