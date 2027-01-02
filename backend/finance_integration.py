"""财务引擎集成层 — 带防御性检查的 JournalEngine 封装

所有业务入口通过此模块调用会计引擎，而不是直接调用 JournalEngine。
"""
from services.general_ledger_identity import require_complete_ledger_id
from services.voucher_derivation import find_reversible_original_move
from decimal import Decimal
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from crud.base import get_account
from accounting_engine import AccountingError
from account_codes import (
    CHART_OF_ACCOUNTS,  # 科目代码唯一真相源；转出保持旧引用可用
    ACCOUNTS_PAYABLE, CASH_ON_HAND, OTHER_PAYABLES, PAYROLL_PAYABLE,
    SELLING_EXPENSES, ADMINISTRATIVE_EXPENSES, FINANCIAL_EXPENSES,
    TAXES_AND_SURCHARGES_EXPENSE, INCOME_TAX_EXPENSE,
)
from enums import PaymentMethod
from operation_result import EntityType
from models import Account
from models_finance import (
    Ledger, LedgerAccount, LedgerAccountBalance, AccountMove, AccountMoveLine,
)
from engine_journal import JournalEngine
from errors import BusinessError, ErrorCode
from lineage import writes, reads
from rules import enforce_rules
from services.general_ledger_identity import (
    _bound_general_ledger, get_existing_ledger as get_existing_ledger,
    get_existing_ledger_id as get_existing_ledger_id,
)


EXPENSE_ACCOUNT_CODE_MAP = {
    "销售费用": SELLING_EXPENSES,
    "管理费用": ADMINISTRATIVE_EXPENSES,
    "财务费用": FINANCIAL_EXPENSES,
    "税金及附加": TAXES_AND_SURCHARGES_EXPENSE,
    "所得税": INCOME_TAX_EXPENSE,
}


# 付款类型词汇与借方科目映射（过账引擎与 MCP 会计提示共用同一判定，禁止两处各抄一份）。
# purchase/salary/tax 是付款业务自己的词汇，不在实体类型真相源里；expense 沿用实体键。
# 落点暂在本模块：enums.py 一出现 "expense" 字面量就撞 G-32（见 #148 收口报告），
# 待护栏口径定了再整体上收 backend/enums.py。
PAYMENT_TYPE_PURCHASE = "purchase"
PAYMENT_TYPE_SALARY = "salary"
PAYMENT_TYPE_TAX = "tax"
PAYMENT_TYPE_VALUES = (EntityType.EXPENSE.value, PAYMENT_TYPE_PURCHASE,
                       PAYMENT_TYPE_SALARY, PAYMENT_TYPE_TAX)

PAYMENT_TYPE_DEBIT_ACCOUNT_MAP = {
    EntityType.EXPENSE.value: ACCOUNTS_PAYABLE,
    PAYMENT_TYPE_PURCHASE: ACCOUNTS_PAYABLE,
    PAYMENT_TYPE_SALARY: PAYROLL_PAYABLE,
}
PAYMENT_DEBIT_ACCOUNT_DEFAULT = ACCOUNTS_PAYABLE


def resolve_payment_debit_account(payment_type: str, *, has_allocations: bool = False,
                                  expense=None, purchase_order=None):
    """付款借方科目。

    缴税（tax）的借方按申报快照派生应交税费明细行，本函数返回 None；一笔付款分摊到
    多张费用时逐张挂 2202 应付；费用/采购单若已记个人垫付，付款清的是 2241 其他应付款。
    """
    if has_allocations:
        return ACCOUNTS_PAYABLE
    if payment_type == PAYMENT_TYPE_TAX:
        return None
    related = expense if payment_type == EntityType.EXPENSE.value else (
        purchase_order if payment_type == PAYMENT_TYPE_PURCHASE else None)
    if related is not None and related.payment_method == PaymentMethod.PRIVATE_ADVANCE:
        return OTHER_PAYABLES
    return PAYMENT_TYPE_DEBIT_ACCOUNT_MAP.get(payment_type, PAYMENT_DEBIT_ACCOUNT_DEFAULT)






@reads(Account.taxpayer_type_l3)
@writes(Ledger.taxpayer_type_l3)
def _initialize_empty_ledger_chart(db: Session, account: Account) -> int:
    """Canonical empty chart writer, only reached by an explicit authorized initializer."""
    if not account.type or not account.taxpayer_type_l3:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "账本类型和纳税人身份必须明确"})
    ledger = _bound_general_ledger(db, account)
    if ledger is None:
        ledger = Ledger(name=account.name, type=account.type, code=account.code,
                        account_uid=account.ledger_uid, taxpayer_type_l3=account.taxpayer_type_l3)
        db.add(ledger)
        db.flush()
    existing_codes = {la.code for la in db.query(LedgerAccount.code).filter(LedgerAccount.ledger_id == ledger.id)}
    for code, name, atype in CHART_OF_ACCOUNTS:
        if code not in existing_codes:
            la = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
            db.add(la)
            db.flush()
            db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0, debit_total_l4=0, credit_total_l4=0))
    return ledger.id


