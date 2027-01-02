"""现金流量表项目自动分类器

把 BankTransaction / CashFlowTransaction 按税务申报模板（会小企03表）归到项目码。
项目码、行次、官方名称的唯一真相源是 `reports/cash_flow_lines.py`：本模块只
决定「这笔流水归哪个码」，不维护第二份行次表。银行流水与现金流水的 legacy
关键词、默认档和方向规则只在本模块 `LEGACY_KEYWORD_RULES` 声明一处。
"""

from __future__ import annotations

from sqlalchemy.orm import Session

import models
from enums import FlowCategory
from errors import BusinessError, ErrorCode
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ADMINISTRATIVE_EXPENSES, ADVANCES_FROM_CUSTOMERS, BANK_DEPOSITS, CAPITAL_RESERVE, CASH_ON_HAND, FINANCIAL_EXPENSES, FIXED_ASSETS, INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, OTHER_BUSINESS_INCOME, PAID_IN_CAPITAL, PAYROLL_PAYABLE, RAW_MATERIALS, SELLING_EXPENSES, SHORT_TERM_LOANS, SURPLUS_RESERVE, TAXES_PAYABLE, TAX_LATE_FEE_EXPENSE
from lineage import reads
from operation_result import EntityType
from reports.cash_flow_lines import CF_CLASSIFIABLE_CODES, CF_LINE_MAP  # noqa: F401 再导出
from services.bank_source import read_active_bank_classifications

# 分类器的合法返回值：可分类项目码（计算行不在其中）。
CF_CODES = CF_CLASSIFIABLE_CODES

# ── legacy 关键词规则：唯一来源，银行流水与现金流水共用 ──
# 顺序就是优先级，更具体的词在前：「利息」早于「收入」，「工资」早于「税」，
# 否则「发放工资代扣个税」会被归成缴税；「销售/货款/收入」只用于流入，
# 「采购/货款」只用于流出。
# 每个方向最后一项是默认档（关键词为空元组），永远兜住经营活动里认不出的流水。
# 只服务 legacy 推断；显式来源、手工指定项目码、确认分类都不查这张表。
LEGACY_KEYWORD_RULES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "inflow": (
        ("CF02", ("利息",)),
        ("CF01", ("销售", "货款", "收入")),
        ("CF02", ()),
    ),
    "outflow": (
        ("CF04", ("工资", "薪")),
        ("CF05", ("税",)),
        ("CF03", ("采购", "货款")),
        ("CF06", ()),
    ),
}


def legacy_keyword_code(direction: str, description: str | None) -> str:
    """legacy 推断：按共享关键词表给经营活动流水贴项目码。"""
    desc = (description or "").lower()
    *rules, (default_code, _) = LEGACY_KEYWORD_RULES[direction]
    for code, keywords in rules:
        if any(word in desc for word in keywords):
            return code
    return default_code


def _is_reversal_tx(tx):
    """判断是否为冲红流水"""
    desc = (tx.description or "").lower()
    return getattr(tx, "is_reversed", False) or "冲红" in desc or "reverse" in desc


