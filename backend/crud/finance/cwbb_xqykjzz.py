"""小企业会计准则财务报表（会小企01/02/03表）模板对接

将报表 DSL 的字段映射到税务申报模板行次，供前端展示和 .xls 导出使用。
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from sqlalchemy.orm import Session

from utils import _d, Q2, end_of_day
from utils.price import ROUND_HALF_UP
from utils.period import quarter_end_date, quarter_of_date, quarter_start_date
from reports.dsl import Formula
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.cash_flow_credibility import cash_flow_credibility
from reports.cwbb_lines import (
    BS_SOURCE_DEFAULT,
    CWBB_BALANCE_SHEET_LINES,
    CWBB_CASH_FLOW_LINES,
    CWBB_INCOME_STATEMENT_LINES,
    IS_SOURCE_DEFAULT,
)
from reports.inventory import negative_stock_warnings
from reports.reconcile import ReportReconciliation, ReconciliationResult, values_for_reconcile
from enums import ReportSourceMode
from ._snapshot import LedgerSnapshot
from .income_statement_credibility import income_statement_credibility
from schemas.financial_report import parse_report_selection
from services.report_identity import report_fingerprint
from services.report_statements import StatementWindow, read_definition
from account_codes import ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, ACCOUNT_NAME_BY_CODE, APPENDIX_UNSEEDED_LABELS
from models_finance import LedgerAccount
from operation_result import EntityType


ReportType = Literal["monthly", "quarterly", "annual"]

# 官方表样固有无取数行（行次存在、系统没有任何对应科目或取数键）的统一来源说明。
# 文案说的是行次归属与「本系统没有这个事实」，不写死行号、不声称金额为 0。
OFFICIAL_FIXED_ROW_SOURCE = "官方表样固有行次，本系统没有对应科目，本行不适用"


def _last_day_of_month(d: datetime) -> datetime:
    if d.month == 12:
        return d.replace(year=d.year + 1, month=1, day=1) - timedelta(days=1)
    return d.replace(month=d.month + 1, day=1) - timedelta(days=1)


def _quarter_start_end(d: datetime):
    """所在季度的起止；沿用入参时间分量，与原实现逐值一致。"""
    quarter = quarter_of_date(d)
    start = d.replace(month=quarter_start_date(d.year, quarter).month, day=1)
    end_date = quarter_end_date(d.year, quarter)
    return start, d.replace(month=end_date.month, day=end_date.day)


def _derive_periods(report_type: ReportType, date_str: str):
    d = datetime.strptime(date_str, "%Y-%m-%d")
    year_start = d.replace(month=1, day=1)
    year_end = d.replace(month=12, day=31)
    prior_year_start = year_start.replace(year=d.year - 1)
    prior_year_end = year_end.replace(year=d.year - 1)

    if report_type == "monthly":
        period_start = d.replace(day=1)
        period_end = _last_day_of_month(d)
    elif report_type == "quarterly":
        period_start, period_end = _quarter_start_end(d)
    else:  # annual
        period_start = year_start
        period_end = year_end

    return {
        "period_start": period_start.strftime("%Y-%m-%d"),
        "period_end": period_end.strftime("%Y-%m-%d"),
        "year_start": year_start.strftime("%Y-%m-%d"),
        "year_end": year_end.strftime("%Y-%m-%d"),
        "prior_year_start": prior_year_start.strftime("%Y-%m-%d"),
        "prior_year_end": prior_year_end.strftime("%Y-%m-%d"),
    }


def _fmt(v) -> float:
    return float(_d(v).quantize(Q2, rounding=ROUND_HALF_UP))


def _ledger_account_codes(db: Session, snapshot: LedgerSnapshot) -> set:
    """本账套实际建账的科目编码集合；尚未建账时为空集（ledger_missing 分支另行兜住）。"""
    ledger = snapshot.ledger
    if ledger is None:
        return set()
    return {code for (code,) in db.query(LedgerAccount.code).filter(
        LedgerAccount.ledger_id == ledger.id).all()}


def _source_account_codes(source, field_map: dict, seen: set):
    """从字段取数声明读出引用的总账科目编码；结构上解析不出科目时返回 None。

    只走「科目编码」类公式（CUM_*/PERIOD_NET/COMPOSITE/DUAL_SOURCE/SUM_FIELDS）；
    TAX_BASE_PROFIT/OPENING/CLASSIFIED_SUM 等没有科目声明，返回 None 表示不能据此
    断言「本账套没有这个事实」。键↔科目对应只活在 BALANCE_SHEET 定义里，这里
    不重抄第二份。
    """
    if id(source) in seen:
        return []
    seen.add(id(source))
    formula = source.formula
    if formula == Formula.COMPOSITE:
        return [code for part in source.parts for code in part.codes]
    if formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT, Formula.PERIOD_NET):
        return list(source.codes)
    if formula == Formula.DUAL_SOURCE:
        codes = []
        for sub in (source.primary, source.secondary):
            if sub is not None:
                sub_codes = _source_account_codes(sub, field_map, seen)
                if sub_codes is None:
                    return None
                codes.extend(sub_codes)
        return codes
    if formula == Formula.SUM_FIELDS:
        codes = []
        for dep in source.deps:
            dep_field = field_map.get(dep)
            if dep_field is None:
                return None
            dep_codes = _source_account_codes(dep_field.source, field_map, seen)
            if dep_codes is None:
                return None
            codes.extend(dep_codes)
        return codes
    return None


def _bs_line_applicability(bs_line, field_map: dict, ledger_codes: set):
    """底稿行的适用性判定（#248 D1 第四态）。

    返回 (applicable, source_note)：
    - 无 dsl_keys：官方表样固有无取数行 → 不适用；
    - 有 dsl_keys 且每个键都解析得出科目声明、且引用科目全部不在本账套 →
      不适用（「没有这个事实」，不是「这个事实是零」）；
    - 其余 → 适用（有科目声明，或结构上无法断言没有）。
    """
    if not bs_line.dsl_keys:
        return False, OFFICIAL_FIXED_ROW_SOURCE
    all_codes = []
    for key in bs_line.dsl_keys:
        field = field_map.get(key)
        if field is None:
            return True, ""
        codes = _source_account_codes(field.source, field_map, set())
        if codes is None or not codes:
            return True, ""
        all_codes.extend(codes)
    unique_codes = list(dict.fromkeys(all_codes))
    if any(code in ledger_codes for code in unique_codes):
        # 任一被引科目在账套里存在，行就有事实可取；缺的那部分由逐笔来源与警告通道暴露
        return True, ""
    names = {**ACCOUNT_NAME_BY_CODE, **APPENDIX_UNSEEDED_LABELS}
    listing = "、".join(f"{code}（{names.get(code, code)}）" for code in unique_codes)
    return False, f"本账套未配置科目{listing}，没有这个事实，本行不适用"


def generate_cwbb_xqykjzz(
    db: Session,
    account_id: int,
    report_type: ReportType,
    date: str,
    account,
    *,
    include_reconciliation: bool = False,
):
    """生成小企业会计准则财务报表（月季报/年报）模板数据

    Args:
        db: 数据库会话
        account_id: 账本ID
        report_type: monthly / quarterly / annual
        date: 报表日期（资产负债表期末日期，同时也是利润表/现金流量表期间终点）
        account: Account ORM 对象，用于读取纳税人信息
    """
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.definitions.cash_flow import CASH_FLOW

    selection = parse_report_selection({'report_type': report_type, 'date': date})
    periods = _derive_periods(selection.report_type, selection.date.isoformat())
    end_date = periods["period_end"]
    start_date = periods["period_start"]
    year_start = periods["year_start"]
    prior_start = periods["prior_year_start"]
    prior_end = periods["prior_year_end"]

    # 期末资产负债表（DSL 报表引擎）
    end_dt = end_of_day(datetime.strptime(end_date, "%Y-%m-%d"))
    opening_dt = datetime.strptime(year_start, '%Y-%m-%d')
    period_start_dt = datetime.strptime(start_date, '%Y-%m-%d')
    prior_start_dt = datetime.strptime(prior_start, '%Y-%m-%d')
    prior_end_dt = end_of_day(datetime.strptime(prior_end, '%Y-%m-%d'))
    def _read(fields, snapshot, *, trace=False, confirmed_only=False):
        """已持有快照时复用同一份凭证行；窗口从快照反推。"""
        return read_definition(
            db, account_id, fields, StatementWindow.from_snapshot(snapshot),
            trace=trace, confirmed_classification_only=confirmed_only,
            snapshot=snapshot)

    sn_end = LedgerSnapshot(db, account_id, bs_cutoff=end_dt,
                            period_start=opening_dt, period_end=end_dt)
    sn_start = sn_end.opening_view
    bs_end_trace = _read(BALANCE_SHEET, sn_end.balance_sheet_view(), trace=True)
    bs_start_trace = _read(BALANCE_SHEET, sn_start, trace=True)
    bs_end = {key: entry['value'] for key, entry in bs_end_trace.items()}
    bs_start = {key: entry['value'] for key, entry in bs_start_trace.items()}
    issues = []

    # 旧期初只有存货总额，1405是历史入账默认，不能据此声称用户已确认都是商品。
    # 存货其中行（10-13）排除未分类历史期初：取数键对应的科目编码从 BALANCE_SHEET
    # 定义读出，键↔科目对应不在这里重抄第二份（唯一真相源 reports/cwbb_lines.py）。
    opening_excluded_codes = {}
    for bs_line in CWBB_BALANCE_SHEET_LINES:
        if bs_line.exclude_opening:
            field = next(f for f in BALANCE_SHEET if f.key == bs_line.dsl_keys[0])
            opening_excluded_codes[bs_line.dsl_keys[0]] = field.source.codes[0]
    inventory_line = next(line for line in CWBB_BALANCE_SHEET_LINES if line.dsl_keys == ('inventory',))
    inventory_gaps = {}
    for label, column, snapshot, values in [('期末', 'end', sn_end, bs_end), ('年初', 'start', sn_start, bs_start)]:
        classified = Decimal('0')
        for key, code in opening_excluded_codes.items():
            # 前缀聚合（#248 D2）：与引擎的存货其中行取数同口径，分录记在
            # 4-2-2 子科目上时父行不得被覆盖回静默 0；期初排除口径不变。
            d, c = snapshot.per_dc_prefix(code, datetime.min, snapshot.cutoff, exclude=frozenset({EntityType.OPENING_BALANCE.value}))
            values[key] = d - c
            classified += d - c
        # @verifies: 资产负债表存货总额 对 材料/商品/在制/周转材料四类之和。
        # 差值是「尚缺分类依据」的缺口读数，不派生新金额；合进引擎就变成自证，故留在读侧。
        gap = (_d(values['inventory']) - classified).quantize(Q2, rounding=ROUND_HALF_UP)
        inventory_gaps[label] = gap
        if gap:
            issues.append({'code': 'inventory_classification_missing', 'item': label + '存货分类',
                'statement': 'balance_sheet', 'line_no': inventory_line.line_no, 'column': column + '_amount',
                'amount': str(gap), 'message': f'{label}存货有{gap}元尚缺材料/商品分类依据，请核对期初或原业务，不按名称猜分拆'})

    # D4 警告通道：库存流水里净数量≤0 且成本≠0 的商品不进估值，必须显式报警。
    # 与 stock_value 共用聚合与排除判据；没有警告输出的同路径视为未修。
    issues.extend(negative_stock_warnings(sn_end))

    is_cumulative = _read(INCOME_STATEMENT, sn_end)
    is_cumulative_credibility = income_statement_credibility(sn_end, is_cumulative)
    # 现金流量表只认「确认分类」：推断出来的分类不入金额，未确认流水由
    # classification_issues 显式暴露。与可信度模块、底稿行取数同一口径。
    cf_cumulative = _read(CASH_FLOW, sn_end, confirmed_only=True)
    cf_cumulative_credibility = cash_flow_credibility(
        sn_end, cf_cumulative, ledger_ending=bs_end['monetary_funds'])

    if report_type == 'annual':
        sn_period = sn_end
        is_period = is_cumulative
        is_period_credibility = is_cumulative_credibility
        cf_period = cf_cumulative
        cf_period_credibility = cf_cumulative_credibility
    else:
        sn_period = LedgerSnapshot(db, account_id, bs_cutoff=end_dt,
                                   period_start=period_start_dt, period_end=end_dt)
        is_period = _read(INCOME_STATEMENT, sn_period)
        is_period_credibility = income_statement_credibility(sn_period, is_period)
        cf_period = _read(CASH_FLOW, sn_period, confirmed_only=True)
        cf_period_credibility = cash_flow_credibility(
            sn_period, cf_period, ledger_ending=bs_end['monetary_funds'])

    sn_prior = LedgerSnapshot(db, account_id, bs_cutoff=prior_end_dt,
                              period_start=prior_start_dt, period_end=prior_end_dt)
    prior_ending = _read(
        BALANCE_SHEET, sn_prior.balance_sheet_view())['monetary_funds']
    is_prior = _read(INCOME_STATEMENT, sn_prior)
    is_prior_credibility = income_statement_credibility(sn_prior, is_prior)
    cf_prior = _read(CASH_FLOW, sn_prior, confirmed_only=True)
    cf_prior_credibility = cash_flow_credibility(sn_prior, cf_prior, ledger_ending=prior_ending)

    def _bs_amount(data, line):
        """底稿资产负债表行取数：多键求和；display_abs 是官方表样展示口径（第19行）。"""
        value = sum((_d(data.get(k, 0)) for k in line.dsl_keys), Decimal('0'))
        return abs(value) if line.display_abs else value

    def _bs_sources(trace, line):
        entries = [entry for key in line.dsl_keys for entry in trace.get(key, {}).get('contributions', [])
                   if not line.exclude_opening or entry.get('source_model') != EntityType.OPENING_BALANCE.value]
        return [entry for index, entry in enumerate(entries) if entry not in entries[:index]]

    # 资产负债表（会小企01表）——行次↔DSL 字段对应来自映射表，不在拼装循环里散写
    balance_sheet = [{
        "line_no": line.line_no,
        "name": line.name,
        "end_amount": _fmt(_bs_amount(bs_end, line)),
        "start_amount": _fmt(_bs_amount(bs_start, line)),
        'end_sources': _bs_sources(bs_end_trace, line),
        'start_sources': _bs_sources(bs_start_trace, line),
    } for line in CWBB_BALANCE_SHEET_LINES]

    # 第四态（#248 D1）：「本账套没有这个事实」的行金额置 None、状态 not_applicable，
    # 与「这个事实是零」（金额 0.00、known）分开呈现；适用性由科目存在性实际查询驱动。
    bs_fields_by_key = {f.key: f for f in BALANCE_SHEET}
    ledger_codes = _ledger_account_codes(db, sn_end)
    bs_applicability = {line.line_no: _bs_line_applicability(line, bs_fields_by_key, ledger_codes)
                        for line in CWBB_BALANCE_SHEET_LINES}

    def _dsl_amount(data, line):
        value = sum((_d(data.get(key, 0)) for key in line.dsl_keys), Decimal('0'))
        return -value if getattr(line, 'display_negate', False) else value

    # 利润表（会小企02表）——行次↔DSL 字段对应来自映射表
    income_statement = [{
        "line_no": line.line_no,
        "name": line.name,
        "period_amount": _fmt(_dsl_amount(is_period, line)),
        "cumulative_amount": _fmt(_dsl_amount(is_cumulative, line)),
        "prior_amount": _fmt(_dsl_amount(is_prior, line)),
    } for line in CWBB_INCOME_STATEMENT_LINES]
    for line, row in zip(CWBB_INCOME_STATEMENT_LINES, income_statement):
        if not line.dsl_keys:
            # 官方表样固有无取数行：没有这个事实，呈现为不适用而不是 0.00
            row['source'] = OFFICIAL_FIXED_ROW_SOURCE
            for column in ('period', 'cumulative', 'prior'):
                row[column + '_amount'] = None
                row[column + '_status'] = 'not_applicable'
            continue
        row['source'] = line.source_note or IS_SOURCE_DEFAULT
        if line.financial_detail_moves:
            for column, source in [('period', is_period_credibility), ('cumulative', is_cumulative_credibility), ('prior', is_prior_credibility)]:
                row[column + '_move_ids'] = source['financial_detail_move_ids']

    # 现金流量表（会小企03表）——按 CF01~CF19 明细项目取数，其余为计算项
    cash_flow_statement = [{
        "line_no": line.line_no,
        "name": line.name,
        "period_amount": _fmt(_dsl_amount(cf_period, line)),
        "cumulative_amount": _fmt(_dsl_amount(cf_cumulative, line)),
        "prior_amount": _fmt(_dsl_amount(cf_prior, line)),
    } for line in CWBB_CASH_FLOW_LINES]

    for bs_line, item in zip(CWBB_BALANCE_SHEET_LINES, balance_sheet):
        applicable, not_applicable_note = bs_applicability[bs_line.line_no]
        if not applicable:
            item['source'] = not_applicable_note
            for column in ('end', 'start'):
                item[column + '_status'] = 'not_applicable'
                item[column + '_amount'] = None
                item[column + '_sources'] = []
            continue
        item['source'] = bs_line.source_note or BS_SOURCE_DEFAULT
        for column, label in [('end', '期末'), ('start', '年初')]:
            item[column + '_status'] = 'known'
            # 存货缺分类依据只可能落在原材料/在产品/库存商品三行；不适用行（如未建账
            # 的周转材料）已由第四态呈现，标成待确认会逼用户去"确认"一个不会有数的行。
            if bs_line.inventory_gap_pending and inventory_gaps[label]:
                item[column + '_status'] = 'pending'
                if item[column + '_amount'] == 0:
                    item[column + '_amount'] = None

    # 勾稽口径（bigboss 2026-11-06 拍板）：不适用空档在合计恒等式里按 0 参与求和，
    # 数值恒等式语义不变；但合计行的来源说明必须列明哪几行因不适用按 0 处理。
    # 存货其中行 = 映射表声明 exclude_opening 的行（10-13），合计行为第 9 行存货。
    exempt_components = [line for line in CWBB_BALANCE_SHEET_LINES
                         if line.exclude_opening and not bs_applicability[line.line_no][0]]
    if exempt_components:
        inventory_item = next(item for item in balance_sheet if item['line_no'] == inventory_line.line_no)
        listing = "、".join(f"第{line.line_no}行{line.name}" for line in exempt_components)
        inventory_item['source'] += f"；{listing}本账套未配置对应科目，不适用，按0计入本行合计"
    is_values = {'period': is_period, 'cumulative': is_cumulative, 'prior': is_prior}
    for column, label, source in [('period', '本期', is_period_credibility), ('cumulative', '本年累计', is_cumulative_credibility), ('prior', '上年', is_prior_credibility)]:
        values = is_values[column]
        if (report_type == 'annual' and column == 'period') or (report_type != 'annual' and column == 'prior'):
            continue
        for code, lines, title in [(ADMINISTRATIVE_EXPENSES, (15, 16, 17), '管理费用'), (SELLING_EXPENSES, (12, 13), '销售费用')]:
            unknown = source['expense_unknown'][code]
            if unknown:
                # 定位挂首个待确认其中行（销售 12-13、管理 15-17），与下方 pending 循环同口径
                issues.append({'code': 'expense_detail_classification_missing', 'item': label + title + '明细',
                    'statement': 'income_statement', 'line_no': lines[0], 'column': column + '_amount',
                    'amount': None, 'sources': unknown, 'message': f'{label}{title}有未细分的凭证来源，相关其中项待确认'})
                for row in income_statement:
                    if row['line_no'] in lines:
                        row[column + '_status'] = 'pending'
                        if row[column + '_amount'] == 0:
                            row[column + '_amount'] = None
        if source.get('financial_unclassified'):
            # 定位挂其中：利息费用（19）而不是父行财务费用（18）：未分类来源不能当作利息，
            # 待确认的是其中项本身，与下方 pending 行一致。
            interest = next(row for row in income_statement if row['line_no'] == 19)
            issues.append({'code': 'financial_classification_missing', 'item': label + '财务费用明细',
                'statement': 'income_statement', 'line_no': interest['line_no'], 'column': column + '_amount',
                'amount': str(source['financial_unclassified']), 'message': f'{label}财务费用还有未分类来源，不能全部当作利息'})
            interest[column + '_status'] = 'pending'
            if interest[column + '_amount'] == 0:
                interest[column + '_amount'] = None
        # 营业外收入明细：只有汇总来源时待确认；其中项是政府补助（23），定位挂其中项行。
        non_operating_income = _d(values['non_operating_income'])
        if non_operating_income:
            subsidy = next(row for row in income_statement if row['line_no'] == 23)
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '营业外收入明细',
                'statement': 'income_statement', 'line_no': subsidy['line_no'], 'column': column + '_amount',
                'amount': str(non_operating_income), 'message': f'{label}营业外收入只有汇总来源，明细待确认，不能填0或根据摘要猜分类'})
            subsidy[column + '_amount'] = None
            subsidy[column + '_status'] = 'pending'

        # 营业外支出其中项（25-28）：6701 的细分仍未确认；第29行走独立分类，不跟着一起清零。
        unclassified = source.get('non_operating_expense_unclassified') or []
        other = _d(values['non_operating_expense']) - _d(values['tax_late_fee'])
        other_detail_lines = (25, 26, 27, 28)
        if other or unclassified:
            # 定位挂首个待确认其中行（坏账损失 25），与下方 pending 循环同口径
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '营业外支出明细',
                'statement': 'income_statement', 'line_no': other_detail_lines[0], 'column': column + '_amount',
                'amount': str(other),
                'sources': unclassified,
                'message': f'{label}营业外支出其他项目无法细分到坏账/自然灾害等其中项，明细待确认；税收滞纳金单独按 6711 来源判断'})
            for row in income_statement:
                if row['line_no'] in other_detail_lines:
                    row[column + '_amount'] = None
                    row[column + '_status'] = 'pending'
        late_fee_row = next(row for row in income_statement if row['line_no'] == 29)
        if unclassified:
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '税收滞纳金',
                'statement': 'income_statement', 'line_no': late_fee_row['line_no'], 'column': column + '_amount',
                'amount': None, 'sources': unclassified,
                'message': f'{label}营业外支出含未分类来源，不能把 6711 全部余额当滞纳金；请核对凭证来源、个人垫付业务性质和历史分类，来源不清显示待确认'})
            late_fee_row[column + '_amount'] = None
            late_fee_row[column + '_status'] = 'pending'
        else:
            late_fee_row[column + '_status'] = 'known'
    for column, label, source in [('period', '本期', cf_period_credibility), ('cumulative', '本年累计', cf_cumulative_credibility), ('prior', '上年', cf_prior_credibility)]:
        if (report_type == 'annual' and column == 'period') or (report_type != 'annual' and column == 'prior'):
            continue
        if source['cash_balance_diff']:
            # 定位挂现金净增加额行（20）：期末与独立账面不平是全表性差异，表内汇总行表达
            issues.append({'code': 'cash_flow_unbalanced', 'item': label + '现金流量表',
                'statement': 'cash_flow_statement', 'line_no': 20, 'column': column + '_amount',
                'amount': str(source['cash_balance_diff']), 'message': f'{label}现金流期末与独立账面货币资金不一致，请核对现金流水来源'})
        if source['classification_issues']:
            # 无具体行：待确认覆盖除 20-22 外全部现金流行，定位挂虚拟第 0 行
            issues.append({'code': 'cash_flow_classification_missing', 'item': label + '现金流分类',
                'statement': 'cash_flow_statement', 'line_no': 0, 'column': column + '_amount',
                'amount': None,
                'sources': source['classification_issues'], 'message': f'{label}存在缺少正式细分的现金流水，请核对来源，不能按摘要或活动大类猜行次'})
            for row in cash_flow_statement:
                if row['line_no'] not in (20, 21, 22):
                    row[column + '_status'] = 'pending'
                    row[column + '_amount'] = None
        for line, row in zip(CWBB_CASH_FLOW_LINES, cash_flow_statement):
            # 明细行的来源查表用映射表声明的项目码，不从行号反推。
            row[column + '_sources'] = source['detail_sources'].get(line.code, [])
    for label, column, values in [('期末', 'end', bs_end), ('年初', 'start', bs_start)]:
        # @verifies: 总资产 对 总负债和所有者权益（AS-01 借贷平衡在报表侧的读数）。
        # 差值非零即出 balance_sheet_unbalanced 提示；这是校验不是派生，不许下沉引擎。
        diff = (_d(values['total_assets']) - _d(values['total_liabilities_and_equity'])).quantize(Q2, rounding=ROUND_HALF_UP)
        if diff:
            # 定位挂负债和所有者权益总计行（53）：平衡差在总计恒等式上读出
            issues.append({'code': 'balance_sheet_unbalanced', 'item': label + '资产负债表',
                'statement': 'balance_sheet', 'line_no': 53, 'column': column + '_amount',
                'amount': str(diff),
                'message': f'{label}资产与负债权益相差{diff}元，请按正式业务核实，不改费用凑平'})
    if sn_end.ledger is None:
        # 无具体行/列：缺账簿影响全表，定位挂虚拟第 0 行；列固定期末，
        # 与预检对无列前缀 item 的旧兜底解析结果一致，警告键不变。
        issues.append({'code': 'ledger_missing', 'item': '会计账簿',
            'statement': 'balance_sheet', 'line_no': 0, 'column': 'end_amount',
            'amount': None,
            'message': '尚未建立会计账簿，账面金额未知，不能当作0或导出为已核对报表'})
        for item in balance_sheet:
            for column in ('end', 'start'):
                item[column + '_amount'] = None
                item[column + '_status'] = 'pending'
        for item in income_statement + cash_flow_statement:
            for column in ('period', 'cumulative', 'prior'):
                item[column + '_amount'] = None

    from services.business_readiness import business_precheck
    issues.extend(business_precheck(db, account_id, datetime.strptime(end_date, "%Y-%m-%d").date()))

    report = {
        'account_id': account_id,
        "report_type": report_type,
        "taxpayer_id": (account.taxpayer_id_l1 or "") if account else "",
        "taxpayer_name": (account.taxpayer_name_l1 or account.name or "") if account else "",
        "period_start": start_date,
        "period_end": end_date,
        'periods': periods,
        "balance_sheet": balance_sheet,
        "income_statement": income_statement,
        "cash_flow_statement": cash_flow_statement,
        'precheck': {'ready': not issues, 'issues': issues},
    }
    from services.report_metrics import asset_quarter_metrics
    report['asset_quarters'] = asset_quarter_metrics(db, account_id, end_date)
    report['prepared_fingerprint'] = report_fingerprint(report)
    if include_reconciliation:
        # Read-only sidecar for this GET. The export/save/current-report path
        # defaults to False; no report amount, snapshot or fingerprint changes.
        # Independent SQL does not yet implement opening_at's special
        # same-day opening-voucher-only rule. Do not compare unlike windows.
        def reconcile_window(statement, fields, snapshot, values):
            engine_values = values_for_reconcile(values, fields)
            expected = {field.key for field in fields if field.label is not None}
            reason = None
            if snapshot.ledger is None:
                reason = '账簿尚未初始化，不能独立核对'
            elif snapshot.opening_at is not None:
                reason = '现有独立核对不支持年初仅正式期初凭证的窗口'
            elif not expected <= set(engine_values):
                reason = '底层取数缺少字段，不能按零补齐'
            if reason:
                result = ReconciliationResult(report_type=statement, fields=[]).to_dict()
                result['unverified_reason'] = reason
            else:
                result = ReportReconciliation(db, snapshot, report_type=statement).reconcile(
                    fields, engine_values, source_mode=ReportSourceMode.INVOICE).to_dict()
            return result

        # Use exactly the same *unmodified* DSL source values and snapshots
        # the report uses, not rounded/remapped template line amounts. The
        # template's additional row transformations remain covered by precheck.
        report['_reconciliation'] = {
            'balance_sheet': {
                'end': reconcile_window('balance_sheet', BALANCE_SHEET, sn_end.balance_sheet_view(), bs_end_trace),
                'start': reconcile_window('balance_sheet', BALANCE_SHEET, sn_start, bs_start_trace),
            },
            'income_statement': {
                'period': reconcile_window('income_statement', INCOME_STATEMENT, sn_period, is_period),
                'cumulative': reconcile_window('income_statement', INCOME_STATEMENT, sn_end, is_cumulative),
                'prior': reconcile_window('income_statement', INCOME_STATEMENT, sn_prior, is_prior),
            },
            'cash_flow_statement': {
                'period': reconcile_window('cash_flow_statement', CASH_FLOW, sn_period, cf_period),
                'cumulative': reconcile_window('cash_flow_statement', CASH_FLOW, sn_end, cf_cumulative),
                'prior': reconcile_window('cash_flow_statement', CASH_FLOW, sn_prior, cf_prior),
            },
        }
    return report
