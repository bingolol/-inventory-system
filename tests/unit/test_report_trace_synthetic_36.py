"""虚拟警告行（IS-0/BS-0）的下钻与说明草稿：展示警告来源，不按报表行查询。"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode

from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from schemas.report_contract import ReportExplanationDraftRequest
from services import report_contract, report_explanation_template
from services.report_trace import build_number_trace
from services.report_versions import current_report
from tests.factories import ensure_default_account

ANCHOR = 'monthly:2026-09-01:2026-09-30'
PERIOD = ('2026-09-01', '2026-09-30')


def _ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == 'test').one()


def _la(db, code):
    return db.query(LedgerAccount).join(
        Ledger, LedgerAccount.ledger_id == Ledger.id,
    ).filter(Ledger.code == 'test', LedgerAccount.code == code).one()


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


def _seed_report(db):
    _move(db, [('1122', Decimal('1000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('1000'))], name='收入')
    db.flush()
    return current_report(db, 1, 'monthly', '2026-09-30')


def _warning(db, *, row_code, column_code, check_code, field_label, source_text, category='must_fix'):
    warning, _created = report_contract.upsert_internal_warning(
        db, 1, anchor=ANCHOR, report_type='monthly',
        period_start=PERIOD[0], period_end=PERIOD[1], version_id=None,
        check_code=check_code, row_code=row_code, column_code=column_code,
        field_label=field_label, current_value=None, expected_value=None,
        source_text=source_text, category=category,
    )
    db.flush()
    return warning


@pytest.fixture
def report(db):
    _ledger(db)
    return _seed_report(db)


def _trace(db, warning, **kwargs):
    return build_number_trace(
        db, 1, statement='income_statement', line=warning.row_code,
        anchor=ANCHOR, warning_id=warning.id, **kwargs,
    )


def test_missing_depreciation_warning_trace_uses_warning_source(db, report):
    warning = _warning(
        db, row_code='IS-0', column_code='period_amount', check_code='missing_depreciation',
        field_label='联想Q7显示器',
        source_text='缺少折旧流水：2026-07、2026-08；请审阅资产并通过正式计提入口处理',
    )

    trace = _trace(db, warning)

    assert trace['line']['code'] == 'IS-0'
    assert trace['line']['label'] == '联想Q7显示器'
    assert trace['amount'] is None
    assert trace['coverage_status'] == 'unknown'
    assert '缺少折旧流水' in trace['source_summary']
    assert [row['id'] for row in trace['warnings']] == [warning.id]
    assert any('不是报表行' in item['message'] or '内部校验' in item['message']
               for item in trace['unknowns'])


def test_opening_balance_warning_trace_uses_warning_source(db, report):
    warning = _warning(
        db, row_code='BS-0', column_code='end_amount', check_code='opening_balance_check',
        field_label='年初余额核对',
        source_text='没有 2025-12-31 的年度报表保存版本，年初余额不能判定为通过；请先保存上一年度年报，或记录决定',
    )

    trace = build_number_trace(
        db, 1, statement='balance_sheet', line='BS-0', anchor=ANCHOR,
        warning_id=warning.id,
    )

    assert trace['line']['code'] == 'BS-0'
    assert trace['amount'] is None
    assert trace['coverage_status'] == 'unknown'
    assert '2025-12-31' in trace['source_summary']


def test_warning_draft_for_synthetic_row_does_not_use_line_zero(db, report):
    warning = _warning(
        db, row_code='IS-0', column_code='period_amount', check_code='missing_depreciation',
        field_label='联想Q7显示器',
        source_text='缺少折旧流水：2026-07、2026-08；请审阅资产并通过正式计提入口处理',
    )

    preview = report_explanation_template.build_preview(
        db, 1, ReportExplanationDraftRequest(warning_id=warning.id))

    assert '第0行' not in preview['title']
    assert '联想Q7显示器' in preview['title']
    assert '缺少折旧流水' in preview['body_plain']
    assert '内部校验提示' in preview['body_plain']
    assert '税务网页提示' not in preview['body_plain']
    assert '第0行' not in preview['body_plain']
    assert preview['target_key'] == 'income_statement:IS-0'
    # A different valid column of the same statement is still a different target.
    with pytest.raises(BusinessError) as exc:
        _trace(db, warning, column='cumulative_amount')
    assert exc.value.code == ErrorCode.REPORT_TRACE_INVALID


def test_real_row_still_uses_normal_trace_when_warning_id_present(db, report):
    warning = _warning(
        db, row_code='BS-36', column_code='end_amount', check_code='expense_detail_classification_missing',
        field_label='应交税费',
        source_text='测试警告',
    )
    warning.row_code = 'BS-36'
    warning.column_code = 'end_amount'
    db.flush()

    trace = build_number_trace(
        db, 1, statement='balance_sheet', line='BS-36', anchor=ANCHOR,
        warning_id=warning.id,
    )

    assert trace['line']['row'] == 36
    # 键缺失时 .get() 也返回 None，原断言会被「压根没这个键」满足。
    # 真行下钻必须真的走普通 trace 分支：有报表行身份、有覆盖结论、没有 synthetic 标记。
    assert 'synthetic_warning' not in trace, trace.get('synthetic_warning')
    assert trace['line']['code'] == 'BS-36', trace['line']
    assert trace['coverage_status'] in ('complete', 'partial', 'unknown'), trace
    assert trace['amount'] is not None, trace
    # synthetic 分支的 status 恒为 unknown 且没有 unknowns 之外的取数结论；
    # 真行必须带出自己的 components 结论（哪怕为空也要有 unknowns 说明）
    assert 'components' in trace and isinstance(trace['components'], list), trace
    assert trace['unknowns'], "真行无组件时必须给出未解释差额说明，不能静默"
