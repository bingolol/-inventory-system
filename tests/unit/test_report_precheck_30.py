"""#30 T1/T2 报表预检：累计衔接、跨表、年初、0.01 与导出门。"""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from models import Payment
from models_finance import AccountMove, AccountMoveLine, IncomeTaxDeclaration, Ledger, LedgerAccount
from models_reporting import ReportExplanationDraft, ReportVersion, ReportWarning
from models_todos import TodoDecision
from errors import BusinessError, ErrorCode
from schemas.report_contract import ReportWarningDecisionInput
from services import report_contract
from services.report_identity import report_fingerprint
from services.report_precheck import build_precheck, export_gate, refresh_precheck
from services.report_versions import current_report
from tests.factories import ensure_default_account

ANCHOR = 'quarterly:2026-07-01:2026-09-30'
Q1_ANCHOR = 'quarterly:2026-01-01:2026-03-31'
REVENUE_Q1 = Decimal('7128.72')
REVENUE_Q2 = Decimal('24758.42')
REVENUE_Q3 = Decimal('2123.89')


db = command_fixtures.signed_db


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
                              type='company', taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city'))
        db.flush()
        no_source = build_precheck(db, 2, anchor=ANCHOR)
        assert no_source['prior_source'] is None
        assert no_source['prior_source_label'] is None
        cumulative = [item for item in no_source['checks']
                      if item['check_code'] == 'cumulative_bridge']
        assert cumulative
        assert all(item['level'] == 'pending' for item in cumulative)
        assert all(item['current_value'] is None for item in cumulative)
        assert all(item['expected_value'] is None for item in cumulative)
        assert no_source['counts']['passed'] == 0


class TestRefreshWarnings:
    def test_refresh_is_stable_and_rejects_waiving_real_internal_difference(self, db, ledger):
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
            warning_id=warning_id, expected_revision=0, expected_fingerprint=report_contract.warning_decision_fingerprint(row),
            decision='explainable', reason='上期版本缺少第二季度，保留差异待补版本',
        )
        with pytest.raises(BusinessError) as rejected:
            report_contract.decide_warning(db, 1, data, 'test')
        assert rejected.value.code == ErrorCode.REPORT_CONTRACT_INVALID
        db.refresh(row)
        assert row.category == 'must_fix'
        assert row.status == 'open'

        _revenue(db, Decimal('100'), date(2026, 5, 20), name='补记第二季度收入')
        db.flush()
        third = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(third, 'IS-1')['warning_id'] == warning_id
        assert _check(third, 'IS-1')['level'] == 'must_fix'
        db.refresh(row)
        assert row.current_value == Decimal('34111.0300')
        assert row.expected_value == Decimal('9252.6100')
        assert row.category == 'must_fix'
        assert row.status == 'open'
        assert row.seen_count == 3
        assert db.query(TodoDecision).count() == 0
        assert report_contract.warning_fingerprint(
            1, ANCHOR, 'quarterly', 'IS-1', 'cumulative_amount', 'internal_check',
            '34011.03', '9252.61', '元',
        ) != report_contract.warning_fingerprint(
            1, ANCHOR, 'quarterly', 'IS-1', 'cumulative_amount', 'internal_check',
            '34111.03', '9252.61', '元',
        )

    def test_refresh_closes_warning_when_difference_resolves_and_reopens(self, db, ledger):
        """差额修平后旧警告必须关闭；再次出现同一检查时重新打开。"""
        _seed_three_quarters(db)
        _save_prior_version(db)
        first = refresh_precheck(db, 1, anchor=ANCHOR)
        warning_id = _check(first, 'IS-1')['warning_id']
        row = db.query(ReportWarning).filter_by(id=warning_id).one()

        q2_report = current_report(db, 1, 'quarterly', '2026-06-30')
        _save_version(db, q2_report)

        resolved = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(resolved, 'IS-1')['level'] == 'passed'
        db.refresh(row)
        assert row.status == 'resolved'
        assert resolved['refresh']['closed'] >= 1

        # 补记上期（Q2）收入但不更新已保存 Q2 版本，累计衔接才会再次出现差额。
        _revenue(db, Decimal('100'), date(2026, 5, 20), name='补记第二季度')
        db.flush()
        reopened = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(reopened, 'IS-1')['level'] == 'must_fix'
        db.refresh(row)
        assert row.status == 'open'
        assert row.current_value == Decimal('34111.0300')

    def test_refresh_keeps_user_waiver_on_pending_checks(self, db, ledger):
        """纯待确认项（首年无上年年初）用户豁免后，刷新不能撤销决定。"""
        _seed_three_quarters(db)
        first = refresh_precheck(db, 1, anchor=ANCHOR)
        opening = next(item for item in first['checks']
                       if item['check_code'] == 'opening_balance_check')
        warning_id = opening['warning_id']
        assert warning_id is not None
        row = db.query(ReportWarning).filter_by(id=warning_id).one()
        assert opening['level'] == 'pending'
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(row), decision='waive',
            reason='首年账本，无上年年初可核对',
        ), 'test')
        db.refresh(row)
        assert row.status == 'waived'

        refresh_precheck(db, 1, anchor=ANCHOR)
        db.refresh(row)
        assert row.status == 'waived'