def initialize_new_ledger(db: Session, account_id: int) -> int:
    """New-account command has real workspace authority and an actual effect frame."""
    from domain.workspace_scope import WorkspaceScope
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    from ledger_authority import require_authorized_workspace
    frame = db.info.get(IMPACT_FRAME_KEY)
    require_authorized_workspace(db, write=True, admin_only=True)
    if frame is None or frame.plan.command_name != "CreateAccount" or not isinstance(frame.plan.scope, WorkspaceScope):
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION, data={"details":"总账只能由明确新账套初始化命令建立"})
    account = get_account(db, account_id)
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND, data={"account_id":account_id})
    return _initialize_empty_ledger_chart(db, account)


def initialize_bootstrap_ledger(db: Session, account_id: int) -> int:
    """Unique first-run empty workspace bootstrap, before an administrator exists."""
    from models import User
    from uow import begin_immediate
    begin_immediate(db)
    rows = db.query(Account).all()
    if db.query(User.id).first() is not None or len(rows) != 1 or rows[0].id != account_id:
        raise BusinessError(code=ErrorCode.BOOTSTRAP_ALREADY_INITIALIZED)
    return _initialize_empty_ledger_chart(db, rows[0])


def get_or_create_ledger_id(db: Session, account_id: int) -> int:
    """Formal posting requires an existing complete GL; only controlled maintenance can initialize."""
    try:
        return require_complete_ledger_id(db, account_id)
    except BusinessError as error:
        if error.code != ErrorCode.LEDGER_NOT_INITIALIZED:
            raise
        from database import _maintenance_mode
        if not _maintenance_mode:
            raise
        account = get_account(db, account_id)
        return _initialize_empty_ledger_chart(db, account)



get_ledger_id = get_or_create_ledger_id  # 向下兼容




@writes(AccountMove.date_l1)
@writes(AccountMove.amount_total_l2)
@writes(AccountMoveLine.debit_l2)
@writes(AccountMoveLine.credit_l2)
@writes(AccountMoveLine.amount_residual_l2)
def post_journal(
    db: Session,
    account_id: int,
    move_type: str,
    source: dict,
    force: bool = False,
) -> AccountMove:
    """过账（带重复过账防御）

    若相同 source_model + source_id 且非冲红的凭证已存在，普通业务直接返回旧凭证；
    税申报/期间来源须核实明确版本或期间身份，不能把同属期的其他原券当成原次。
    force=True 时跳过此防御，用于冲红后重建凭证（如订单明细更新、状态恢复）。
    会计错误转为 BusinessError 保证事务回滚。
    """
    sm = source.get("source_model")
    si = source.get("source_id")
    if sm and si is not None and not force:
        ledger_id = get_or_create_ledger_id(db, account_id)
        originals = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == sm,
            AccountMove.source_id == si,
            AccountMove.is_reversal == False,
        )
        existing = originals.first()
        if existing:
            from services.period_voucher_source import PERIOD_POST_SOURCES
            from services.tax_voucher_source import TAX_VOUCHER_SOURCES
            protected = PERIOD_POST_SOURCES | TAX_VOUCHER_SOURCES.keys()
            if (sm in protected or move_type in protected or existing.move_type in protected
                    or any(value is not None for value in (
                        source.get("tax_declaration_id"), source.get("account_period_id"),
                        existing.tax_declaration_id, existing.account_period_id))):
                return _require_protected_journal_replay(db, ledger_id, move_type, source, originals)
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


def _require_protected_journal_replay(db, ledger_id, move_type, source, originals):
    """Validate original-source identity only; no new posting or tax recalculation."""
    from datetime import datetime
    from enums import AccountMoveState
    from services.period_voucher_source import require_period_voucher_source
    from services.tax_voucher_source import require_tax_voucher_source

    def invalid(details):
        return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": details})

    kind, identity = source.get("source_model"), source.get("source_id")
    declaration_id, period_id = source.get("tax_declaration_id"), source.get("account_period_id")
    day = source.get("date")
    if (kind != move_type or type(identity) is not int or identity <= 0
            or (declaration_id is None) == (period_id is None)
            or source.get("is_reversal", False) is not False
            or source.get("original_move_id") is not None or source.get("reversed_entry_id") is not None):
        raise invalid("税务/期间原次回执必须明确同一正向来源及唯一申报版本或会计期间")
    if isinstance(day, datetime):
        day = day.date()
    elif isinstance(day, str):
        try:
            day = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            raise invalid("税务/期间原次回执的实际日期未明确") from None
    if not isinstance(day, date):
        raise invalid("税务/期间原次回执的实际日期未明确")
    if declaration_id is not None:
        require_tax_voucher_source(db, ledger_id, kind, identity, declaration_id, day)
    else:
        require_period_voucher_source(db, ledger_id, kind, identity, period_id, day)

    # Several declaration versions share a period hash. A force-based
    # period reopen can also create multiple positive vouchers with the same
    # identity; without an exact original attempt it is unsafe to guess one.
    matches = originals.filter_by(
        tax_declaration_id=declaration_id, account_period_id=period_id,
    ).all()
    if (len(matches) != 1 or matches[0].move_type != kind
            or matches[0].state != AccountMoveState.POSTED
            or matches[0].date_l1 != day or matches[0].reversed_entry_id is not None):
        raise invalid("税务/期间原凭证的明确来源、日期或唯一已过账原件不一致，保持待核")
    return matches[0]




