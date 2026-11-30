"""声明式报表 DSL — 类型定义

Field = 数据，不是代码。
每个字段声明取数来源（Source）+ 可选变换（Transform）+ 可选校验（Check）。
ReportEngine 统一执行。
"""

from dataclasses import field
from utils.dataclass_compat import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional

from utils.price import MONEY_TOLERANCE

# ═══════════════════════════════════════════════════════════════
# 公式类型
# ═══════════════════════════════════════════════════════════════

class Formula(Enum):
    CUM_BALANCE         = auto()   # 资产余额 = 累计(借-贷)
    CUM_CREDIT          = auto()   # 负债余额 = 累计(贷-借)
    PERIOD_NET          = auto()   # 期间净额 (借-贷)
    COMPOSITE           = auto()   # 多科目多方向组合
    SUM_FIELDS          = auto()   # 引用其他字段求和
    INVOICE_TAX_NET     = auto()   # 发票表：销项税额 - 进项税额
    STOCK_MOVES         = auto()   # 库存流水聚合
    BANK_TXNS           = auto()   # 银行流水
    CASH_TXNS           = auto()   # 现金流水
    CLASSIFIED_SUM      = auto()   # 现金流分类聚合：从 classified_cache 按 cf_code 取数
    EXPENSE_CATEGORY    = auto()   # 按费用单类别取数：科目 + Expense.category 归类
    BANK_FINANCIAL      = auto()   # 财务费用里已由银行流水确认的部分（利息）
    OPENING             = auto()   # 期初余额字段
    ESCAPE_HATCH        = auto()   # 逃生口：自定义 resolver
    POSITIVE_PART       = auto()   # max(value, 0)
    NEGATIVE_PART       = auto()   # max(-value, 0)
    OPENING_FALLBACK    = auto()   # 值=0 时兜底到期初
    SUBACCOUNT_FALLBACK = auto()   # 主科目=0 时回退子科目
    NEGATE              = auto()   # 取反：-value
    DUAL_SOURCE         = auto()   # 双口径 (internal wrapper)
    SQL_SOURCE          = auto()   # 第二条独立取数路径：具名查询函数引用（对账用）

# ═══════════════════════════════════════════════════════════════
# 凭证过滤桶
# ═══════════════════════════════════════════════════════════════

class Bucket(Enum):
    ALL             = "all"
    PNL_EXCLUDED    = "pnl_excluded"     # 排除 period_close/year_close
    BUSINESS_ONLY   = "business_only"    # 排除所有内部结转
    INTERNAL_ONLY   = "internal_only"    # 只要内部结转


# ═══════════════════════════════════════════════════════════════
# Source — 取数来源
# ═══════════════════════════════════════════════════════════════

@dataclass
class Part:
    """COMPOSITE 的一个组成部分"""
    codes: List[str]
    side: str       # "debit" | "credit"
    sign: int   # +1 或 -1
    prefix_match: bool = False  # True=前缀匹配(含子科目,如 6001 匹配 600101/600102...)
                                 # False=精确匹配科目编码


@dataclass(kw_only=True)
class Source:
    """字段的取数来源"""
    formula: Formula
    codes: List[str]
    parts: List[Part]
    deps: List[str]
    bucket: Bucket
    subaccount_codes: List[str]
    resolver: Optional[Callable] = None
    opening_key: str = ""
    key: str = ""                        # OPENING 用
    source_models: List[str]
    abs: bool = False                    # NegativePart 用
    primary: Optional["Source"] = None   # DualSource 用
    secondary: Optional["Source"] = None # DualSource 用
    ref: List[str]  # SUM_FIELDS deps 别名
    signs: Dict[str, int]  # SUM_FIELDS 带符号
    sql_label: str = ""  # SQL_SOURCE 用：这条独立直查的具名标识，进对账报告
    prefix_match: bool = False  # True=科目编码前缀聚合（含子科目）；总账类公式默认开（#248 D2）
    expense_categories: List[str] = field(default_factory=list)  # EXPENSE_CATEGORY 用：费用单类别精确匹配集


@dataclass(frozen=True)
class SqlContext:
    """SQL_SOURCE 的执行上下文：由 snapshot 提供的独立会话 + 取数窗口。

    第二条路径与 snapshot 的 trace_* 内存折叠互不复用，这正是对账的意义所在。
    """
    session: Any
    account_id: int
    period_start: Any
    period_end: Any
    bs_cutoff: Any
    opening_at: Any


