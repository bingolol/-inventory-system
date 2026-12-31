"""#29 照填清单与 #38 决定读取补洞测试。"""
from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from knowledge.catalog import load_default_catalog
from knowledge.seed import apply_catalog
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_reporting import ReportVersion, ReportWarning
from models_todos import TodoDecision
from operation_result import EntityType
from schemas.report_contract import (
    ReportExplanationDraftRequest, ReportWarningDecisionInput, ReportWarningImport,
    ReportWarningItem, ReportWarningTranslate,
)
from services import report_contract
from services.report_explanation_template import build_preview, format_rule_refs
from services.report_fill import build_fill_list, statement_columns
from services.report_identity import report_fingerprint
from services.report_versions import current_report
from services.report_warning_translate import translate
from tests.factories import ensure_default_account

ANCHOR = 'monthly:2026-09-01:2026-09-30'


def _account_id(db, ledger):
    return db.query(models.Account).filter_by(code=ledger.code).one().id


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


def _seed_report(db, revenue='10000'):
    _move(db, [('1122', Decimal(revenue), Decimal('0')),
               ('6001', Decimal('0'), Decimal(revenue))], name='收入')
    _move(db, [('1405', Decimal('5000'), Decimal('0')),
               ('2202', Decimal('0'), Decimal('5000'))], name='采购')
    _move(db, [('6401', Decimal('3000'), Decimal('0')),
               ('1405', Decimal('0'), Decimal('3000'))], name='成本')
    _move(db, [('6601', Decimal('200'), Decimal('0')),
               ('2241', Decimal('0'), Decimal('200'))], name='管理费用')
    _move(db, [('6403', Decimal('50'), Decimal('0')),
               ('222110', Decimal('0'), Decimal('50'))], name='附加税')
    _move(db, [('6801', Decimal('100'), Decimal('0')),
               ('222105', Decimal('0'), Decimal('100'))], name='所得税')
    db.flush()
    return current_report(db, 1, 'monthly', '2026-09-30')