# 分类入口先取流水上的手工指定码：编码列是分类的优先输入，缺值才走规则推断
@reads(models.BankTransaction.cash_flow_item_code_l2)
def classify_bank_transaction(
    db: Session, tx, *, confirmed_only: bool = False, snapshot=None
) -> str | None:
    """根据 BankTransaction 的关联实体和描述返回 CF 项目代码"""
    # 若已手工指定，直接复用
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2

    transaction_type = getattr(tx, "transaction_type", None) or getattr(tx, "type", "outflow")
    is_inflow = transaction_type == "inflow"

    related_type = tx.source_type
    related_id = tx.source_id

    # 待分配偿还关联的是已登记流水：流水表不可 UPDATE，来源两列仍为空，
    # 偿还记录才是这笔资金的业务事实真相源，按 bank_transaction_id 反查补上分类依据
    if related_type is None:
        repayment = db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.bank_transaction_id == tx.id,
            models.PersonalAdvanceRepayment.account_id == tx.account_id,
            models.PersonalAdvanceRepayment.is_reversed == False,
        ).first()
        if repayment is not None:
            related_type = EntityType.PERSONAL_ADVANCE_REPAYMENT.value
            related_id = repayment.id

    # 优先根据关联实体类型判断
    if related_type == EntityType.PAYMENT.value and related_id:
        payment = db.query(models.Payment).filter(
            models.Payment.id == related_id,
            models.Payment.account_id == tx.account_id,
        ).first()
        if payment:
            if payment.settled_entity_type in (EntityType.FIXED_ASSET.value, 'intangible_asset'):
                return 'CF12'
            ptype = payment.payment_type
            if ptype == "purchase":
                return "CF03"
            if ptype == "salary":
                return "CF04"
            if ptype == "tax":
                return "CF05"
            # expense / other 归为其他经营活动付现
            return "CF06"

    if related_type == EntityType.RECEIPT.value and related_id:
        receipt = db.query(models.Receipt).filter(
            models.Receipt.id == related_id,
            models.Receipt.account_id == tx.account_id,
        ).first()
        if receipt:
            rtype = receipt.receipt_type
            if rtype == "sale":
                return "CF01"
            return "CF02"

    if related_type == EntityType.FIXED_ASSET.value:
        return "CF12" if not is_inflow else "CF10"

    if related_type == EntityType.PERSONAL_ADVANCE_REPAYMENT.value:
        # 偿还个人垫付是往来借款性质的资金流出，归筹资活动偿还借款本金
        # （与 enums.derive_flow_category 的 PERSONAL_ADVANCE_REPAYMENT → FINANCING 同一口径）
        return "CF16"

    if related_type == EntityType.PERSONAL_ADVANCE.value:
        # 个人垫付属于经营活动其他
        return "CF02" if is_inflow else "CF06"

    if snapshot is not None:
        codes = snapshot.source_account_codes(EntityType.BANK_ENTRY.value, tx.id)
        by_counter_account = _counter_account_rule(codes, is_inflow)
        if by_counter_account is not None:
            return by_counter_account

    if confirmed_only:
        return None

    category = tx.flow_category_l2
    if category == FlowCategory.INVESTING:
        if is_inflow:
            return "CF08"  # 投资收回（无法细分时统归入此）
        return "CF12"      # 投资支付（无法细分时统归入此）
    if category == FlowCategory.FINANCING:
        if is_inflow:
            return "CF14"  # 借款收到（无法细分时统归入此）
        return "CF16"      # 偿还本金（无法细分时统归入此）

    # 经营活动里认不出的流水（利息收入、手续费等）与现金流水共用同一张关键词表
    return legacy_keyword_code("inflow" if is_inflow else "outflow", tx.description)


@reads(models.CashFlowTransaction.cash_flow_item_code_l2)
def classify_cash_flow_transaction(tx) -> str:
    """手动录入的 CashFlowTransaction 分类"""
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2

    is_inflow = tx.type == "inflow"
    category = tx.flow_category_l2

    if category == FlowCategory.INVESTING:
        return "CF08" if is_inflow else "CF12"
    if category == FlowCategory.FINANCING:
        return "CF14" if is_inflow else "CF16"

    # 与银行流水共用同一张关键词表：同描述、同方向、同活动分类必须得到同一项目码
    return legacy_keyword_code("inflow" if is_inflow else "outflow", tx.description)


def _counter_account_rule(source_codes: set[str], is_inflow: bool) -> str | None:
    """按对方科目确认的银行分流：只有银行存款与财务费用时归经营其他。

    这是具名的对方科目规则，不是关键词推断：银行利息/手续费在凭证上的对方科目
    就是财务费用，命中即定档。只有银行流水带来源快照，现金流水不走这条。
    """
    if source_codes == {BANK_DEPOSITS, FINANCIAL_EXPENSES}:
        return "CF02" if is_inflow else "CF06"
    return None


