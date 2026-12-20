"""现金流量表的三个可信度结构：不只给金额，还要说清「这个数为什么可信」。

底稿（会小企03表）除了 22 行金额，还需要三件事才能把报表交出去：

1. **`cash_balance_diff`** —— 由现金流水推出的期末余额，与独立账面货币资金
   （资产负债表引擎读数）差多少。非零意味着有一笔钱没走现金流通道，必须告警。
2. **`classification_issues`** —— 哪些流水没能按「确认分类」归到正式项目上。
   有这类流水时，相关行必须标成待确认而不是填 0。
3. **`detail_sources`** —— 每行金额由哪几笔流水构成，供用户逐条回查。

这三件事此前只有过程式现金流生成器提供，DSL 只给金额，所以底稿改不走引擎
（#362 记录的问题）。本模块把它们做成**与取数路径无关**的
一层：输入是快照（含分类结果），输出是这三个结构，谁算金额都能复用。

设计上的取舍（经 bigboss 拍板）：
- **分类只认「确认分类」，推断出来的分类不入金额。** 没归好类的流水不进任何行，
  由 `classification_issues` 显式暴露；legacy 与 DSL 使用同一口径。
- `cash_balance_diff` 用资产负债表引擎的 `monetary_funds` 作为独立账面读数，
  不用「期初 + 净流量」自己跟自己比——那会恒等于 0，什么也发现不了。
"""

from collections import defaultdict
from decimal import Decimal

from utils import _d
from utils.price import ROUND_HALF_UP


def cash_flow_values(snapshot) -> dict:
    """现金流金额只取引擎的已确认分类口径。"""
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.engine import ReportEngine

    return ReportEngine(confirmed_classification_only=True).execute(CASH_FLOW, snapshot)


def _confirmed_code_for_bank(snapshot, txn):
    """银行流水的确认分类；没有确认分类时返回 None（不拿推断结果冒充）。"""
    from crud.finance.cash_flow_classifier import classify_confirmed_bank_transaction
    return classify_confirmed_bank_transaction(snapshot, txn)


def _confirmed_code_for_cash(snapshot, txn):
    """现金流水的确认分类；没有确认分类时返回 None。"""
    from crud.finance.cash_flow_classifier import classify_confirmed_cash_flow
    return classify_confirmed_cash_flow(snapshot, txn)

def collect_flow_sources(snapshot) -> tuple:
    """扫描全部流水，返回（逐项目来源, 未确认分类的流水）。

    - 逐项目来源：{cf_code: [source_ref dict, ...]}，只收**确认分类**命中的流水；
    - 未确认：没能确认分类的流水引用（带金额），供告警与「相关行待确认」使用。

    两件事必须同时做：它们回答的是同一个判断（这笔流水归好类了吗）的两个面向，
    分两次扫会出现「来源里有它、告警里没它」这种自相矛盾的载荷。
    """
    from operation_result import EntityType
    from source_ref import SourceRef

    sources = defaultdict(list)
    unconfirmed = []
    for txn in snapshot.bank_transactions():
        ref = SourceRef.document(EntityType.BANK_ENTRY, txn.id)
        code = _confirmed_code_for_bank(snapshot, txn)
        if code is None:
            unconfirmed.append(ref.to_dict(amount=str(txn.amount_l1)))
            continue
        sources[code].append(ref.to_dict())
    for txn in snapshot.cash_flow_transactions():
        ref = SourceRef.document(EntityType.CASH_FLOW, txn.id)
        code = _confirmed_code_for_cash(snapshot, txn)
        if code is None:
            unconfirmed.append(ref.to_dict(amount=str(txn.amount_l1)))
            continue
        sources[code].append(ref.to_dict())
    return dict(sources), unconfirmed


def cash_flow_credibility(snapshot, values, *, ledger_ending=None) -> dict:
    """对照流水推得的期末现金与独立总账余额，保留未确认分类和逐笔来源。"""
    if ledger_ending is None:
        from reports.definitions.balance_sheet import BALANCE_SHEET
        from reports.engine import ReportEngine

        ledger_ending = ReportEngine().execute(
            BALANCE_SHEET, snapshot.balance_sheet_view())["monetary_funds"]
    diff = (_d(values["ending_cash"]) - _d(ledger_ending)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    sources, unconfirmed = collect_flow_sources(snapshot)
    return {
        'cash_balance_diff': diff,
        'classification_issues': unconfirmed,
        'detail_sources': sources,
    }