def _save_version(db, report):
    version = ReportVersion(
        account_id=1, report_type='monthly', reference_date='2026-09-30',
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note='照填清单测试', snapshot=deepcopy(report),
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()
    return version


def _import_warning(db, row_code='IS-1', column_code='cumulative_amount',
                    current='1000.00', expected='900.00', source_text='外部提示',
                    unit='元'):
    data = ReportWarningImport(
        source='external_tax_page', report_type='monthly',
        period_start='2026-09-01', period_end='2026-09-30',
        anchor_key=ANCHOR,
        items=[ReportWarningItem(
            row_code=row_code, column_code=column_code, field_label='营业收入',
            current_value=current, expected_value=expected, unit=unit,
            source_text=source_text,
        )],
    )
    return report_contract.import_warnings(db, 1, data, 'test')


def _row(result, line_code, column):
    for row in result['rows']:
        if row['line_code'] == line_code and row['column'] == column:
            return row
    return None


class TestFillList:
    def test_rows_include_amounts_and_skip_zero_without_warning(self, db, ledger):
        _seed_report(db)
        result = build_fill_list(db, 1, anchor=ANCHOR)

        revenue = _row(result, 'IS-1', 'period_amount')
        assert revenue['suggested_value'] == '10000.00'
        assert revenue['value_status'] == 'known'
        assert revenue['old_value'] is None
        assert revenue['changed'] is False
        assert '正式损益' in revenue['source_summary']

        assert _row(result, 'IS-2', 'period_amount')['suggested_value'] == '3000.00'
        assert _row(result, 'IS-22', 'period_amount') is None
        assert _row(result, 'BS-2', 'end_amount') is None
        receivable = _row(result, 'BS-4', 'end_amount')
        assert '凭证' in receivable['source_summary']
        assert receivable['source_links']
        assert result['counts']['rows'] == len(result['rows'])
        assert result['counts']['rows'] > 0

    def test_pending_rows_are_not_zero(self, db, ledger):
        report = _seed_report(db)
        snapshot = deepcopy(report)
        for row in snapshot['income_statement']:
            if row['line_no'] == 15:
                row['period_amount'] = None
                row['period_status'] = 'pending'
        version = _save_version(db, snapshot)

        result = build_fill_list(db, 1, version_id=version.id, compare_version_id=0)
        row = _row(result, 'IS-15', 'period_amount')
        assert row['suggested_value'] is None
        assert row['value_status'] == 'pending'
        assert row['pending'] is True
        assert row['source_summary'] == '待确认'
        assert '待确认' in row['reason']
        assert result['counts']['pending'] >= 1

    def test_unknown_amount_counts_as_pending(self, db, ledger):
        report = _seed_report(db)
        snapshot = deepcopy(report)
        for row in snapshot['income_statement']:
            if row['line_no'] == 16:
                row['period_amount'] = None
                row['period_status'] = 'known'
        version = _save_version(db, snapshot)
        result = build_fill_list(db, 1, version_id=version.id, compare_version_id=0)
        row = _row(result, 'IS-16', 'period_amount')
        assert row['value_status'] == 'unknown'
        assert row['pending'] is True
        assert result['counts']['pending'] >= 1

    def test_cash_flow_source_summary_uses_snapshot_sources(self, db, ledger):
        report = _seed_report(db)
        snapshot = deepcopy(report)
        for row in snapshot['cash_flow_statement']:
            if row['line_no'] == 1:
                row['period_amount'] = 500.0
                row['period_sources'] = [{'source_type': EntityType.BANK_ENTRY.value, 'source_id': 7}]
        version = _save_version(db, snapshot)
        result = build_fill_list(db, 1, version_id=version.id, compare_version_id=0)
        row = _row(result, 'CF-1', 'period_amount')
        assert row['suggested_value'] == '500.00'
        assert '银行流水#7' in row['source_summary']
        assert 'bank_transaction' not in row['source_summary']

    def test_compare_version_shows_old_to_new(self, db, ledger):
        report = _seed_report(db)
        version = _save_version(db, report)
        _move(db, [('1122', Decimal('500'), Decimal('0')),
                   ('6001', Decimal('0'), Decimal('500'))], name='补充收入')
        db.flush()

        result = build_fill_list(db, 1, anchor=ANCHOR)
        assert result['compare_version_id'] == version.id
        revenue = _row(result, 'IS-1', 'period_amount')
        assert revenue['old_value'] == '10000.00'
        assert revenue['suggested_value'] == '10500.00'
        assert revenue['difference'] == '500.00'
        assert revenue['changed'] is True
        assert f"较版本{version.id}" in revenue['reason']

        no_compare = build_fill_list(db, 1, anchor=ANCHOR, compare_version_id=0)
        assert no_compare['compare_version_id'] is None
        assert _row(no_compare, 'IS-1', 'period_amount')['old_value'] is None
        assert _row(no_compare, 'IS-1', 'period_amount')['changed'] is False

    def test_compare_version_cannot_cross_period(self, db, ledger):
        _seed_report(db)
        other = ReportVersion(
            account_id=1, report_type='monthly', reference_date='2026-08-31',
            period_start='2026-08-01', period_end='2026-08-31',
            basis_note='另一个属期', snapshot={}, snapshot_sha256='0' * 64,
        )
        db.add(other)
        db.flush()
        with pytest.raises(BusinessError) as failure:
            build_fill_list(db, 1, anchor=ANCHOR, compare_version_id=other.id)
        assert failure.value.code == ErrorCode.REPORT_CONTRACT_INVALID

    def test_warning_matches_only_its_column(self, db, ledger):
        _seed_report(db)
        warning_id = _import_warning(db)['created'][0]

        result = build_fill_list(db, 1, anchor=ANCHOR, compare_version_id=0)
        cumulative = _row(result, 'IS-1', 'cumulative_amount')
        period = _row(result, 'IS-1', 'period_amount')
        assert cumulative['has_warning'] is True
        assert warning_id in cumulative['warning_ids']
        assert period['has_warning'] is False
        assert '警告：' in cumulative['reason']

    def test_balance_sheet_default_column_warning_links(self, db, ledger):
        _seed_report(db)
        warning_id = _import_warning(
            db, row_code='BS-36', column_code='end_amount',
            current='150.00', expected='160.00', source_text='应交税费提示',
        )['created'][0]
        result = build_fill_list(db, 1, anchor=ANCHOR, compare_version_id=0)
        row = _row(result, 'BS-36', 'end_amount')
        assert row['suggested_value'] == '150.00'
        assert row['warning_ids'] == [warning_id]

    def test_fill_list_is_read_only(self, db, ledger):
        report = _seed_report(db)
        before = report_fingerprint(report)
        build_fill_list(db, 1, anchor=ANCHOR)
        after = report_fingerprint(current_report(db, 1, 'monthly', '2026-09-30'))
        assert before == after

    def test_statement_columns(self):
        assert statement_columns('monthly', 'balance_sheet') == [
            ('end_amount', '期末'), ('start_amount', '年初')]
        assert statement_columns('quarterly', 'income_statement') == [
            ('period_amount', '本期'), ('cumulative_amount', '本年累计')]
        assert statement_columns('annual', 'income_statement') == [
            ('cumulative_amount', '本年累计'), ('prior_amount', '上年')]


class TestWarningDecisionReadback:
    def test_decision_is_returned_and_category_synced(self, db, ledger):
        _seed_report(db)
        warning_id = _import_warning(db)['created'][0]
        listed = report_contract.list_warnings(db, 1, anchor=ANCHOR)[0]
        assert listed['decision'] is None
        assert listed['decision_revision'] == 0
        assert listed['category'] == 'pending_confirm'

        decision = report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0,
            expected_fingerprint=listed['fingerprint'],
            decision='verify', reason='需要核对页面口径',
        ), 'test')
        assert decision['decision_revision'] == 1
        assert decision['warning']['category'] == 'verify'
        assert decision['warning']['decision']['decision'] == 'verify'

        listed = report_contract.list_warnings(db, 1, anchor=ANCHOR)[0]
        assert listed['category'] == 'verify'
        assert listed['decision_revision'] == 1
        assert listed['decision']['reason'] == '需要核对页面口径'

        resolved = report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=1,
            expected_fingerprint=listed['fingerprint'],
            decision='resolve', reason='已核对并保留差异',
        ), 'test')
        assert resolved['warning']['status'] == 'resolved'
        assert resolved['warning']['category'] == 'verify'
        assert resolved['warning']['decision']['decision'] == 'resolve'

    def test_batch_decisions_do_not_cross_warnings(self, db, ledger):
        _seed_report(db)
        first = _import_warning(db)['created'][0]
        second = _import_warning(db, row_code='IS-3', column_code='cumulative_amount',
                                 current='50.00', expected='60.00')['created'][0]
        first_row = db.query(ReportWarning).filter_by(id=first).one()
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=first, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(first_row),
            decision='must_fix', reason='金额不符',
        ), 'test')

        listed = {item['id']: item for item in report_contract.list_warnings(db, 1, anchor=ANCHOR)}
        assert listed[first]['decision_revision'] == 1
        assert listed[first]['category'] == 'must_fix'
        assert listed[second]['decision_revision'] == 0
        assert listed[second]['category'] == 'pending_confirm'
        assert db.query(TodoDecision).filter(TodoDecision.account_id == _account_id(db, ledger)).count() == 1