@dataclass
class Field:
    """报表字段"""
    key: str
    label: str
    source: Source
    visible: bool
    transform: Optional[Source] = None   # PositivePart / NegativePart / etc.
    section: str = ""


@dataclass(kw_only=True)
class Check:
    """跨字段公式校验"""
    left: List[str]
    op: str            # "==" | "!="
    right: List[str]
    desc: str = ""
    tolerance: Decimal


# ═══════════════════════════════════════════════════════════════
# Source 工厂函数
# ═══════════════════════════════════════════════════════════════

def LEDGER_BALANCE(codes: List[str], bucket: Bucket = Bucket.PNL_EXCLUDED,
                   prefix_match: bool = True) -> Source:
    """资产余额 = 累计(借-贷)。

    prefix_match 默认开（#248 D2）：科目建了 4-2-2 子科目而分录记在子科目上时，
    精确匹配父编码取到空、父行静默显示 0.00。编码体系（4-2-2 定长层级）保证
    前缀聚合只覆盖本科目及其子科目，不会误伤其他科目；同一取数来源的编码清单
    里不允许出现互为前缀的编码（invariants 层不变量拦截），因此聚合不会把同一笔
    分录算两遍。
    """
    return Source(formula=Formula.CUM_BALANCE, codes=list(codes), bucket=bucket,
                  prefix_match=prefix_match, deps=[], parts=[], ref=[], signs={},
                  source_models=[], subaccount_codes=[])


def LEDGER_CREDIT(codes: List[str], bucket: Bucket = Bucket.PNL_EXCLUDED,
                  prefix_match: bool = True) -> Source:
    """负债/权益/收入余额 = 累计(贷-借)；前缀聚合口径同 LEDGER_BALANCE。"""
    return Source(formula=Formula.CUM_CREDIT, codes=list(codes), bucket=bucket,
                  prefix_match=prefix_match, deps=[], parts=[], ref=[], signs={},
                  source_models=[], subaccount_codes=[])


def LEDGER_PERIOD(codes: List[str], bucket: Bucket = Bucket.PNL_EXCLUDED,
                  prefix_match: bool = True) -> Source:
    """期间净额（借-贷）；前缀聚合口径同 LEDGER_BALANCE。"""
    return Source(formula=Formula.PERIOD_NET, codes=list(codes), bucket=bucket,
                  prefix_match=prefix_match, deps=[], parts=[], ref=[], signs={},
                  source_models=[], subaccount_codes=[])


def LEDGER_COMPOSITE(parts: List[Part], bucket: Bucket = Bucket.PNL_EXCLUDED) -> Source:
    """多科目多方向自由组合"""
    return Source(formula=Formula.COMPOSITE, parts=list(parts), bucket=bucket, codes=[], deps=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def SUM_FIELDS(deps: List) -> Source:
    """引用其他字段求和，支持带符号

    deps 元素可以是：
      - str            : "revenue"          → +revenue
      - (str, int)     : ("cogs", -1)       → -cogs
    """
    normalized = []
    signs: Dict[str, int] = {}
    for d in deps:
        if isinstance(d, (list, tuple)):
            key, sign = d[0], d[1]
            normalized.append(key)
            signs[key] = sign
        else:
            normalized.append(d)
            signs[d] = 1
    s = Source(formula=Formula.SUM_FIELDS, deps=normalized, bucket=Bucket.PNL_EXCLUDED, codes=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])
    s.signs = signs
    return s


