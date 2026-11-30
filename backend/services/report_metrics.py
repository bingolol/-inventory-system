"""固定报表版本的季度资产及四类所得税金额对照，不推定纳税资格。"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.orm import Session

from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET
from utils import _d, Q2, end_of_day
from utils.period import quarter_end_date, quarter_of_date, quarter_start_date


def asset_quarter_metrics(db: Session, account_id: int, report_end: str) -> list[dict]:
    """只读取已经完整结束的季度首末资产，不将月中余额冒充季末。"""
    end = datetime.strptime(report_end, '%Y-%m-%d')
    rows = []
    for quarter in range(1, 5):
        start = datetime.combine(quarter_start_date(end.year, quarter), time.min)
        close = datetime.combine(quarter_end_date(end.year, quarter), time.min)
        if close > end:
            continue
        opening = LedgerSnapshot(db, account_id, bs_cutoff=start, opening_at=start)
        ending = LedgerSnapshot(db, account_id, bs_cutoff=end_of_day(close))
        def assets(snapshot):
            return str(_d(ReportEngine().execute(BALANCE_SHEET, snapshot)['total_assets']).quantize(Q2, rounding=ROUND_HALF_UP)) if snapshot.ledger and snapshot.opening_balance is not None else None
        rows.append({'quarter': quarter, 'period_start': start.strftime('%Y-%m-%d'), 'period_end': close.strftime('%Y-%m-%d'),
            'opening_amount': assets(opening), 'closing_amount': assets(ending),
            'source': '正式账簿季度首末资产合计；时点缺少已登记期初覆盖依据则保持未知'})
    return rows


def _rmb(value, unit: str) -> Decimal | None:
    return (_d(value) * (10000 if unit == '万元' else 1)).quantize(Q2, rounding=ROUND_HALF_UP) if value is not None else None


def review_history_rows(version_snapshot: dict, current: dict, review: dict) -> list[dict]:
    """历史报表核对值展开为 external/saved/current 三列差异。

    只读；万元按 10000 换算为元。保存版本或当期金额缺失时保持 None，不当作 0。
    """
    rows = []
    for value in review.get('values') or []:
        statement, line_no, column = value.get('statement'), value.get('line_no'), value.get('column')
        if value.get('amount') is None:
            continue
        saved_row = next((row for row in version_snapshot.get(statement) or []
                          if row.get('line_no') == line_no), None)
        current_row = next((row for row in current.get(statement) or []
                            if row.get('line_no') == line_no), None)
        if saved_row is None or current_row is None:
            continue
        amount = _rmb(value.get('amount'), value.get('unit'))
        saved = saved_row.get(column)
        now = current_row.get(column)
        rows.append({
            **value,
            'name': saved_row.get('name'),
            'external_amount': str(amount),
            'saved_amount': str(_d(saved).quantize(Q2, rounding=ROUND_HALF_UP)) if saved is not None else None,
            'current_amount': str(_d(now).quantize(Q2, rounding=ROUND_HALF_UP)) if now is not None else None,
            'difference': str((amount - _d(saved)).quantize(Q2, rounding=ROUND_HALF_UP)) if saved is not None else None,
            'current_difference': str((amount - _d(now)).quantize(Q2, rounding=ROUND_HALF_UP)) if now is not None else None,
        })
    return rows


def metric_comparison(snapshot: dict, current: dict, review: dict, paid: str | None) -> dict:
    """逐季、逐口径返回依据及差额，缺属期映射时不伪造账面预缴数。"""
    required = list(range(1, quarter_of_date(date.fromisoformat(snapshot['period_end'])) + 1))
    declared = {row['quarter']: row for row in review.get('asset_quarters', [])}
    saved = {row['quarter']: row for row in snapshot.get('asset_quarters', [])}
    now = {row['quarter']: row for row in current.get('asset_quarters', [])}
    asset_rows = []
    for quarter, values in declared.items():
        for column in ('opening_amount', 'closing_amount'):
            amount = _rmb(values[column], values['unit'])
            old = saved.get(quarter, {}).get(column)
            latest = now.get(quarter, {}).get(column)
            asset_rows.append({'quarter': quarter, 'column': column, 'external_amount': str(amount), 'saved_amount': old,
                'current_amount': latest, 'difference': str((amount - _d(old)).quantize(Q2, rounding=ROUND_HALF_UP)) if old is not None else None,
                'source': values['source'], 'unit': values['unit']})
    missing = [quarter for quarter in required if quarter not in declared]
    average = None if missing else sum((_rmb(row['opening_amount'], row['unit']) + _rmb(row['closing_amount'], row['unit'])
        for row in declared.values()), Decimal('0')) / (2 * len(required))
    taxes = []
    facts = review.get('tax_metrics')
    if facts:
        expense = next(row['cumulative_amount'] for row in snapshot['income_statement'] if row['line_no'] == 31)
        labels = {'accrual_cumulative': '所得税费用本年累计', 'prepaid_cumulative': '所得税本年累计预缴',
                  'due_current': '本期应补（退）所得税', 'paid_current': '本期实际缴款'}
        for key, label in labels.items():
            amount = _rmb(facts[key], facts['unit'])
            book = _d(expense).quantize(Q2, rounding=ROUND_HALF_UP) if key == 'accrual_cumulative' and expense is not None else None
            evidence = _d(paid).quantize(Q2, rounding=ROUND_HALF_UP) if key == 'paid_current' and paid is not None else None
            basis = book if key == 'accrual_cumulative' else evidence
            taxes.append({'key': key, 'label': label, 'saved_amount': str(book) if book is not None else None,
                'external_amount': str(amount) if amount is not None else None, 'evidence_amount': str(evidence) if evidence is not None else None,
                'difference': str((amount - basis).quantize(Q2, rounding=ROUND_HALF_UP)) if amount is not None and basis is not None else None,
                'status': 'unknown' if amount is None else 'missing_basis' if basis is None else 'matched' if amount == basis else 'mismatch',
                'basis': '版本利润表所得税费用累计' if key == 'accrual_cumulative' else
                    '同版本、同属期、同税种已核对的缴款凭证' if key == 'paid_current' else
                    '缺少按税款所属期归集的预缴或应补账务依据；不能用费用或应交税费余额替代',
                'source': facts['source']})
    return {'assets': {'rows': asset_rows, 'missing_quarters': missing,
            'external_average': str(average.quantize(Q2, rounding=ROUND_HALF_UP)) if average is not None else None,
            'note': '按所列季度首末金额作算术平均，仅用于数据核对；缺季度或版本底稿时不推定优惠资格。'}, 'taxes': taxes}