WARNING_TEXT = """项目\t本年累计\t本期\t上期累计\t结果
营业收入\t34011.03\t2123.89\t7128.72\t不相等
税金及附加\t56.86\t9.66\t2.49\t不相等
销售费用\t3,500.00\t0.00\t0.00\t不相等
管理费用\t22670.17\t4391.88\t6848.90\t不相等；与明细复核6,848.80也有0.10差异
财务费用\t143.83\t-4.34\t149.40\t不相等
其中：利息费用\t-6.17\t-4.34\t0.00\t不相等
营业外支出\t3.98\t0.00\t0.00\t不相等
其中：税收滞纳金\t3.98\t0.00\t0.00\t不相等
所得税费用\t381.81\t-113.67\t0.00\t不相等"""


def _translate(db, text=WARNING_TEXT, source='external_tax_page', unit='元'):
    return translate(db, 1, ReportWarningTranslate(
        report_type='monthly', period_start='2026-09-01', period_end='2026-09-30',
        source=source, source_url='https://example.invalid/tax',
        source_date='2026-10-27', unit=unit, raw_text=text,
    ))


class TestWarningTranslate:
    def test_nine_warnings_map_to_rows_and_values(self, db, ledger):
        _seed_report(db)
        result = _translate(db)
        assert result['summary'] == {'parsed': 9, 'matched': 9, 'unmatched': 0, 'headers': 1}
        by_row = {(item['row_code'], item['column_code']): item for item in result['items']}
        assert set(by_row) == {
            ('IS-1', 'cumulative_amount'), ('IS-3', 'cumulative_amount'),
            ('IS-11', 'cumulative_amount'), ('IS-14', 'cumulative_amount'),
            ('IS-18', 'cumulative_amount'), ('IS-19', 'cumulative_amount'),
            ('IS-24', 'cumulative_amount'), ('IS-29', 'cumulative_amount'),
            ('IS-31', 'cumulative_amount'),
        }
        expected = {
            'IS-1': ('34011.03', '9252.61'),
            'IS-3': ('56.86', '12.15'),
            'IS-11': ('3500.00', '0.00'),
            'IS-14': ('22670.17', '11240.78'),
            'IS-18': ('143.83', '145.06'),
            'IS-19': ('-6.17', '-4.34'),
            'IS-24': ('3.98', '0.00'),
            'IS-29': ('3.98', '0.00'),
            'IS-31': ('381.81', '-113.67'),
        }
        for row_code, (current, expect) in expected.items():
            item = by_row[(row_code, 'cumulative_amount')]
            assert item['current_value'] == current, row_code
            assert item['expected_value'] == expect, row_code
            assert item['category'] == 'pending_confirm'
            assert item['suggested_category'] == 'verify'
            assert item['matched'] is True

    def test_unmatched_line_is_reported_not_guessed(self, db, ledger):
        _seed_report(db)
        result = _translate(db, WARNING_TEXT + '\n不存在的项目\t1.00\t2.00\t3.00\t不相等')
        assert result['summary']['matched'] == 9
        assert len(result['unmatched']) == 1
        assert result['unmatched'][0]['reason'] == '找不到对应报表行'
        assert result['unmatched'][0]['raw'].startswith('不存在的项目')

    def test_internal_check_mismatch_suggests_must_fix(self, db, ledger):
        _seed_report(db)
        result = _translate(db, '营业收入\t100\t50\t40\t不相等', source='internal_check')
        assert result['items'][0]['suggested_category'] == 'must_fix'
        assert result['items'][0]['category'] == 'pending_confirm'
        assert '内部校验' in result['items'][0]['suggestion_reason']

    def test_two_values_treat_as_current_and_expected(self, db, ledger):
        _seed_report(db)
        result = _translate(db, '营业收入\t10000.00\t9500.00\t不相等')
        item = result['items'][0]
        assert item['current_value'] == '10000.00'
        assert item['expected_value'] == '9500.00'
        assert item['column_code'] == 'period_amount'

    def test_wan_yuan_keeps_four_decimals(self, db, ledger):
        _seed_report(db)
        result = _translate(db, '营业收入	3.5000	2.1239	1.2772	不相等', unit='万元')
        item = result['items'][0]
        assert item['unit'] == '万元'
        assert item['current_value'] == '3.5000'
        assert item['expected_value'] == '3.4011'

    def test_translate_is_read_only(self, db, ledger):
        report = _seed_report(db)
        before = report_fingerprint(report)
        _translate(db)
        after = report_fingerprint(current_report(db, 1, 'monthly', '2026-09-30'))
        assert before == after