def INVOICE_TAX_NET() -> Source:
    """发票表：销项税额 - 进项税额（已认证专票）"""
    return Source(formula=Formula.INVOICE_TAX_NET, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def STOCK_MOVES() -> Source:
    """库存流水聚合"""
    return Source(formula=Formula.STOCK_MOVES, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def BANK_TXNS() -> Source:
    """银行流水期末余额"""
    return Source(formula=Formula.BANK_TXNS, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def CASH_TXNS() -> Source:
    """现金流水期末余额"""
    return Source(formula=Formula.CASH_TXNS, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def OPENING(key: str) -> Source:
    """期初余额字段"""
    return Source(formula=Formula.OPENING, key=key, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def ESCAPE_HATCH(resolver: Callable) -> Source:
    """逃生口：resolver(snapshot) -> (value, [ids])"""
    return Source(formula=Formula.ESCAPE_HATCH, resolver=resolver, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def SQL_SOURCE(resolver: Callable[[SqlContext], Decimal], *, label: str) -> Source:
    """第二条独立取数路径：把「SQL 直查」声明成 DSL 里的一个公式类型。

    resolver 必须是**具名函数引用**（原报告 §8.1 硬约束 5：公式池不存可执行字符串——
    公式求值等于代码注入面）。SQL 文本留在被引函数内部，值只经绑定参数传入，
    声明层不接受拼好的语句，也不接受运行期生成的名字。

    label 是这条直查的具名标识（如 "invoice_tax_net_sql"），进对账报告用于指认路径。
    """
    if not callable(resolver):
        raise TypeError(
            "SQL_SOURCE 只接受具名查询函数引用，不得传可执行字符串："
            f"收到 {type(resolver).__name__}"
        )
    return Source(formula=Formula.SQL_SOURCE, resolver=resolver, sql_label=label,
                  bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[],
                  signs={}, source_models=[], subaccount_codes=[])


def SUM_CLASSIFIED(codes: List[str]) -> Source:
    """现金流分类聚合：从 engine._classified_cache 按 cf_code 取数求和"""
    return Source(formula=Formula.CLASSIFIED_SUM, codes=list(codes), bucket=Bucket.PNL_EXCLUDED, deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def DualSource(primary: Source, secondary: Source) -> Source:
    """双口径：primary 默认，secondary 对账用"""
    return Source(formula=Formula.DUAL_SOURCE, primary=primary, secondary=secondary, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def BankFinancial(codes: List[str]) -> Source:
    """财务费用里已由银行流水确认的利息部分（会小企02表第19行「其中：利息费用」）。

    口径与 legacy `_bank_financial_details` 一致：只统计来源是银行流水、
    且流水方向为 inflow 的财务费用凭证行——不从摘要或商品名称猜分类。
    「未分类的财务费用」不在本字段里表达：那是 `financial_unclassified` 这个
    待确认缺口，由底稿按 legacy 输出单独标 pending，不混进利息金额。
    """
    return Source(formula=Formula.BANK_FINANCIAL, codes=list(codes),
                  bucket=Bucket.PNL_EXCLUDED, deps=[], parts=[], ref=[],
                  signs={}, source_models=[], subaccount_codes=[])


def ExpenseCategory(codes: List[str], categories: List[str]) -> Source:
    """按费用单类别取数：只统计来源费用单 category 命中给定类别的凭证行。

    「广告费 / 业务招待费 / 研究费用 / 开办费 / 商品维修费」这五个利润表明细行
    不是按科目区分的（都记在 6601 或 6602 下），而是按费用单上用户明确选的
    类别区分。legacy 侧用 `_confirmed_expense_details` 做这件事；本公式让 DSL
    也能声明同一份口径，从而让这些行进入双路径对账，而不是留在 legacy 独有。

    categories 是费用单类别的**精确匹配集**（同义词在调用处列全，如「广告费」
    与「广告费和业务宣传费」），不在本函数里做模糊匹配——按名称猜分类会让
    报表数字依赖用户随手输入的措辞。
    """
    return Source(formula=Formula.EXPENSE_CATEGORY, codes=list(codes),
                  expense_categories=list(categories), bucket=Bucket.PNL_EXCLUDED,
                  deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


# ═══════════════════════════════════════════════════════════════
# Transform 工厂函数
# ═══════════════════════════════════════════════════════════════

def PositivePart() -> Source:
    """max(value, 0)"""
    return Source(formula=Formula.POSITIVE_PART, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def NegativePart(*, abs: bool = False) -> Source:
    """max(-value, 0)，abs=True 返回绝对值"""
    return Source(formula=Formula.NEGATIVE_PART, abs=abs, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def OpeningFallback(opening_key: str) -> Source:
    """值=0 时兜底到期初"""
    return Source(formula=Formula.OPENING_FALLBACK, opening_key=opening_key, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])


def SubaccountFallback(sub_codes: List[str]) -> Source:
    """主科目=0 时回退子科目合计"""
    return Source(formula=Formula.SUBACCOUNT_FALLBACK, subaccount_codes=list(sub_codes), bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[])


def Negate() -> Source:
    """取反：value = -value"""
    return Source(formula=Formula.NEGATE, bucket=Bucket.PNL_EXCLUDED, codes=[], deps=[], parts=[], ref=[], signs={}, source_models=[], subaccount_codes=[])