def reverse_journal(
    db: Session,
    account_id: int,
    source_type: str,
    source_id: int,
    reversal_date: Optional[date] = None,
    force: bool = False,
    *, tax_declaration_id: Optional[int] = None, exact_original_move_id: Optional[int] = None,
    account_period_id: Optional[int] = None,
) -> Optional[AccountMove]:
    """冲红原凭证（带幂等防御）

    查找相同 source_model + source_id 的原凭证，借贷互换生成冲红凭证。
    已冲红过 → 返回 None；无原凭证 → 返回 None。

    force=True 时允许冲红重建后的最新正向凭证；若最近一条仍是冲红凭证，
    说明没有新的正向凭证可冲，返回 None，避免重复冲红同一张原凭证。

    原凭证含库存现金分录时拒绝（手工现金写入未开放）。
    """
    ledger_id = get_or_create_ledger_id(db, account_id)
    original = find_reversible_original_move(
        db, ledger_id, source_type, source_id, force=force)
    if account_period_id is not None:
        from services.period_voucher_source import require_period_voucher_source,invalid
        if tax_declaration_id is not None or exact_original_move_id is None or original is None or original.id!=exact_original_move_id:
            raise invalid("反月结必须使用明确同一原券，不能按最近编号重试")
        require_period_voucher_source(db,ledger_id,source_type,source_id,account_period_id,
            reversal_date or original.date_l1,original_id=original.id)
    if not original:
        return None
    if original.account_period_id is not None and account_period_id is None and not (
            source_type==EntityType.VAT_TRANSFER_OUT.value and tax_declaration_id is not None and exact_original_move_id==original.id):
        raise BusinessError(code=ErrorCode.RULE_VIOLATION,data={"details":"明确会计期间原券仅能由正式反结/重算或明确VAT原版本正式订正冲正"})
    from services.tax_voucher_source import TAX_VOUCHER_SOURCES, require_tax_voucher_source, require_tax_original_ancestor
    if source_type in TAX_VOUCHER_SOURCES:
        if tax_declaration_id is None or exact_original_move_id != original.id:
            raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={"details": "税申报凭证须由明确更正版本与精确原凭证共同控制，不能通用冲红。"})
        revision = require_tax_voucher_source(db, ledger_id, source_type, source_id, tax_declaration_id, reversal_date or original.date_l1)
        require_tax_original_ancestor(db, revision, original)
    elif tax_declaration_id is not None or (exact_original_move_id is not None and account_period_id is None):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "税申报版本参数只适用于明确税种凭证。"})

    # 手工现金写入未开放：原凭证含库存现金分录时，在撤销核销等任何写入之前拒绝。
    # 现金流水记录级的新建/编辑/删除/冲红入口闸在命令层，本函数只按分录是否碰库存现金兜底
    cash_line = db.query(AccountMoveLine.id).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == ledger_id,
             LedgerAccount.code == CASH_ON_HAND).first()
    if cash_line is not None:
        from services.manual_cash_policy import require_manual_cash_writes_enabled
        require_manual_cash_writes_enabled()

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
        "source_model": source_type,
        "source_id": source_id,
        "is_reversal": True,
        "reversed_entry_id": original.id,
        "tax_declaration_id": tax_declaration_id,
        "account_period_id":account_period_id,
        "move_name": f"冲红-{original.name}",
    }
    # 通过 JournalEngine.post 统一 seam 生成冲红凭证，
    # 使 @writes 声明覆盖全部凭证路径，并复用 post 内部的 AS-01 校验与余额更新。
    move = engine.post(original.ledger_id, EntityType.REVERSE_ENTRY.value, source)
    enforce_rules(db, ["AS-15"], {"move_id": move.id})
    return move


def require_reversal_move(move, label: str, identity: int):
    """冲销必须找到已过账的原凭证，整单冲销还必须产生反向凭证。"""
    if move is None:
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details": f"{label} #{identity} 没有可冲销的原凭证，本次操作已取消，请检查原单的凭证关联。",
                  "entity_id": identity},
        )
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
    for source_type in (EntityType.FIXED_ASSET_PURCHASE.value, EntityType.FIXED_ASSET.value):
        move = reverse_journal(db, account_id, source_type, asset_id, force=force)
        if move is not None:
            return move
    return None


def post_bank_fee_journal(
    db: Session,
    account_id: int,
    amount: Decimal,
    direction: str,
    transaction_date: str,
    source_type: str,
    source_id: int,
) -> AccountMove:
    """银行手续费/利息过账 seam

    构建 bank_fee_entry 所需 dict 并调用 post_journal。
    被 CreateBankEntryHandler 和 BankReconcileEngine.generate_entries 共享。
    """
    return post_journal(db, account_id, EntityType.BANK_FEE_ENTRY.value, {
        "amount": amount,
        "direction": direction,
        "date": transaction_date,
        "source_model": source_type,
        "source_id": source_id,
    })
