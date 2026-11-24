"""利润表取数计划 — 从 DSL 声明派生「这个取数键要取哪些科目、怎么定号」。

下钻装配需要按取数键取凭证行（收入行的每一笔、成本行的每一笔……），
而「这个键对应哪些科目、哪一侧、要不要回退子科目」这些事实**只应该在 DSL 里
写一次**。本模块把 DSL 的 Source 声明编译成可执行的取数计划，装配层与对账层
都从这里读，不再各自维护一份 `键 → 科目` 的平行表。

覆盖的公式与它们的取数语义：

- `PERIOD_NET`：期间净额，按 part 无、单科目集合；`prefix_match` 决定要不要
  连带子科目（与引擎 `trace_pnl_dc_prefix` 同开关）；
- `COMPOSITE`：多科目多方向，逐 part 取数后按 side 定号、按 sign 加减；
- `EXPENSE_CATEGORY`：科目 + 费用单类别精确匹配（类别同义词在 DSL 里列全）；
- `BANK_FINANCIAL`：财务费用里已由银行流水确认的部分（只认 inflow）；
- `SUM_FIELDS` / `ESCAPE_HATCH` / `OPENING`：不是「按科目取凭证行」的形态，
  本模块返回 None，装配层按各自的专门策略处理。

无法编译的公式一律返回 None 并带原因，不猜一个近似口径顶上——猜出来的
取数计划与引擎不一致时，下钻金额与报表金额会静默对不上。
"""
from dataclasses import dataclass
from typing import Optional

from reports.definitions.income_statement import INCOME_STATEMENT
from reports.dsl import Formula

# 利润表取数键 → 字段定义；DSL 是唯一声明处。
INCOME_STATEMENT_FIELDS = {field.key: field for field in INCOME_STATEMENT}


@dataclass(frozen=True)
class PnlPart:
    """计划的一个组成部分：取这些科目的这些行，按 side 定号，乘 sign。"""
    codes: tuple
    side: str          # 'debit' | 'credit' | 'net' | 'credit_net'
    sign: int
    prefix: bool = False


@dataclass(frozen=True)
class PnlKeyPlan:
    """一个取数键的取数计划。

    `kind` 说明这一键按哪种方式取：
    - `parts`：按科目逐 part 取凭证行（净额/组合）；
    - `expense_category`：按科目取行后过滤费用单类别；
    - `bank_financial`：按科目取行后只留银行流水确认的利息；
    - `subaccount_fallback`：主科目净额为 0 时回退子科目。
    """
    key: str
    kind: str
    parts: tuple = ()
    categories: frozenset = frozenset()
    fallback_codes: tuple = ()


# 这些公式不是「按科目取凭证行」的形态，由装配层的专门策略处理。
_NON_ROW_FORMULAS = frozenset({
    Formula.SUM_FIELDS, Formula.ESCAPE_HATCH, Formula.OPENING,
    Formula.CLASSIFIED_SUM, Formula.SQL_SOURCE, Formula.DUAL_SOURCE,
    Formula.INVOICE_TAX_NET, Formula.STOCK_MOVES, Formula.BANK_TXNS,
    Formula.CASH_TXNS,
})


def _parts_for_period_net(source) -> tuple:
    """期间净额：科目集合 + 方向。DSL 的 PERIOD_NET 就是「借 − 贷」。"""
    return (PnlPart(codes=tuple(source.codes), side='net', sign=1,
                    prefix=source.prefix_match),)


def _parts_for_composite(source) -> tuple:
    """组合：逐 part 保留 DSL 声明的科目、方向、符号与前缀开关。"""
    parts = []
    for part in source.parts:
        parts.append(PnlPart(
            codes=tuple(part.codes),
            side=part.side,
            sign=part.sign,
            prefix=part.prefix_match,
        ))
    return tuple(parts)


def plan_for(key: str) -> Optional[PnlKeyPlan]:
    """编译一个利润表取数键的取数计划；不是按科目取行的键返回 None。"""
    field = INCOME_STATEMENT_FIELDS.get(key)
    if field is None:
        return None
    source = field.source
    formula = source.formula

    if formula == Formula.PERIOD_NET:
        plan = PnlKeyPlan(key=key, kind='parts', parts=_parts_for_period_net(source))
    elif formula == Formula.COMPOSITE:
        plan = PnlKeyPlan(key=key, kind='parts', parts=_parts_for_composite(source))
    elif formula == Formula.EXPENSE_CATEGORY:
        plan = PnlKeyPlan(
            key=key, kind='expense_category',
            parts=(PnlPart(codes=tuple(source.codes), side='debit', sign=1,
                           prefix=source.prefix_match),),
            categories=frozenset(source.expense_categories),
        )
    elif formula == Formula.BANK_FINANCIAL:
        plan = PnlKeyPlan(
            key=key, kind='bank_financial',
            parts=(PnlPart(codes=tuple(source.codes), side='debit', sign=1,
                           prefix=source.prefix_match),),
        )
    elif formula in _NON_ROW_FORMULAS:
        return None
    else:
        return None

    # 子科目回退（税金及附加）：主科目净额为 0 时按子科目重取，
    # 回退科目清单同样来自 DSL 的 transform 声明。
    if field.transform is not None and field.transform.formula == Formula.SUBACCOUNT_FALLBACK:
        plan = PnlKeyPlan(
            key=plan.key, kind=plan.kind, parts=plan.parts,
            categories=plan.categories,
            fallback_codes=tuple(field.transform.subaccount_codes),
        )
    return plan


def all_planned_keys() -> tuple:
    """全部可按科目取行的取数键；装配层用它校验「计划覆盖了所有要用的键」。"""
    return tuple(key for key in INCOME_STATEMENT_FIELDS if plan_for(key) is not None)
