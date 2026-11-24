"""现金流量表项目自动分类器

将 BankTransaction / CashFlowTransaction 按税务申报模板（会小企03表）的
22 个项目分类为 CF01~CF19（CF20~CF22 为计算项，无需取数）。
"""

from decimal import Decimal
from sqlalchemy.orm import Session

import models
from enums import FlowCategory
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ADMINISTRATIVE_EXPENSES, ADVANCES_FROM_CUSTOMERS, BANK_DEPOSITS, CAPITAL_RESERVE, CASH_ON_HAND, FINANCIAL_EXPENSES, FIXED_ASSETS, INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, OTHER_BUSINESS_INCOME, PAID_IN_CAPITAL, PAYROLL_PAYABLE, RAW_MATERIALS, SELLING_EXPENSES, SHORT_TERM_LOANS, SURPLUS_RESERVE, TAXES_PAYABLE, TAX_LATE_FEE_EXPENSE
from lineage import reads
from operation_result import EntityType

# 现金流量表项目代码 -> 申报模板行次
CF_LINE_MAP = {
    "CF01": 1,   # 销售产成品、商品、提供劳务收到的现金
    "CF02": 2,   # 收到其他与经营活动有关的现金
    "CF03": 3,   # 购买原材料、商品、接受劳务支付的现金
    "CF04": 4,   # 支付的职工薪酬
    "CF05": 5,   # 支付的税费
    "CF06": 6,   # 支付其他与经营活动有关的现金
    # CF07 经营活动产生的现金流量净额（计算）
    "CF08": 8,   # 收回短期投资、长期债券投资和长期股权投资收到的现金
    "CF09": 9,   # 取得投资收益收到的现金
    "CF10": 10,  # 处置固定资产、无形资产和其他非流动资产收回的现金净额
    "CF11": 11,  # 短期投资、长期债券投资和长期股权投资支付的现金
    "CF12": 12,  # 购建固定资产、无形资产和其他非流动资产支付的现金
    # CF13 投资活动产生的现金流量净额（计算）
    "CF14": 14,  # 取得借款收到的现金
    "CF15": 15,  # 吸收投资者投资收到的现金
    "CF16": 16,  # 偿还借款本金支付的现金
    "CF17": 17,  # 偿还借款利息支付的现金
    "CF18": 18,  # 分配利润支付的现金
    # CF19 筹资活动产生的现金流量净额（计算）
}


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
        if codes == {BANK_DEPOSITS, FINANCIAL_EXPENSES}:
            return 'CF02' if is_inflow else 'CF06'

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

    # 经营活动中无法识别的流水：利息收入/手续费等
    desc = (tx.description or "").lower()
    if is_inflow:
        if "利息" in desc:
            return "CF02"  # 银行利息收入放经营其他
        return "CF01" if ("销售" in desc or "货款" in desc or "收入" in desc) else "CF02"
    else:
        if "税费" in desc or "税款" in desc:
            return "CF05"
        if "工资" in desc or "薪" in desc:
            return "CF04"
        if "采购" in desc or "货款" in desc:
            return "CF03"
        return "CF06"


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

    desc = (tx.description or "").lower()
    if is_inflow:
        if "销售" in desc or "货款" in desc:
            return "CF01"
        return "CF02"
    else:
        if "工资" in desc or "薪" in desc:
            return "CF04"
        if "税" in desc:
            return "CF05"
        if "采购" in desc or "货款" in desc:
            return "CF03"
        return "CF06"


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
def classify_confirmed_cash_flow(snapshot, tx) -> str | None:
    """按手工现金流水已入账的对方科目分类，缺细分时不按摘要猜测。"""
    claimed = active_claim_code(snapshot.session, tx.id)
    if claimed:
        return claimed
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2
    return _confirmed_code_from_accounts(snapshot, EntityType.CASH_FLOW.value, tx.id, tx.type)


@reads(models.BankTransaction.cash_flow_item_code_l2)
def classify_confirmed_bank_transaction(snapshot, tx) -> str | None:
    """银行流水优先用显式来源，其次用已入账凭证对方科目；不按摘要猜测。"""
    claimed = active_claim_code(snapshot.session, tx.id)
    if claimed:
        return claimed
    if tx.cash_flow_item_code_l2:
        return tx.cash_flow_item_code_l2
    code = classify_bank_transaction(snapshot.session, tx, confirmed_only=True, snapshot=snapshot)
    if code is not None:
        return code
    return _confirmed_code_from_accounts(
        snapshot, EntityType.BANK_ENTRY.value, tx.id, tx.transaction_type)


def active_claim_code(db: Session, bank_transaction_id: int) -> str | None:
    """这笔流水当前有效的人工认领项目码；没有认领返回 None。

    认领存在独立表 `bank_transaction_classifications`：流水表是账务事实真相源，
    有不可变触发器保护；「归现金流量表哪一行」是判断不是事实，需要能改判并
    留下审计轨迹（依据、认领人、时间）。认领优先级最高——它是用户明确的判断，
    高于任何系统按单据或科目推导出的结果。
    """
    claim = db.query(models.BankTransactionClassification).filter(
        models.BankTransactionClassification.bank_transaction_id == bank_transaction_id,
        models.BankTransactionClassification.is_active == True,  # noqa: E712  SQL 布尔列
    ).first()
    return claim.cash_flow_item_code_l1 if claim else None
