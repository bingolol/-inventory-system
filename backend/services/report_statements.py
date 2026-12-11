"""报表读取适配器 — 生产报表的唯一读入口。

调用方只给：账本、报表类型、期间窗口、取数口径。
本模块负责：账本缺口检查、快照构造、引擎执行、平衡读数与可选独立对账。

为什么要有这一层：资产负债表、利润表、现金流量表的窗口语义（截止日 / 期间 /
年初视角）此前散落在各路由与模板生成器里，同一张报表从不同入口取数会各自
构造快照。把这些差异收进 `StatementWindow` 与三个 `read_*` 入口，调用方不再
直接 new `LedgerSnapshot` 或 `ReportEngine`。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, List

from enums import REPORT_SOURCE_MODE_VALUES, ReportSourceMode
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import reads
from models import BankTransaction, CashFlowTransaction, Invoice, OpeningBalance
from models_finance import AccountMoveLine
from operation_result import EntityType
from reports.dsl import Field
from reports.engine import ReportEngine
from reports.reconcile import (
    ReportReconciliation, independent_ledger_profit, values_for_reconcile)
from services.report_reads import require_ledger_for_reports, require_report_field
from utils import Q2, end_of_day, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

if TYPE_CHECKING:
    from crud.finance._snapshot import LedgerSnapshot


@dataclass(frozen=True)
class StatementWindow:
    """报表窗口：一个截止日 + 可选期间。

    `bs_cutoff` 是资产负债表的时点截止；`period_start`/`period_end` 只在利润表、
    现金流量表这类期间报表出现；`opening_at` 是「年初视角」——该时点及之后的
    日常业务不计入，只认当日正式期初凭证。三个字段就是快照窗口的全部答案，
    调用方不再自己拼 `LedgerSnapshot` 参数。
    """

    bs_cutoff: datetime
    period_start: datetime | None = None
    period_end: datetime | None = None
    opening_at: datetime | None = None

    @classmethod
    def from_snapshot(cls, snapshot: LedgerSnapshot) -> "StatementWindow":
        """从已构造的快照反推窗口；供已持有快照的内部报表生成器复用。"""
        return cls(
            bs_cutoff=snapshot.cutoff,
            period_start=snapshot.window_start,
            period_end=snapshot.window_end,
            opening_at=snapshot.opening_at,
        )


def _as_datetime(value: Any, *, day_end: bool) -> datetime:
    """接受 str/date/datetime；字符串按 YYYY-MM-DD。缺格式不猜，直接报错。"""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    elif isinstance(value, str):
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"日期格式必须是 YYYY-MM-DD，收到：{value}"},
            ) from None
    else:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"日期必须是 YYYY-MM-DD、date 或 datetime，收到：{value!r}"},
        )
    return end_of_day(parsed) if day_end else parsed


def _validate_source_mode(source_mode: str) -> None:
    if source_mode not in REPORT_SOURCE_MODE_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "取数口径只能是：" + legal_values_text(REPORT_SOURCE_MODE_VALUES)},
        )


def _execute(
    db: Any,
    account_id: int,
    fields: List[Field],
    window: StatementWindow,
    *,
    trace: bool,
    source_mode: str,
    confirmed_classification_only: bool = False,
    snapshot: LedgerSnapshot | None = None,
):
    """构造快照并执行定义；返回 (结果, 快照)。

    快照要留给对账：对账必须和引擎看同一批凭证行、同一套窗口，
    不能在适配器里再构造第二个不同窗口的快照。
    内部报表生成器已持有同一窗口快照时可通过 `snapshot` 复用，避免二次加载。
    """
    from crud.finance._snapshot import LedgerSnapshot

    _validate_source_mode(source_mode)
    if snapshot is None:
        snapshot = LedgerSnapshot(
            db,
            account_id,
            bs_cutoff=window.bs_cutoff,
            period_start=window.period_start,
            period_end=window.period_end,
            opening_at=window.opening_at,
        )
    engine = ReportEngine(confirmed_classification_only=confirmed_classification_only)
    result = engine.execute(fields, snapshot, trace=trace, source_mode=source_mode)
    return result, snapshot


def _collect_statement_gaps(snapshot) -> list[dict]:
    """报表读侧的显式缺口：有业务流水、总账却没有对应分录。

    只认「流水存在 + 总账无分录」这一种形状；总账有分录时金额真假交给
    正常取数与对账，不在这里猜。返回的 fields 供界面把对应行标成待确认。
    """
    from account_codes import BANK_DEPOSITS, INVENTORY_COMPONENT_CODES

    def has_ledger(code: str) -> bool:
        _debit, _credit, ids = snapshot.trace_cum_dc_prefix(code)
        return bool(ids)

    gaps = []
    # BS 快照没有期间窗口，bank_transactions() 会返回该账套全部历史流水；
    # 缺口判据必须按报表截止日再筛一次，否则资产日之后的流水也会触发告警。
    bank_rows = []
    for txn in snapshot.bank_transactions():
        txn_date = getattr(txn, "transaction_date_l1", None)
        if txn_date is None or txn_date <= snapshot.cutoff:
            bank_rows.append(txn)
    if bank_rows and not has_ledger(BANK_DEPOSITS):
        gaps.append({
            "code": "bank_ledger_missing",
            "fields": ["ending_bank", "monetary_funds"],
            "message": "存在银行流水，但总账没有银行存款（1002）分录",
            "next_action": "先初始化总账或补记银行存款凭证，再出报表",
        })
    if snapshot.stock_moves() and not any(
            has_ledger(code) for code in INVENTORY_COMPONENT_CODES):
        gaps.append({
            "code": "inventory_ledger_missing",
            "fields": ["inventory"],
            "message": "存在库存流水，但总账没有存货类科目分录",
            "next_action": "先补记采购入库或销售出库凭证，再出报表",
        })
    return gaps


def _attach_reconciliation(
    result: dict,
    db: Any,
    snapshot: LedgerSnapshot,
    fields: List[Field],
    report_type: str,
    source_mode: str,
    *,
    confirmed_classification_only: bool = False,
) -> None:
    """把独立对账结果挂到 `_reconciliation`；恒按 invoice 口径取值。

    请求口径可以切到 ledger/both，但对账载荷不能跟着漂：两条路径的差额
    必须永远在同一个口径下解释。无法独立验证的字段由 ReportReconciliation
    标 skipped 并写原因，不在这里补值。
    """
    recon_values = values_for_reconcile(result, fields)
    if source_mode != ReportSourceMode.INVOICE:
        recon_values = values_for_reconcile(
            ReportEngine(confirmed_classification_only=confirmed_classification_only).execute(
                fields, snapshot, source_mode=ReportSourceMode.INVOICE),
            fields,
        )
    result["_reconciliation"] = ReportReconciliation(
        db, snapshot, report_type=report_type,
    ).reconcile(
        fields, recon_values, source_mode=ReportSourceMode.INVOICE,
    ).to_dict()


def read_definition(
    db: Any,
    account_id: int,
    fields: List[Field],
    window: StatementWindow,
    *,
    trace: bool = False,
    source_mode: str = ReportSourceMode.INVOICE,
    confirmed_classification_only: bool = False,
    snapshot: LedgerSnapshot | None = None,
) -> dict:
    """低层入口：按给定定义与窗口执行，调用方自带账本缺口策略。

    会小企模板需要多窗口（期末 / 年初 / 本期 / 上年）时用这个入口；
    本模块不替它固化窗口，也不在这里做 `require_ledger_for_reports`——
    cwbb、预检、税务核对各有自己的显式缺口形态。

    `snapshot` 只给已持有同一窗口快照的内部生成器复用；普通调用方不传，
    由入口按 `window` 构造。
    """
    result, _snapshot = _execute(
        db, account_id, fields, window, trace=trace, source_mode=source_mode,
        confirmed_classification_only=confirmed_classification_only, snapshot=snapshot)
    return result


@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
@reads(Invoice.tax_amount_l1)
@reads(Invoice.amount_with_tax_l1)
@reads(Invoice.certification_status_l3)
def read_balance_sheet(
    db: Any,
    account_id: int,
    as_of: Any,
    *,
    trace: bool = False,
    reconcile: bool = False,
    source_mode: str = ReportSourceMode.INVOICE,
) -> dict:
    """资产负债表：截止日 `as_of` 的时点报表。"""
    from reports.definitions.balance_sheet import BALANCE_SHEET

    _validate_source_mode(source_mode)
    require_ledger_for_reports(db, account_id)
    window = StatementWindow(bs_cutoff=_as_datetime(as_of, day_end=True))
    result, snapshot = _execute(
        db, account_id, BALANCE_SHEET, window, trace=trace, source_mode=source_mode)

    # 平衡读数的两个金额键缺键即抛 TRUTH_SOURCE_FIELD_MISSING，不折 0——
    # 折 0 会让界面拿到 balanced=True 的假结论。
    ta_raw = require_report_field(result, "total_assets", "资产负债表资产总计")
    tle_raw = require_report_field(
        result, "total_liabilities_and_equity", "资产负债表负债与权益合计")
    # trace 与 BOTH 口径下引擎返回 {"value": ...} 嵌套读数，其余口径返回标量。
    nested_readings = trace or source_mode == ReportSourceMode.BOTH
    total_assets = ta_raw["value"] if nested_readings else ta_raw
    total_liabilities_and_equity = tle_raw["value"] if nested_readings else tle_raw
    diff = (to_decimal(total_assets) - to_decimal(total_liabilities_and_equity)).quantize(
        Q2, rounding=ROUND_HALF_UP)
    result["balanced"] = abs(diff) < MONEY_TOLERANCE

    gaps = _collect_statement_gaps(snapshot)
    if gaps:
        result["_gaps"] = gaps

    if reconcile:
        _attach_reconciliation(
            result, db, snapshot, BALANCE_SHEET, "balance_sheet", source_mode)
    return result


@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
def _ledger_independent_profit(db: Any, snapshot: "LedgerSnapshot",
                               start_dt: datetime, end_dt: datetime):
    """独立 SQL 重算利润总额；保留模块级可替换点供测试模拟两路不一致。"""
    return independent_ledger_profit(db, snapshot.ledger, start_dt, end_dt)


@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
@reads(BankTransaction.amount_l1)
def read_income_statement(
    db: Any,
    account_id: int,
    start_date: Any,
    end_date: Any,
    *,
    trace: bool = False,
    reconcile: bool = False,
    source_mode: str = ReportSourceMode.INVOICE,
    require_ledger: bool = True,
) -> dict:
    """利润表：`start_date` 至 `end_date` 的期间报表。

    `require_ledger=False` 只给已有自己缺口形态的消费者（税务核对、报表 trace）：
    总账未初始化时它们要返回 no_data / 空结构，而不是把 409 甩给用户；会计向导
    不在此列——新账套必须显式报 LEDGER_NOT_INITIALIZED（AP-7.3）。
    """
    from reports.definitions.income_statement import INCOME_STATEMENT

    _validate_source_mode(source_mode)
    if require_ledger:
        require_ledger_for_reports(db, account_id)
    start = _as_datetime(start_date, day_end=False)
    end = _as_datetime(end_date, day_end=True)
    window = StatementWindow(bs_cutoff=end, period_start=start, period_end=end)
    result, snapshot = _execute(
        db, account_id, INCOME_STATEMENT, window, trace=trace, source_mode=source_mode)
    # 利润总额硬校验（旧利润表生成器同款 INCOME_STATEMENT_INVALID 闸门）：
    # 快照内存聚合与 SQL 直查是两条独立路径，差异超容差必须阻断，不得静默出数。
    if snapshot.ledger is not None:
        raw_profit = result["gross_profit_total"]
        # trace=True 或 source_mode=both 时引擎输出 {"value": ...}，取内层读数
        if isinstance(raw_profit, dict):
            raw_profit = raw_profit["value"]
        report_profit = to_decimal(raw_profit).quantize(
            Q2, rounding=ROUND_HALF_UP)
        ledger_profit = _ledger_independent_profit(db, snapshot, start, end)
        diff = (report_profit - ledger_profit).quantize(Q2, rounding=ROUND_HALF_UP)
        if abs(diff) > MONEY_TOLERANCE:
            raise BusinessError(
                code=ErrorCode.INCOME_STATEMENT_INVALID,
                data={
                    "report_profit": float(report_profit),
                    "ledger_independent_profit": float(ledger_profit),
                    "diff": float(diff),
                    "period": f"{start_date} 至 {end_date}",
                },
            )
    if reconcile:
        _attach_reconciliation(
            result, db, snapshot, INCOME_STATEMENT, "income_statement", source_mode)
    return result


@reads(BankTransaction.amount_l1)
@reads(CashFlowTransaction.amount_l1)
@reads(OpeningBalance.cash_balance_l1)
@reads(OpeningBalance.bank_balance_l1)
def read_cash_flow_statement(
    db: Any,
    account_id: int,
    start_date: Any,
    end_date: Any,
    *,
    require_ledger: bool = True,
) -> dict:
    """现金流量表生产读入口：返回既有 `/cash-flows/statement` 的形状。

    金额由 DSL 的 `CASH_FLOW` 定义按确认分类执行；差额、未确认分类与逐笔来源
    由 `cash_flow_credibility` 在同一快照上产出。这是 legacy CF 生成器的替代，
    出口键名不变，路由/会计检查/trace 不需要改消费侧。
    """
    from reports.cash_flow_credibility import cash_flow_credibility, cash_flow_values
    from reports.cash_flow_lines import CASH_FLOW_ITEMS
    from reports.definitions.cash_flow import CASH_FLOW

    if require_ledger:
        require_ledger_for_reports(db, account_id)
    start = _as_datetime(start_date, day_end=False)
    end = _as_datetime(end_date, day_end=True)
    window = StatementWindow(bs_cutoff=end, period_start=start, period_end=end)
    raw, snapshot = _execute(
        db, account_id, CASH_FLOW, window, trace=False,
        source_mode=ReportSourceMode.INVOICE, confirmed_classification_only=True)
    values = cash_flow_values(snapshot, values=raw)

    def amount(key: str):
        return to_decimal(require_report_field(values, key, f"现金流量表 {key}")).quantize(
            Q2, rounding=ROUND_HALF_UP)

    net_cash_flow = amount("net_cash_flow")
    beginning_cash = amount("beginning_cash")
    credibility = cash_flow_credibility(
        snapshot, net_cash_flow, beginning_cash=beginning_cash)
    return {
        "period": f"{start.strftime('%Y-%m-%d')} 至 {end.strftime('%Y-%m-%d')}",
        "operating_activities": {
            "inflows": amount("operating_inflows"),
            "outflows": -amount("operating_outflows"),
            "net": amount("net_operating"),
        },
        "investing_activities": {
            "inflows": amount("investing_inflows"),
            "outflows": -amount("investing_outflows"),
            "net": amount("net_investing"),
        },
        "financing_activities": {
            "inflows": amount("financing_inflows"),
            "outflows": -amount("financing_outflows"),
            "net": amount("net_financing"),
        },
        "net_cash_flow": net_cash_flow,
        "beginning_cash_balance": beginning_cash,
        "ending_cash_balance": amount("ending_cash"),
        "cash_balance_diff": credibility["cash_balance_diff"],
        "classification_issues": credibility["classification_issues"],
        "detail_sources": credibility["detail_sources"],
        "cf_details": {
            item.code: amount(item.code)
            for item in CASH_FLOW_ITEMS if item.classifiable and item.code in values
        },
    }


@reads(BankTransaction.amount_l1)
@reads(CashFlowTransaction.amount_l1)
@reads(OpeningBalance.cash_balance_l1)
@reads(OpeningBalance.bank_balance_l1)
def read_cash_flow(
    db: Any,
    account_id: int,
    start_date: Any,
    end_date: Any,
    *,
    trace: bool = False,
    reconcile: bool = False,
    source_mode: str = ReportSourceMode.INVOICE,
    confirmed_classification_only: bool = False,
) -> dict:
    """现金流量表：期间报表；分类只认已确认时传 `confirmed_classification_only=True`。"""
    from reports.definitions.cash_flow import CASH_FLOW

    _validate_source_mode(source_mode)
    require_ledger_for_reports(db, account_id)
    start = _as_datetime(start_date, day_end=False)
    end = _as_datetime(end_date, day_end=True)
    window = StatementWindow(bs_cutoff=end, period_start=start, period_end=end)
    result, snapshot = _execute(
        db, account_id, CASH_FLOW, window, trace=trace, source_mode=source_mode,
        confirmed_classification_only=confirmed_classification_only)
    if reconcile:
        _attach_reconciliation(
            result, db, snapshot, CASH_FLOW, EntityType.CASH_FLOW.value, source_mode,
            confirmed_classification_only=confirmed_classification_only)
    return result