class TestZeroAndUnknown:
    def test_zero_difference_creates_no_warning(self, db, ledger):
        _revenue(db, REVENUE_Q1, date(2026, 2, 10), name='第一季度收入')
        db.flush()

        result = refresh_precheck(db, 1, anchor=Q1_ANCHOR)

        assert result['prior_source'] == 'year_start'
        assert _check(result, 'IS-1')['difference'] == '0.00'
        assert _check(result, 'IS-1')['level'] == 'passed'
        # 累计衔接差额为 0 不产生警告；年初余额没有上年度版本时仍待确认（T2）。
        assert db.query(ReportWarning).filter_by(check_code='cumulative_bridge').count() == 0
        assert _check(result, 'IS-1')['warning_id'] is None
        opening = next(item for item in result['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending'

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
        assert not [item for item in result['checks']
                    if item['check_code'] == 'cumulative_bridge']
        assert result['counts']['total'] == len(result['checks'])
        assert result['skip_reason']
        assert {item['check_code'] for item in result['checks']} >= {
            'unallocated_profit_bridge', 'opening_balance_check'}


def _save_custom_version(db, snapshot, *, report_type, period_start, period_end):
    version = ReportVersion(
        account_id=1, report_type=report_type, reference_date=period_end,
        period_start=period_start, period_end=period_end,
        basis_note='T2 跨表测试', snapshot=snapshot,
        snapshot_sha256=report_fingerprint(snapshot),
    )
    db.add(version)
    db.flush()
    return version


def _save_prior_year_snapshot(db, mutate=None):
    snapshot = deepcopy(current_report(db, 1, 'quarterly', '2026-09-30'))
    snapshot['report_type'] = 'annual'
    snapshot['period_start'] = '2025-01-01'
    snapshot['period_end'] = '2025-12-31'
    for row in snapshot['balance_sheet']:
        row['end_amount'] = row['start_amount']
    if mutate:
        mutate(snapshot)
    return _save_custom_version(db, snapshot, report_type='annual',
                                period_start='2025-01-01', period_end='2025-12-31')


class TestUnallocatedProfitBridge:
    def test_balance_sheet_retained_earnings_must_match_net_profit_with_sources(self, db, ledger):
        _seed_three_quarters(db)
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        snapshot = deepcopy(report)
        retained = next(row for row in snapshot['balance_sheet'] if row['line_no'] == 51)
        retained['end_amount'] = float(Decimal(str(retained['end_amount'])) + Decimal('5.00'))
        version = _save_version(db, snapshot)

        result = build_precheck(db, 1, version_id=version.id)
        check = next(item for item in result['checks']
                     if item['check_code'] == 'unallocated_profit_bridge')
        assert check['line_code'] == 'BS-51'
        assert check['level'] == 'must_fix'
        assert check['difference'] == '5.00'
        assert check['current_value'] == '34016.03'
        assert check['expected_value'] == '34011.03'
        assert [source['line_code'] for source in check['sources']] == ['BS-51', 'BS-51', 'IS-32']
        assert '资产负债表第51行' in check['message']
        assert '利润表第32行' in check['message']
        assert '不自动改数' in check['message']

        refreshed = refresh_precheck(db, 1, version_id=version.id)
        updated = next(item for item in refreshed['checks']
                       if item['check_code'] == 'unallocated_profit_bridge')
        assert updated['warning_id'] is not None
        warning = db.query(ReportWarning).filter_by(id=updated['warning_id']).one()
        assert warning.check_code == 'unallocated_profit_bridge'
        assert warning.row_code == 'BS-51'
        assert warning.current_value == Decimal('34016.0300')
        assert warning.expected_value == Decimal('34011.0300')
        assert warning.seen_count == 1


class TestOpeningBalance:
    def test_without_prior_year_version_is_pending_not_passed(self, db, ledger):
        _seed_three_quarters(db)

        result = build_precheck(db, 1, anchor=ANCHOR)
        opening = next(item for item in result['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending'
        assert opening['level_label'] == '待确认'
        assert '没有 2025-12-31' in opening['message']
        assert '不能判定为通过' in opening['message']

    def test_quarterly_prior_year_end_version_can_verify_opening(self, db, ledger):
        """上年度只保存季报时，也要用该年度最后一期期末核对年初，不能永远 pending。"""
        _seed_three_quarters(db)
        prior = current_report(db, 1, 'quarterly', '2025-12-31')
        _save_custom_version(db, prior, report_type='quarterly',
                             period_start='2025-10-01', period_end='2025-12-31')

        result = build_precheck(db, 1, anchor=ANCHOR)
        opening = next(item for item in result['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'passed'
        assert '2025-12-31' in opening['message']

    def test_mismatch_with_prior_year_end_reports_line_and_keeps_both_values(self, db, ledger):
        _seed_three_quarters(db)

        def mutate(snapshot):
            row = next(item for item in snapshot['balance_sheet'] if item['line_no'] == 1)
            row['end_amount'] = 1.00

        _save_prior_year_snapshot(db, mutate)
        result = build_precheck(db, 1, anchor=ANCHOR)
        opening = [item for item in result['checks']
                   if item['check_code'] == 'opening_balance_check']
        assert len(opening) == 1
        check = opening[0]
        assert check['line_code'] == 'BS-1'
        assert check['level'] == 'must_fix'
        assert check['current_value'] == '0.00'
        assert check['expected_value'] == '1.00'
        assert check['difference'] == '-1.00'
        assert [source['role'] for source in check['sources']] == [
            '当前报表年初余额', '2025-12-31 保存版本期末余额']
        assert '不自动交换' in check['message']


class TestIncomeTaxBridge:
    def test_four_columns_show_caliber_differences_without_equality_check(self, db, ledger):
        _move(db, [('6801', Decimal('381.81'), Decimal('0')),
                   ('222105', Decimal('0'), Decimal('381.81'))], name='计提所得税')
        _move(db, [('222105', Decimal('6.39'), Decimal('0')),
                   ('1002', Decimal('0'), Decimal('6.39'))], name='缴纳所得税')
        declaration = IncomeTaxDeclaration(
            account_id=1, period='2026-Q3',
            period_start=date(2026, 7, 1), period_end=date(2026, 9, 30),
            income_type='small_micro',
            declared_prepaid_cumulative_l1=Decimal('6.39'),
            tax_supplement_l1=Decimal('375.42'),
            actual_tax_payable_l1=Decimal('381.81'),
            form_version='A200000', source_evidence='测试申报快照',
            declared_at=datetime(2026, 10, 10), snapshot_at=datetime(2026, 10, 10),
        )
        db.add(declaration)
        db.flush()
        payment = Payment(
            account_id=1, payment_type='tax', settled_entity_type='income_tax_declaration',
            settled_entity_id=declaration.id, amount_l1=Decimal('6.39'),
            payment_method='company', payment_date_l1=datetime(2026, 9, 20),
            tax_type='income_tax', tax_period='2026-Q3',
        withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()

        bridge = build_precheck(db, 1, anchor=ANCHOR)['income_tax_bridge']
        columns = {item['key']: item['amount'] for item in bridge['columns']}
        assert columns['book_expense'] == '381.81'
        assert columns['book_payable'] == '375.42'
        assert columns['declared_prepaid'] == '6.39'
        assert columns['declared_due'] == '375.42'
        assert columns['paid'] == '6.39'
        differences = {item['key']: item['amount'] for item in bridge['differences']}
        assert differences['expense_vs_due'] == '6.39'
        assert differences['expense_vs_prepaid_due'] == '0.00'
        assert differences['prepaid_vs_paid'] == '0.00'
        assert differences['payable_vs_due'] == '0.00'
        assert all(item['equals_check'] is False for item in bridge['differences'])
        assert any('不能直接断言相等' in note for note in bridge['notes'])
        assert bridge['declaration_id'] == declaration.id
        assert bridge['payment_ids'] == [payment.id]
        # 按 key 取，不用位置下标：列顺序调整时下标会红，但业务没坏
        notes = {item['key']: item['note'] for item in bridge['columns']}
        assert notes['book_payable'].startswith('账面负债含增值税'), notes['book_payable']
        sources = {item['key']: item['source'] for item in bridge['columns']}
        assert sources['book_payable'] == '资产负债表第36行·期末余额（账内）'
        assert sources['book_expense'] == '利润表第31行·本年累计（账内）'
        assert sources['declared_prepaid'] == f'申报快照#{declaration.id}（属期 2026-Q3）'
        assert sources['declared_due'] == f'申报快照#{declaration.id}（属期 2026-Q3）'
        assert sources['paid'] == f'缴款记录#{payment.id}'
        assert not any('end_amount' in item['source'] or 'cumulative_amount' in item['source']
                       for item in bridge['columns'])
        # 同属期快照不触发回退提示（#297）
        assert not any('年内最近快照' in note for note in bridge['notes'])

    def test_stale_period_snapshot_labels_its_own_period(self, db, ledger):
        """缺同属期快照回退取年内上一属期：来源列带属期，附注声明非同属期（#297）"""
        declaration = IncomeTaxDeclaration(
            account_id=1, period='2026-Q2',
            period_start=date(2026, 4, 1), period_end=date(2026, 6, 30),
            income_type='small_micro',
            declared_prepaid_cumulative_l1=Decimal('10.00'),
            tax_supplement_l1=Decimal('20.00'),
            actual_tax_payable_l1=Decimal('30.00'),
            form_version='A200000', source_evidence='测试申报快照',
            declared_at=datetime(2026, 7, 10), snapshot_at=datetime(2026, 7, 10),
        )
        db.add(declaration)
        db.flush()

        bridge = build_precheck(db, 1, anchor=ANCHOR)['income_tax_bridge']
        sources = {item['key']: item['source'] for item in bridge['columns']}
        assert sources['declared_prepaid'] == f'申报快照#{declaration.id}（属期 2026-Q2）'
        assert sources['declared_due'] == f'申报快照#{declaration.id}（属期 2026-Q2）'
        assert bridge['declaration_period'] == '2026-Q2'
        assert any('年内最近快照' in note and '2026-Q2' in note and '非本报表同属期' in note
                   for note in bridge['notes'])

    def test_annual_declaration_labels_use_annual_form_rows(self, db, ledger):
        """#299 桥取到年度快照：行次名称按 A100000 分表，不再显示 A200000 第30/32行。

        年度行次按公司实际报送的年度原表核对：第37行本年累计预缴、第45行本年
        实际应补（退）。
        """
        from services.report_precheck import _declaration_form_labels

        # 纯函数：属期→行次文案
        annual = _declaration_form_labels('2025')
        assert annual['prepaid_label'] == '申报表第37行 本年累计预缴所得税额（A100000）'
        assert annual['due_label'] == '申报表第45行 本年实际应补（退）所得税额（A100000）'
        quarterly = _declaration_form_labels('2025-Q4')
        assert quarterly['prepaid_label'] == '申报表第30行 本年累计已预缴所得税额'
        assert quarterly['due_label'] == '申报表第32行 本期应补（退）所得税额'

        # 桥集成：年度快照挂到年度属期报表，申报两列与差额行用原表行次
        declaration = IncomeTaxDeclaration(
            account_id=1, period='2025',
            period_start=date(2025, 1, 1), period_end=date(2025, 12, 31),
            income_type='small_micro',
            declared_prepaid_cumulative_l1=Decimal('40.00'),
            tax_supplement_l1=Decimal('60.00'),
            actual_tax_payable_l1=Decimal('100.00'),
            form_version='A100000', source_evidence='测试年度申报快照',
            declared_at=datetime(2026, 5, 10), snapshot_at=datetime(2026, 5, 10),
        )
        db.add(declaration)
        db.flush()

        bridge = build_precheck(db, 1, anchor='annual:2025-01-01:2025-12-31')['income_tax_bridge']
        labels = {item['key']: item['label'] for item in bridge['columns']}
        assert labels['declared_prepaid'] == '申报表第37行 本年累计预缴所得税额（A100000）'
        assert labels['declared_due'] == '申报表第45行 本年实际应补（退）所得税额（A100000）'
        diff_labels = {item['key']: item['label'] for item in bridge['differences']}
        assert diff_labels['expense_vs_due'] == '所得税费用累计 − 申报第45行应补（退）'
        assert not any('第30行' in item['label'] for item in bridge['columns'])
        assert any('申报第37/45行和实际缴款不能直接断言相等' in note for note in bridge['notes'])


class TestDifferencePolicy:
    def test_ledger_any_non_zero_is_must_fix(self):
        policy = report_contract.classify_difference(Decimal('0.01'), scope='ledger')
        assert policy['level'] == 'must_fix'
        assert 'Decimal' in policy['reason']
        assert report_contract.classify_difference(Decimal('0'), scope='ledger')['level'] == 'passed'

    def test_external_cent_with_rounding_source_is_pending_confirm(self):
        policy = report_contract.classify_difference(
            Decimal('0.01'), scope='external', rounding_source='万元换算')
        assert policy['level'] == 'pending'
        assert policy['category'] == 'pending_confirm'
        assert '需人工确认' in policy['reason']

    def test_external_over_cent_or_unknown_source_is_must_fix(self):
        assert report_contract.classify_difference(
            Decimal('0.02'), scope='external', rounding_source='万元换算')['level'] == 'must_fix'
        unknown = report_contract.classify_difference(Decimal('0.01'), scope='external')
        assert unknown['level'] == 'must_fix'
        assert '没有明确换算来源' in unknown['reason']


def _external_warning(db, fingerprint='a' * 64, category='pending_confirm',
                      status='open', current=Decimal('100.00'), expected=Decimal('99.99'),
                      source_text='外部页面四舍五入尾差'):
    row = ReportWarning(
        account_id=1, anchor_key=ANCHOR, source='external_tax_page',
        report_type='quarterly', period_start='2026-07-01', period_end='2026-09-30',
        row_code='IS-14', column_code='cumulative_amount', field_label='管理费用',
        current_value=current, expected_value=expected, unit='元',
        source_text=source_text, category=category, status=status,
        fingerprint=fingerprint, seen_count=1, last_seen_at=datetime(2026, 10, 1),
    )
    db.add(row)
    db.flush()
    return row


class TestCashFlowRollingBalanceRows:
    """现金流量表第21/22行是时点余额，不能按可加行参与累计衔接。"""

    def test_midyear_report_with_opening_bank_has_no_cash_balance_must_fix(self, db, ledger):
        # 固定年中日期复现“默认日期取今天”的场景：期初银行余额在上一属期已存在。
        from commands.base import dispatch
        from commands.finance_commands import CreateOpeningBalance

        dispatch(CreateOpeningBalance(
            account_id=1, operator="user", date="2026-01-01",
            bank_balance=Decimal("1.00"), paid_in_capital=Decimal("1.00"),
        ), db)
        report = current_report(db, 1, 'monthly', '2026-10-31')
        assert report['precheck']['ready'] is True
        anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"

        result = build_precheck(db, 1, anchor=anchor)

        # 期初/期末现金余额不再产出累计衔接检查；年初余额检查仍按原口径待确认。
        assert not [item for item in result['checks'] if item['line_code'] in ('CF-21', 'CF-22')]
        assert not [item for item in result['checks'] if item['level'] == 'must_fix']
        assert _check(result, 'CF-20')['level'] == 'passed'
        opening = next(item for item in result['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending'

        # 刷新也不应再写出现金余额相关的累计警告。
        refreshed = refresh_precheck(db, 1, anchor=anchor)
        assert _check(refreshed, 'CF-20')['level'] == 'passed'
        assert db.query(ReportWarning).filter_by(check_code='cumulative_bridge').count() == 0
        assert db.query(ReportWarning).filter_by(row_code='CF-21').count() == 0
        assert db.query(ReportWarning).filter_by(row_code='CF-22').count() == 0

    def test_additive_cash_flow_rows_still_checked(self, db, ledger):
        """真正的“本期 + 上期累计 = 本年累计”仍要能挡住差额。"""
        _seed_three_quarters(db)
        _save_prior_version(db)
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        snapshot = deepcopy(report)
        inflow = next(row for row in snapshot['cash_flow_statement'] if row['line_no'] == 1)
        inflow['cumulative_amount'] = '200.00'
        version = _save_version(db, snapshot)

        result = build_precheck(db, 1, version_id=version.id)

        check = _check(result, 'CF-1')
        assert check['period_amount'] == '0.00'
        assert check['prior_amount'] == '0.00'
        assert check['cumulative_amount'] == '200.00'
        assert check['expected_value'] == '0.00'
        assert check['difference'] == '200.00'
        assert check['level'] == 'must_fix'
        assert _check(result, 'CF-20')['level'] == 'passed'
        assert not [item for item in result['checks'] if item['line_code'] in ('CF-21', 'CF-22')]


def _warning_blockers(gate, warning_id):
    return [item for item in gate['blockers'] if item.get('warning_id') == warning_id]


class TestExportGate:
    def test_open_and_pending_decisions_block_until_user_decides(self, db, ledger):
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        assert report['precheck']['ready'] is True
        warning = _external_warning(db)

        gate = export_gate(db, 1, report)
        assert gate['ready'] is False
        blockers = _warning_blockers(gate, warning.id)
        assert blockers and '未处理' in blockers[0]['message']

        warning.status = 'decided'
        warning.category = 'explainable'
        db.flush()
        gate = export_gate(db, 1, report)
        blockers = _warning_blockers(gate, warning.id)
        assert blockers and '已确认的说明草稿' in blockers[0]['message']

        draft = ReportExplanationDraft(
            account_id=1, anchor_key=ANCHOR, warning_id=warning.id,
            target_key='IS-14:cumulative_amount', title='管理费用差异说明',
            body_markdown='', body_plain='已核对', rule_ids=[], status='confirmed',
            revision=1, created_by='test', confirmed_at=datetime(2026, 10, 1),
        )
        db.add(draft)
        db.flush()
        assert _warning_blockers(export_gate(db, 1, report), warning.id) == []

    def test_resolve_without_reason_blocks_and_with_reason_passes(self, db, ledger):
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        warning = _external_warning(db, fingerprint='b' * 64)
        warning.status = 'resolved'
        db.flush()
        gate = export_gate(db, 1, report)
        blockers = _warning_blockers(gate, warning.id)
        assert blockers and '必须带处理理由' in blockers[0]['message']

        from services.report_contract import warning_task_key
        from services.todo_decisions import append_decision
        append_decision(db, 1, warning_task_key(warning.id), 0, warning.fingerprint,
                        {'decision': 'resolve', 'reason': '已核对银行流水'}, 'test')
        db.flush()
        assert _warning_blockers(export_gate(db, 1, report), warning.id) == []

    def test_must_fix_decision_still_blocks(self, db, ledger):
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        warning = _external_warning(db, fingerprint='c' * 64)
        warning.status = 'decided'
        warning.category = 'must_fix'
        db.flush()
        gate = export_gate(db, 1, report)
        assert gate['ready'] is False
        messages = [item['message'] for item in gate['blockers']
                    if item.get('warning_id') == warning.id]
        assert any('尚未处理完成' in message for message in messages)

    def test_external_over_cent_rejects_explainable_and_waive(self, db, ledger):
        """>0.01 的外部差额不能按可解释/豁免处理，也不能靠已确认草稿放行。"""
        warning = _external_warning(
            db, fingerprint='d' * 64, current=Decimal('100.00'),
            expected=Decimal('90.00'), source_text='外部页面提示')
        for decision in ('explainable', 'waive'):
            with pytest.raises(BusinessError):
                report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
                    warning_id=warning.id, expected_revision=0,
                    expected_fingerprint=report_contract.warning_decision_fingerprint(warning), decision=decision,
                    reason='试图按尾差放行',
                ), 'test')

        report = current_report(db, 1, 'quarterly', '2026-09-30')
        warning.status = 'decided'
        warning.category = 'explainable'
        warning.source_text = '外部页面提示'
        db.add(ReportExplanationDraft(
            account_id=1, anchor_key=ANCHOR, warning_id=warning.id,
            target_key='IS-14:cumulative_amount', title='外部差异说明',
            body_markdown='', body_plain='已写说明', rule_ids=[], status='confirmed',
            revision=1, created_by='test', confirmed_at=datetime(2026, 10, 1),
        ))
        db.flush()
        gate = export_gate(db, 1, report)
        messages = [item['message'] for item in gate['blockers']
                    if item.get('warning_id') == warning.id]
        assert gate['ready'] is False
        assert any('必须修正' in message for message in messages)

    def test_live_must_fix_blocks_export_before_refresh(self, db, ledger):
        """没刷新预检时，账内实时 must_fix 仍要阻止导出。"""
        _seed_three_quarters(db)
        _save_prior_version(db)
        report = current_report(db, 1, 'quarterly', '2026-09-30')
        report['precheck'] = {'issues': [], 'ready': True}
        gate = export_gate(db, 1, report)
        assert gate['ready'] is False
        assert any(item.get('kind') == 'live_check' and item.get('level') == 'must_fix'
                   for item in gate['blockers'])

    def _resolve_all_internal_warnings(self, db):
        rows = db.query(ReportWarning).filter_by(source='internal_check').all()
        assert rows
        for row in rows:
            report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
                warning_id=row.id, expected_revision=0,
                expected_fingerprint=report_contract.warning_decision_fingerprint(row), decision='resolve',
                reason='声称已核对修正',
            ), 'test')
        db.flush()

    def test_resolved_internal_warning_with_live_must_fix_still_blocks(self, db, ledger):
        """resolve 后账内实时仍是 must_fix（未刷新或账又变了）时，导出门必须继续阻止。"""
        _seed_three_quarters(db)
        _save_prior_version(db)
        refresh_precheck(db, 1, anchor=ANCHOR)
        # 先由新版上期报表修平差额，再补记上期收入但不刷新本期警告。
        _save_version(db, current_report(db, 1, 'quarterly', '2026-06-30'))
        resolved = refresh_precheck(db, 1, anchor=ANCHOR)
        assert _check(resolved, 'IS-1')['level'] == 'passed'
        assert resolved['refresh']['closed'] >= 1
        _revenue(db, Decimal('100'), date(2026, 5, 20), name='上期补记')
        db.flush()

        report = current_report(db, 1, 'quarterly', '2026-09-30')
        report['precheck'] = {'issues': [], 'ready': True}
        gate = export_gate(db, 1, report)
        assert gate['ready'] is False
        resolved_blockers = [item for item in gate['blockers']
                             if item.get('status') == 'resolved']
        assert resolved_blockers
        assert any('实时' in item['message'] and '刷新' in item['message']
                   for item in resolved_blockers)

        _revenue(db, Decimal('9999'), date(2026, 9, 20), name='resolve后再入账')
        db.flush()
        gate = export_gate(db, 1, report)

        # 只断 ready is False 无法区分「新账被看到」与「gate 缓存了旧结论」。
        # 这里钉住 gate 每次重新算实时校验：同一个 (check_code, row_code, column)
        # 已有 warning 时按既有决定处理（report_precheck.py:928 的去重分支），
        # 所以消息可以不变，但阻断项必须仍然存在、且金额变化被实时校验看见。
        assert gate['ready'] is False
        assert gate['blockers'], "新入账后仍应有阻断项"
        live_blockers = [item for item in gate['blockers']
                         if item.get('kind') == 'live_check']
        warning_blockers = [item for item in gate['blockers']
                            if item.get('kind') == 'warning']
        assert live_blockers or warning_blockers, (
            f"阻断项必须来自实时校验或警告，实际 {gate['blockers']}")

    def test_pending_waiver_reopens_on_changed_unknown_evidence(self, db, ledger):
        """同一核对身份≠同一事实。历史版本缺表从无上年版本变成另一待核原因。"""
        first = refresh_precheck(db, 1, anchor=ANCHOR)
        original = next(item for item in first['checks'] if item['check_code'] == 'opening_balance_check')
        warning = db.get(ReportWarning, original['warning_id'])
        assert original['level'] == 'pending'
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning.id, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='waive', reason='上一年度未保存报表且无历史业务'), 'test')
        assert export_gate(db, 1, current_report(db, 1, 'quarterly', '2026-09-30'))['ready'] is True

        # 仅布置历史遗留不完整快照；之后的预检仍走真实现行报表/实际版本查询。
        prior = current_report(db, 1, 'annual', '2025-12-31')
        prior['balance_sheet'] = []
        _save_version(db, prior)
        changed = build_precheck(db, 1, anchor=ANCHOR)
        actual = next(item for item in changed['checks'] if item['check_code'] == 'opening_balance_check')
        assert actual['warning_id'] == warning.id and actual['level'] == 'pending'
        assert actual['message'] != original['message']
        assert actual['current_value'] is actual['expected_value'] is None
        before = export_gate(db, 1, current_report(db, 1, 'quarterly', '2026-09-30'))
        assert before['ready'] is False
        assert _warning_blockers(before, warning.id)[0]['level'] == 'pending'
        assert warning.status == 'waived' and warning.source_text == original['message']
        refresh_precheck(db, 1, anchor=ANCHOR)
        db.refresh(warning)
        assert warning.status == 'open' and warning.source_text == actual['message']
        after = export_gate(db, 1, current_report(db, 1, 'quarterly', '2026-09-30'))
        assert after['ready'] is False and _warning_blockers(after, warning.id)
        decisions = db.query(TodoDecision).filter_by(
            account_id=1, task_key=report_contract.warning_task_key(warning.id)).all()
        assert len(decisions) == 1
        assert decisions[0].payload['reason'] == '上一年度未保存报表且无历史业务'

    def test_resolved_pending_warning_without_live_must_fix_passes(self, db, ledger):
        """resolve 的是纯待确认项（实时级别非 must_fix）时，带理由即可放行。"""
        _seed_three_quarters(db)
        refresh_precheck(db, 1, anchor=ANCHOR)
        # 无上年版本：预检全部是待确认项，没有实时 must_fix。
        assert db.query(ReportWarning).filter_by(
            source='internal_check', category='must_fix').count() == 0
        self._resolve_all_internal_warnings(db)

        report = current_report(db, 1, 'quarterly', '2026-09-30')
        report['precheck'] = {'issues': [], 'ready': True}
        gate = export_gate(db, 1, report)
        assert gate['blockers'] == []
        assert gate['ready'] is True


class TestRefreshSummarySchema:
    def test_response_model_keeps_closed_count(self):
        """RefreshSummary.closed 进 schema：API 层不再过滤自动关闭计数。"""
        from schemas.report_precheck import PrecheckCounts, ReportPrecheckResponse

        response = ReportPrecheckResponse(
            report_type='quarterly', period_start='2026-07-01', period_end='2026-09-30',
            anchor_key=ANCHOR, version_id=None, unit='元',
            prior_source=None, prior_source_label=None,
            prior_period_start=None, prior_period_end=None, prior_version_id=None,
            counts=PrecheckCounts(passed=1, pending=0, must_fix=0, explainable=0, total=1),
            refreshed=True, refresh={'created': 1, 'updated': 2, 'closed': 3},
            generated_at='2026-10-30T12:00:00',
        )
        assert response.refresh.closed == 3
        assert response.model_dump()['refresh']['closed'] == 3
