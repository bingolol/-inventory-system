"""#30 T1 累计衔接预检：本期 + 上期累计 = 本年累计。"""
from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

import models
import models_finance
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_reporting import ReportVersion, ReportWarning
from models_todos import TodoDecision
from schemas.report_contract import ReportWarningDecisionInput
from services import report_contract
from services.report_identity import report_fingerprint
from services.report_precheck import build_precheck, refresh_precheck
from services.report_versions import current_report
from tests.factories import ensure_default_account

ANCHOR = 'quarterly:2026-07-01:2026-09-30'
Q1_ANCHOR = 'quarterly:2026-01-01:2026-03-31'
REVENUE_Q1 = Decimal('7128.72')
REVENUE_Q2 = Decimal('24758.42')
REVENUE_Q3 = Decimal('2123.89')


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == 'test').one()


def _la(db, code):
    return db.query(LedgerAccount).join(Ledger, LedgerAccount.ledger_id == Ledger.id).filter(
        Ledger.code == 'test', LedgerAccount.code == code,
    ).one()


def _move(db, lines, move_date=date(2026, 9, 10), name='测试凭证'):
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type='manual',
                       date_l1=move_date, state='posted')
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, code).id,
                               debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _revenue(db, amount, move_date, name='营业收入'):
    _move(db, [('1122', amount, Decimal('0')), ('6001', Decimal('0'), amount)],
          move_date=move_date, name=name)


def _seed_three_quarters(db):
    _revenue(db, REVENUE_Q1, date(2026, 2, 10), name='第一季度收入')
    _revenue(db, REVENUE_Q2, date(2026, 5, 10), name='第二季度收入')
    _revenue(db, REVENUE_Q3, date(2026, 8, 10), name='第三季度收入')
    db.flush()


def _save_version(db, report, account_id=1):
    version = ReportVersion(
        account_id=account_id, report_type=report['report_type'],
        reference_date=report['period_end'],
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note='累计预检测试', snapshot=deepcopy(report),
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()
    return version


def _save_prior_version(db, date_str='2026-03-31'):
    report = current_report(db, 1, 'quarterly', date_str)
    return _save_version(db, report)


def _check(result, line_code):
    return next(item for item in result['checks'] if item['line_code'] == line_code)


class TestMissingPriorPeriod:
    def test_missing_q2_produces_difference_and_missing_period(self, db, ledger):
        _seed_three_quarters(db)
        version = _save_prior_version(db)

        result = build_precheck(db, 1, anchor=ANCHOR)

        assert result['prior_source'] == 'saved_version'
        assert result['prior_source_label'] == '同属期前一保存版本'
        assert result['prior_version_id'] == version.id
        assert result['prior_period_start'] == '2026-01-01'
        assert result['prior_period_end'] == '2026-03-31'
        assert result['missing_periods'] == [{
            'period_start': '2026-04-01', 'period_end': '2026-06-30',
            'label': '2026年第2季度',
        }]

        revenue = _check(result, 'IS-1')
        assert revenue['period_amount'] == '2123.89'
        assert revenue['cumulative_amount'] == '34011.03'
        assert revenue['prior_amount'] == '7128.72'
        assert revenue['current_value'] == '34011.03'
        assert revenue['expected_value'] == '9252.61'
        assert revenue['difference'] == '24758.42'
        assert revenue['level'] == 'must_fix'
        assert revenue['level_label'] == '阻止定稿'
        assert revenue['missing_periods'][0]['label'] == '2026年第2季度'
        assert '缺少期间' in revenue['message']
        assert '2026年第2季度' in revenue['message']
        assert result['counts']['must_fix'] >= 1
        # 只读计算不落库。
        assert db.query(ReportWarning).count() == 0

    def test_prior_source_priority_saved_version_then_ledger_then_none(self, db, ledger):
        _seed_three_quarters(db)
        _save_prior_version(db)
        saved = build_precheck(db, 1, anchor=ANCHOR)
        assert saved['prior_source'] == 'saved_version'
        assert _check(saved, 'IS-1')['prior_amount'] == '7128.72'

        db.query(ReportVersion).delete()
        db.flush()
        ledger_result = build_precheck(db, 1, anchor=ANCHOR)
        assert ledger_result['prior_source'] == 'ledger'
        assert ledger_result['prior_source_label'] == '账内上期'
        revenue = _check(ledger_result, 'IS-1')
        assert revenue['prior_amount'] == '31887.14'
        assert revenue['difference'] == '0.00'
        assert revenue['level'] == 'passed'
        assert ledger_result['missing_periods'] == []

        db.add(models.Account(id=2, name='无账簿公司', code='no-ledger',
                              type='company', taxpayer_type_l3='small_scale'))
        db.flush()
        no_source = build_precheck(db, 2, anchor=ANCHOR)
        assert no_source['prior_source'] is None
        assert no_source['prior_source_label'] is None
        assert no_source['checks']
        assert all(item['level'] == 'pending' for item in no_source['checks'])
        assert all(item['current_value'] is None for item in no_source['checks'])
        assert all(item['expected_value'] is None for item in no_source['checks'])
        assert no_source['counts']['passed'] == 0


class TestRefreshWarnings:
    def test_refresh_is_stable_and_updates_values_but_keeps_decision(self, db, ledger):
        _seed_three_quarters(db)
        _save_prior_version(db)

        first = refresh_precheck(db, 1, anchor=ANCHOR)
        revenue = _check(first, 'IS-1')
        warning_id = revenue['warning_id']
        assert warning_id is not None
        assert warning_id in first['warning_ids']
        assert first['refresh']['created'] >= 1
        row = db.query(ReportWarning).filter_by(id=warning_id).one()
        assert row.source == 'internal_check'
        assert row.check_code == 'cumulative_bridge'
        assert row.category == 'must_fix'
        assert row.seen_count == 1
        assert row.current_value == Decimal('34011.0300')
        assert row.expected_value == Decimal('9252.6100')

        second = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(second, 'IS-1')['warning_id'] == warning_id
        assert second['refresh']['created'] == 0
        assert second['refresh']['updated'] >= 1
        db.refresh(row)
        assert row.seen_count == 2
        assert db.query(ReportWarning).filter_by(
            source='internal_check', check_code='cumulative_bridge',
            row_code='IS-1', column_code='cumulative_amount',
        ).count() == 1

        data = ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0, expected_fingerprint=row.fingerprint,
            decision='explainable', reason='上期版本缺少第二季度，保留差异待补版本',
        )
        report_contract.decide_warning(db, 1, data, 'test')
        db.refresh(row)
        assert row.category == 'explainable'
        assert row.status == 'decided'

        _revenue(db, Decimal('100'), date(2026, 5, 20), name='补记第二季度收入')
        db.flush()
        third = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(third, 'IS-1')['warning_id'] == warning_id
        assert _check(third, 'IS-1')['level'] == 'explainable'
        db.refresh(row)
        assert row.current_value == Decimal('34111.0300')
        assert row.expected_value == Decimal('9252.6100')
        assert row.category == 'explainable'
        assert row.status == 'decided'
        assert row.seen_count == 3
        assert db.query(TodoDecision).count() == 1
        assert report_contract.warning_fingerprint(
            1, ANCHOR, 'quarterly', 'IS-1', 'cumulative_amount', 'internal_check',
            '34011.03', '9252.61', '元',
        ) != report_contract.warning_fingerprint(
            1, ANCHOR, 'quarterly', 'IS-1', 'cumulative_amount', 'internal_check',
            '34111.03', '9252.61', '元',
        )