class TestExplanationTemplate:
    def _warning(self, db, **kwargs):
        data = dict(row_code='IS-1', column_code='cumulative_amount',
                    current='34011.03', expected='9252.61',
                    source_text='营业收入\t34011.03\t2123.89\t7128.72\t不相等')
        data.update(kwargs)
        warning_id = _import_warning(db, **data)['created'][0]
        row = db.query(ReportWarning).filter_by(id=warning_id).one()
        row.source_url = 'https://example.invalid/tax'
        row.source_date = '2026-10-27'
        db.flush()
        return warning_id

    def test_preview_rejects_malformed_row_code(self, db, ledger):
        _seed_report(db)
        warning_id = self._warning(db, row_code='IS-x1')
        with pytest.raises(BusinessError) as failure:
            build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        assert failure.value.code is ErrorCode.REPORT_TRACE_INVALID

    def test_preview_contains_position_values_and_processing_claim(self, db, ledger):
        _seed_report(db)
        warning_id = self._warning(db)
        preview = build_preview(db, 1, ReportExplanationDraftRequest(
            warning_id=warning_id, extra_note='外面上期累计只含第一季度'))
        assert preview['target_key'] == 'income_statement:IS-1'
        assert '利润表' in preview['title']
        assert '34011.03' in preview['body_plain']
        assert '9252.61' in preview['body_plain']
        assert '10000.00' in preview['body_plain']
        assert '外面上期累计只含第一季度' in preview['body_plain']
        assert '不在系统中修改本期发生额' in preview['body_plain']
        assert '规则待补充' in preview['body_plain']
        assert any(ref['source_type'] == 'user_statement'
                   and 'example.invalid' in ref['note'] for ref in preview['source_refs'])

    def test_preview_uses_decision_rule_ids(self, db, ledger):
        _seed_report(db)
        warning_id = self._warning(db)
        warning = db.query(ReportWarning).filter_by(id=warning_id).one()
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='verify', reason='核对累计口径', rule_ids=['RULE-IS-001'],
        ), 'test')
        preview = build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        assert preview['rule_ids'] == ['RULE-IS-001']
        assert '规则待补充' in preview['body_plain']
        assert 'RULE-IS-001' not in preview['body_plain']

    def test_preview_reads_rule_library_title_by_rule_id(self, db, ledger):
        apply_catalog(db, load_default_catalog())
        _seed_report(db)
        warning_id = self._warning(db)
        warning = db.query(ReportWarning).filter_by(id=warning_id).one()
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='verify', reason='核对累计口径', rule_ids=['ACC-IS-001'],
        ), 'test')
        preview = build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        assert preview['rule_ids'] == ['ACC-IS-001']
        assert 'ACC-IS-001' in preview['body_plain']
        assert '营业收入' in preview['body_plain']
        assert '规则待补充' not in preview['body_plain']

    def test_preview_keeps_pending_when_some_rules_missing(self, db, ledger):
        apply_catalog(db, load_default_catalog())
        _seed_report(db)
        warning_id = self._warning(db)
        warning = db.query(ReportWarning).filter_by(id=warning_id).one()
        report_contract.decide_warning(db, 1, ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0,
            expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='verify', reason='核对累计口径',
            rule_ids=['ACC-IS-001', 'RULE-IS-001'],
        ), 'test')
        preview = build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        assert 'ACC-IS-001' in preview['body_plain']
        assert '规则待补充' in preview['body_plain']

    def test_preview_is_read_only(self, db, ledger):
        report = _seed_report(db)
        warning_id = self._warning(db)
        before = report_fingerprint(report)
        build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        after = report_fingerprint(current_report(db, 1, 'monthly', '2026-09-30'))
        assert before == after

    def test_preview_does_not_mix_wan_yuan_and_yuan(self, db, ledger):
        """页面按万元、系统按元：两者不混算，差额留待确认。

        原正文只断两个标签存在，没验证「不混算」本身——
        若实现把 3.4011 万元换算成 34011 元去和系统金额相减，标签仍在，这条照样绿。
        """
        _seed_report(db)
        warning_id = self._warning(db, unit='万元', current='3.4011', expected='0.9253')
        preview = build_preview(db, 1, ReportExplanationDraftRequest(warning_id=warning_id))
        body = preview['body_plain']

        # 单位提示必须点明「系统账面单位：元，需换算后核对」
        assert '页面单位：万元' in body
        assert '系统账面单位：元，需换算后核对' in body

        # 差额不得算出数值：跨单位相减就是混算，只能待确认
        assert '差额（系统 - 页面）：待确认' in body

        # 系统账面金额必须原样呈现，不得被乘 10000 换算成万元口径。
        # 只看「系统账面：」那一行——正文开头的原文摘录里本来就有页面值 34011.03，
        # 那是用户原文，不是系统换算结果。
        system_line = next(
            ln for ln in body.splitlines() if ln.startswith('系统账面：'))
        assert '34011' not in system_line, (
            f"系统账面金额不得按 10000 倍换算成万元口径：{system_line}")

def test_format_rule_refs_keeps_superseded_without_pending():
    assert format_rule_refs([{'id': 'ACC-IS-001', 'title': '旧版规则',
                              'status': 'superseded'}]) == 'ACC-IS-001 旧版规则'
    mixed = format_rule_refs([
        {'id': 'ACC-IS-001', 'title': '旧版规则', 'status': 'superseded'},
        {'id': 'RULE-PENDING', 'title': '规则待补充', 'status': 'missing'},
    ])
    assert 'ACC-IS-001' in mixed
    assert '规则待补充' in mixed