def _confirmed_code_from_accounts(snapshot, source_type: str, source_id: int,
                                  direction: str) -> str | None:
    """按已入账凭证的对方科目确认 CF 项目；多义或缺失时返回 None。"""
    codes = snapshot.source_account_codes(source_type, source_id) - {CASH_ON_HAND, BANK_DEPOSITS}
    mapping = {
        'inflow': {MAIN_BUSINESS_INCOME: 'CF01', OTHER_BUSINESS_INCOME: 'CF01', ACCOUNTS_RECEIVABLE: 'CF01', ADVANCES_FROM_CUSTOMERS: 'CF01',
                   SHORT_TERM_LOANS: 'CF14', LONG_TERM_LOANS: 'CF14', PAID_IN_CAPITAL: 'CF15', CAPITAL_RESERVE: 'CF15', SURPLUS_RESERVE: 'CF15',
                   FIXED_ASSETS: 'CF10', INTANGIBLE_ASSETS: 'CF10', RAW_MATERIALS: 'CF03', INVENTORY_GOODS: 'CF03', ACCOUNTS_PAYABLE: 'CF03',
                   FINANCIAL_EXPENSES: 'CF02'},
        'outflow': {RAW_MATERIALS: 'CF03', INVENTORY_GOODS: 'CF03', ACCOUNTS_PAYABLE: 'CF03', PAYROLL_PAYABLE: 'CF04',
                    ADMINISTRATIVE_EXPENSES: 'CF06', SELLING_EXPENSES: 'CF06', NON_OPERATING_EXPENSES: 'CF06', TAX_LATE_FEE_EXPENSE: 'CF06',
                    FINANCIAL_EXPENSES: 'CF06', FIXED_ASSETS: 'CF12', INTANGIBLE_ASSETS: 'CF12', SHORT_TERM_LOANS: 'CF16', LONG_TERM_LOANS: 'CF16',
                    MAIN_BUSINESS_INCOME: 'CF01', OTHER_BUSINESS_INCOME: 'CF01', ACCOUNTS_RECEIVABLE: 'CF01', ADVANCES_FROM_CUSTOMERS: 'CF01'},
    }[direction]
    matches = {mapping[code] for code in codes if code in mapping}
    if direction == 'outflow' and any(code.startswith(TAXES_PAYABLE) for code in codes):
        matches.add('CF05')
    return matches.pop() if len(matches) == 1 else None


@reads(models.CashFlowTransaction.cash_flow_item_code_l2)
def classify_confirmed_cash_flow(snapshot, tx: models.CashFlowTransaction) -> str | None:
    """现金流水只认自己的显式码或已入账对方科目；银行认领与现金无关。"""
    if not isinstance(tx, models.CashFlowTransaction) or tx.account_id != snapshot.account_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "现金流分类来源类型或账套与账簿快照不一致"})
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2
    return _confirmed_code_from_accounts(snapshot, EntityType.CASH_FLOW.value, tx.id, tx.type)


@reads(models.BankTransaction.cash_flow_item_code_l2)
def classify_confirmed_bank_transaction(snapshot, tx: models.BankTransaction) -> str | None:
    """银行流水优先用同账有效认领，其次用显式来源、已入账凭证；不猜摘要。"""
    if not isinstance(tx, models.BankTransaction) or tx.account_id != snapshot.account_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "银行流分类来源类型或账套与账簿快照不一致"})
    claimed = active_claim_code(snapshot.session, snapshot.account_id, tx.id)
    if claimed:
        return claimed
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2
    code = classify_bank_transaction(snapshot.session, tx, confirmed_only=True, snapshot=snapshot)
    if code is not None:
        return code
    return _confirmed_code_from_accounts(
        snapshot, EntityType.BANK_ENTRY.value, tx.id, tx.transaction_type)


def active_claim_code(db: Session, account_id: int, bank_transaction_id: int) -> str | None:
    """这笔流水当前有效的人工认领项目码；没有认领返回 None。

    认领存在独立表 `bank_transaction_classifications`：流水表是账务事实真相源，
    有不可变触发器保护；「归现金流量表哪一行」是判断不是事实，需要能改判并
    留下审计轨迹（依据、认领人、时间）。认领优先级最高——它是用户明确的判断，
    高于任何系统按单据或科目推导出的结果。
    """
    claims = read_active_bank_classifications(db, account_id, [bank_transaction_id])
    return claims[0].cash_flow_item_code_l1 if claims else None