class TestZeroAndUnknown:
    def test_zero_difference_creates_no_warning(self, db, ledger):
        _revenue(db, REVENUE_Q1, date(2026, 2, 10), name='第一季度收入')
        db.flush()

        result = refresh_precheck(db, 1, anchor=Q1_ANCHOR)

        assert result['prior_source'] == 'year_start'
        assert _check(result, 'IS-1')['difference'] == '0.00'
        assert _check(result, 'IS-1')['level'] == 'passed'
        assert result['warning_ids'] == []
        assert db.query(ReportWarning).count() == 0

    def test_unknown_amount_is_pending_not_zero(self, db, ledger):
        _seed_three_quarters(db)
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        snapshot = deepcopy(report)
        for row in snapshot['income_statement']:
            if row['line_no'] == 1:
                row['cumulative_amount'] = None
                row['cumulative_status'] = 'pending'
        version = _save_version(db, snapshot)

        result = refresh_precheck(db, 1, version_id=version.id)

        revenue = _check(result, 'IS-1')
        assert revenue['cumulative_amount'] is None
        assert revenue['current_value'] is None
        assert revenue['expected_value'] is None
        assert revenue['difference'] is None
        assert revenue['level'] == 'pending'
        assert '未知' in revenue['message'] or '待确认' in revenue['level_label']
        warning = db.query(ReportWarning).filter_by(id=revenue['warning_id']).one()
        assert warning.current_value is None
        assert warning.expected_value is None
        assert warning.category == 'pending_confirm'

    def test_annual_report_skips_cumulative_bridge(self, db, ledger):
        result = build_precheck(db, 1, anchor='annual:2026-01-01:2026-12-31')
        assert result['checks'] == []
        assert result['counts'] == {'passed': 0, 'pending': 0, 'must_fix': 0,
                                    'explainable': 0, 'total': 0}
        assert result['skip_reason']
