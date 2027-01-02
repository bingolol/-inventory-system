"""#32-A 全行下钻：通用组成项、无取数键提示与 coverage 语义。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
from errors import BusinessError, ErrorCode
from services.report_statements import read_balance_sheet, read_cash_flow_statement
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from knowledge.report_rows import TEMPLATE_EXTRA_KEYS, TEMPLATE_REPORT_ROWS
from operation_result import EntityType
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_knowledge import KnowledgeRule, KnowledgeRuleGap, KnowledgeRuleLink, KnowledgeRuleSource
from models_reporting import (
    ReportBaselineDecision, ReportEvidence, ReportEvidenceReview, ReportExplanationDraft,
    ReportSourceLink, ReportVersion, ReportWarning,
)
from services.report_identity import report_fingerprint
from services.report_trace import build_number_trace
from services.report_versions import current_report
from tests.factories import ensure_default_account
from utils import Q2, _d

ANCHOR = 'monthly:2026-09-01:2026-09-30'


db = command_fixtures.signed_db


def _ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == 'test').one()


def _account_id(db):
    return db.query(models.Account).filter(models.Account.code == 'test').one().id


def _la(db, code):
    return db.query(LedgerAccount).join(
        Ledger, LedgerAccount.ledger_id == Ledger.id,
    ).filter(Ledger.code == 'test', LedgerAccount.code == code).one()


def _move(db, lines, move_date=date(2026, 9, 10), name='测试凭证',
          source_type=None, source_id=None, state='posted'):
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type='manual',
                       date_l1=move_date, state=state,
                       source_type=source_type, source_id=source_id)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, code).id,
                               debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _seed_ledger(db):
    """收入、成本、费用、税费和两条现金流水，覆盖三张报表样例行。"""
    _move(db, [('1122', Decimal('10000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('10000'))], name='收入')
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
    bank = models.BankAccount(account_id=_account_id(db), bank_name='虚构银行', account_number='TRACE-32',
                              balance_l4=Decimal('300'))
    db.add(bank)
    db.flush()
    db.add(models.BankTransaction(is_reversed=False,
        account_id=_account_id(db), bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal('300'), balance_after_l4=Decimal('300'),
        transaction_date_l1=datetime(2026, 9, 12),
        flow_category_l2='operating', cash_flow_item_code_l2='CF01',
        description='虚构销售收款',
    ))
    db.add(models.CashFlowTransaction(
        account_id=_account_id(db), type='inflow', amount_l1=Decimal('200'),
        flow_category_l2='operating', cash_flow_item_code_l2='CF01',
        transaction_date_l1=datetime(2026, 9, 13), description='虚构现金销售',
    ))
    db.flush()
    return current_report(db, _account_id(db), 'monthly', '2026-09-30')


@pytest.fixture
def report(db):
    _ledger(db)
    return _seed_ledger(db)


def _trace(db, statement, line, **kwargs):
    return build_number_trace(db, _account_id(db), statement=statement, line=str(line),
                              anchor=ANCHOR, **kwargs)


def _component_total(trace):
    return sum((_d(item['amount']) for item in trace['components']), Decimal('0'))


def _assert_components_balance(trace):
    """组件合计 + 未解释差额必须等于行金额。

    amount 为 None 时不静默跳过：金额缺失本身就是必须被看见的结论，
    要么给出 unknown 覆盖状态并登记原因，要么这条断言失败。
    """
    if trace['amount'] is None:
        assert trace['coverage_status'] == 'unknown', trace
        assert trace['unknowns'], f"金额缺失却没有登记原因: {trace}"
        return
    assert (_component_total(trace) + _d(trace['unexplained_balance'])).quantize(Q2) == _d(trace['amount'])


@pytest.mark.parametrize('statement,line,expected_amount', [
    ('balance_sheet', 4, '10000.00'),
    ('balance_sheet', 9, '2000.00'),
    ('balance_sheet', 15, '12000.00'),
    ('balance_sheet', 39, '200.00'),
    ('balance_sheet', 51, '6650.00'),
    ('income_statement', 1, '10000.00'),
    ('income_statement', 21, '6750.00'),
    ('income_statement', 31, '100.00'),
    ('income_statement', 32, '6650.00'),
    ('cash_flow_statement', 1, '500.00'),
    ('cash_flow_statement', 7, '500.00'),
    ('cash_flow_statement', 20, '500.00'),
])
def test_sample_rows_have_components_and_exact_balance(db, report, statement, line,
                                                       expected_amount):
    trace = _trace(db, statement, line)
    assert trace['amount'] == expected_amount, trace
    assert trace['components'], trace
    assert trace['coverage_status'] == 'complete', trace
    _assert_components_balance(trace)


def test_all_rows_without_data_keys_return_unknown_with_reason(db, report):
    no_key_rows = [
        (statement, line_no)
        for statement, rows in TEMPLATE_REPORT_ROWS.items()
        for line_no, _name, keys in rows
        if not keys and not TEMPLATE_EXTRA_KEYS.get((statement, line_no))
    ]
    # 不断死总行数：模板增删一行会让这条红，但红的原因不是账错。
    # 真正的判据是「无取数键的行必须判 unknown 并登记原因」，
    # 先钉非空（否则下面的循环零次执行、等于零断言）
    assert no_key_rows, "模板里应有至少一行无取数键的行"
    for statement, line_no in no_key_rows:
        trace = _trace(db, statement, line_no)
        assert trace['components'] == []
        assert trace['coverage_status'] == 'unknown'
        assert any(item['code'] == 'no_data_keys' for item in trace['unknowns']), trace


def test_key_rows_always_balance_with_unexplained_amount(db, report):
    for statement, rows in TEMPLATE_REPORT_ROWS.items():
        for line_no, _name, _keys in rows:
            trace = _trace(db, statement, line_no)
            _assert_components_balance(trace)
            if trace['components']:
                assert trace['coverage_status'] in ('complete', 'partial')
            else:
                assert trace['coverage_status'] == 'unknown'


def test_zero_amount_key_row_is_drillable_and_not_reported_as_zero_source(db):
    _ledger(db)
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    trace = _trace(db, 'balance_sheet', 5)
    assert trace['amount'] == '0.00'
    assert trace['components'] == []
    assert trace['coverage_status'] == 'unknown'
    assert any(item['code'] == 'no_components' for item in trace['unknowns']), trace


def _receivable_opening(db):
    _ledger(db)
    opening = models.OpeningBalance(
        account_id=_account_id(db), date_l1=date(2026, 1, 1),
        accounts_receivable_l1=Decimal('100.00'), paid_in_capital_l1=Decimal('100.00'),
    )
    db.add(opening)
    db.flush()
    return opening


@pytest.mark.parametrize("read", [
    pytest.param(lambda db, aid: read_balance_sheet(db, aid, "2026-09-30"), id="balance-sheet"),
    pytest.param(lambda db, aid: current_report(db, aid, "monthly", "2026-09-30"), id="worksheet"),
    pytest.param(lambda db, aid: _trace(db, "balance_sheet", 4), id="drilldown"),
])
def test_unposted_opening_is_a_gap_not_zero(db, read):
    opening = _receivable_opening(db)
    with pytest.raises(BusinessError) as exc:
        read(db, opening.account_id)
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert "应收账款" in str(exc.value)
    assert "2026-01-01" in str(exc.value)


@pytest.mark.parametrize("case", [
    "other-source", "other-id", "wrong-date", "missing-debit", "missing-credit", "wrong-side", "draft",
])
def test_only_matching_posted_opening_lines_count(db, case):
    opening = _receivable_opening(db)
    debit = "1002" if case == "missing-debit" else "1122"
    credit = "2202" if case == "missing-credit" else "3001"
    if case == "wrong-side":
        debit, credit = credit, debit
    _move(db, [
        (debit, Decimal("100"), Decimal("0")),
        (credit, Decimal("0"), Decimal("100")),
    ], move_date=date(2026, 1, 2) if case == "wrong-date" else opening.date_l1,
        source_type="manual" if case == "other-source" else EntityType.OPENING_BALANCE.value,
        source_id=opening.id + 1 if case == "other-id" else opening.id,
        state="draft" if case == "draft" else "posted")
    with pytest.raises(BusinessError) as exc:
        read_balance_sheet(db, opening.account_id, "2026-09-30")
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert ("应收账款" in str(exc.value)) == (case != "missing-credit")
    assert ("实收资本" in str(exc.value)) == (case != "missing-debit")


def test_posted_opening_retained_earnings_count_once(db):
    from commands.base import dispatch
    from commands.finance_commands import CreateOpeningBalance

    _ledger(db)
    aid = _account_id(db)
    dispatch(CreateOpeningBalance(
        account_id=aid, operator="user", date="2026-01-01",
        bank_balance=Decimal("100"), retained_earnings=Decimal("100"),
    ), db)
    sheet = read_balance_sheet(db, aid, "2026-09-30")
    assert sheet["retained_earnings"] == sheet["total_equity"] == 100
    assert sheet["monetary_funds"] == 100
    trace = _trace(db, "balance_sheet", 51)
    assert trace["amount"] == "100.00"
    assert _component_total(trace) == Decimal("100.00"), trace["components"]
    assert trace["coverage_status"] == "complete"
    source = trace["components"][0]["sources"][0]
    assert source["source_type"] == "account_move"
    move = db.get(AccountMove, int(source["source_id"]))
    assert move.source_type == EntityType.OPENING_BALANCE.value
    assert move.source_id == db.query(models.OpeningBalance).filter_by(account_id=aid).one().id

    _move(db, [("1002", Decimal("20"), Decimal("0")), ("6001", Decimal("0"), Decimal("20"))])
    before = _trace(db, "balance_sheet", 51)
    _move(db, [("6001", Decimal("20"), Decimal("0")), ("4103", Decimal("0"), Decimal("20"))],
          move_date=date(2026, 9, 30), source_type="period_close")
    after = _trace(db, "balance_sheet", 51)
    for result in (before, after):
        assert result["amount"] == "120.00"
        assert _component_total(result) == Decimal("120.00")
        assert result["coverage_status"] == "complete"


def test_posted_opening_can_be_settled_to_a_true_zero(db):
    opening = _receivable_opening(db)
    _move(db, [("1122", Decimal("100"), Decimal("0")), ("3001", Decimal("0"), Decimal("100"))],
          move_date=opening.date_l1, source_type=EntityType.OPENING_BALANCE.value, source_id=opening.id)
    assert read_balance_sheet(db, opening.account_id, "2026-01-01")["accounts_receivable"] == 100
    _move(db, [("1002", Decimal("100"), Decimal("0")), ("1122", Decimal("0"), Decimal("100"))])
    assert read_balance_sheet(db, opening.account_id, "2026-09-30")["accounts_receivable"] == 0
    assert _trace(db, "balance_sheet", 4)["amount"] == "0.00"


def test_zero_future_and_reversed_openings_do_not_block_reports(db):
    _ledger(db)
    aid = _account_id(db)
    db.add_all([
        models.OpeningBalance(account_id=aid, date_l1=date(2026, 1, 1)),
        models.OpeningBalance(account_id=aid, date_l1=date(2026, 2, 1),
                              bank_balance_l1=Decimal("40"), is_reversed=True),
        models.OpeningBalance(account_id=aid, date_l1=date(2026, 10, 1),
                              bank_balance_l1=Decimal("40"), paid_in_capital_l1=Decimal("40")),
    ])
    db.flush()
    assert read_balance_sheet(db, aid, "2026-09-30")["monetary_funds"] == 0
    with pytest.raises(BusinessError) as exc:
        read_cash_flow_statement(db, aid, "2026-10-01", "2026-10-31")
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert "银行存款" in str(exc.value)


def test_settled_inventory_does_not_reintroduce_opening_stock(db):
    from commands.base import dispatch
    from commands.finance_commands import CreateOpeningBalance

    _ledger(db)
    dispatch(CreateOpeningBalance(
        account_id=_account_id(db), operator="user", date="2026-01-01",
        inventory_value=Decimal("100"), paid_in_capital=Decimal("100"),
        bank_balance=Decimal("0"),
    ), db)
    assert _component_total(_trace(db, "balance_sheet", 9)) == Decimal("100")
    _move(db, [("6401", Decimal("100"), Decimal("0")), ("1405", Decimal("0"), Decimal("100"))])
    trace = _trace(db, "balance_sheet", 9)
    assert trace["amount"] == "0.00"
    assert trace["components"] == []


def test_inventory_drilldown_components_include_work_in_progress(db):
    """存货下钻的组成项与报表取数必须同一套科目：在产品 4001 不能漏。"""
    _ledger(db)
    _move(db, [('1403', Decimal('5000'), Decimal('0')),
               ('2202', Decimal('0'), Decimal('5000'))], name='买材料')
    _move(db, [('4001', Decimal('1200'), Decimal('0')),
               ('1403', Decimal('0'), Decimal('1200'))], name='项目领用')
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    trace = _trace(db, 'balance_sheet', 9)
    assert trace['amount'] == '5000.00', trace
    assert '4001' in {item['account_code'] for item in trace['components']}, trace
    assert trace['coverage_status'] == 'complete', trace
    _assert_components_balance(trace)


def test_components_carry_account_code_sources_and_rules(db, report):
    rule = KnowledgeRule(
        rule_id='ACC-GL-1122', version=1, domain='accounting', scope='global',
        title='应收账款列示', body='测试正文', conditions={}, effective_from='2020-01-01',
        effective_to=None, status='active', verification_status='verified',
        verification_note='', examples=[], common_errors=[],
    )
    db.add(rule)
    db.flush()
    db.add(KnowledgeRuleSource(
        rule_version_id=rule.id, source_type='regulation', title='测试依据',
        document_no='TEST-001', url='', publish_date='2020-01-01',
        review_date='2020-01-02', excerpt='', is_primary=True,
    ))
    db.add(KnowledgeRuleLink(rule_version_id=rule.id, target_type='account',
                             target_key='1122'))
    db.flush()

    trace = _trace(db, 'balance_sheet', 4)
    component = next(item for item in trace['components'] if item['account_code'] == '1122')
    assert _d(component['amount']) == Decimal('10000.00')
    assert component['sources'] and component['sources'][0]['source_type'] == 'account_move'
    assert 'ACC-GL-1122' in component['rule_ids']
    assert 'ACC-GL-1122' in {item['id'] for item in trace['rules']}


def test_cash_flow_components_use_transaction_sources_not_ledger_accounts(db, report):
    trace = _trace(db, 'cash_flow_statement', 1)
    types = {source['source_type']
             for component in trace['components'] for source in component['sources']}
    # #210：流水来源类型取 EntityType 成员，不再用 bank_txn/cash_txn 这类第三种写法
    assert types == {EntityType.BANK_ENTRY.value, EntityType.CASH_FLOW.value}, trace
    assert all(component['account_code'] == '' for component in trace['components'])
    assert '流水' in ' '.join(component['label'] for component in trace['components'])


def test_anchor_and_saved_version_share_amount_but_missing_frozen_components_stay_unknown(db, report):
    version = ReportVersion(
        account_id=_account_id(db), report_type='monthly', reference_date='2026-09-30',
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note='T3 一致性', snapshot=report,
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()

    live = _trace(db, 'income_statement', 1)
    saved = _trace(db, 'income_statement', 1, version_id=version.id)
    assert saved['amount'] == live['amount']
    assert live['components'] and _component_total(live) == _d(live['amount'])
    assert saved['components'] == [] and saved['coverage_status'] == 'unknown'
    assert saved['difference']['amount'] is None and saved['unexplained_balance'] is None
    assert any(item['code'] == 'historical_components_unavailable' for item in saved['unknowns'])
    assert saved['rules_basis'] == 'current_catalog_as_of_period'
    assert [item['id'] for item in saved['warnings']] == [item['id'] for item in live['warnings']]
    assert saved['period'] == live['period']
    assert saved['period'] == f"{report['period_start']}~{report['period_end']}"


def test_expense_detail_row_uses_expense_category_not_whole_account(db):
    _ledger(db)
    _seed_ledger(db)
    expense = models.Expense(
        account_id=_account_id(db), category='广告费', functional_category='销售费用',
        amount_l1=Decimal('33.21'), expense_date_l1=datetime(2026, 9, 11),
        payment_method='company', payment_status='unpaid',
    )
    db.add(expense)
    db.flush()
    _move(db, [('6602', Decimal('33.21'), Decimal('0')),
               ('2241', Decimal('0'), Decimal('33.21'))],
          move_date=date(2026, 9, 11), name='广告费',
          source_type='expense', source_id=expense.id)
    current_report(db, _account_id(db), 'monthly', '2026-09-30')

    trace = _trace(db, 'income_statement', 13)
    assert trace['amount'] == '33.21'
    assert [item['account_code'] for item in trace['components']] == ['6602']
    assert _d(trace['components'][0]['amount']) == Decimal('33.21')
    assert trace['coverage_status'] == 'complete'


def test_goods_repair_trace_excludes_repair_category(db):
    """第 12 行只认“商品维修费”；“维修”类费用生成器不计入，下钻也不能算进来。"""
    _ledger(db)
    _seed_ledger(db)
    repair = models.Expense(
        account_id=_account_id(db), category='维修', functional_category='销售费用',
        amount_l1=Decimal('120'), expense_date_l1=datetime(2026, 9, 5),
        payment_method='company', payment_status='paid',
    )
    goods_repair = models.Expense(
        account_id=_account_id(db), category='商品维修费', functional_category='销售费用',
        amount_l1=Decimal('300'), expense_date_l1=datetime(2026, 9, 6),
        payment_method='company', payment_status='paid',
    )
    db.add_all([repair, goods_repair])
    db.flush()
    _move(db, [('6602', Decimal('120'), Decimal('0')), ('1002', Decimal('0'), Decimal('120'))],
          move_date=date(2026, 9, 5), name='维修费',
          source_type='expense', source_id=repair.id)
    _move(db, [('6602', Decimal('300'), Decimal('0')), ('1002', Decimal('0'), Decimal('300'))],
          move_date=date(2026, 9, 6), name='商品维修费',
          source_type='expense', source_id=goods_repair.id)
    current_report(db, _account_id(db), 'monthly', '2026-09-30')

    trace = _trace(db, 'income_statement', 12)
    assert trace['amount'] == '300.00'
    assert len(trace['components']) == 1
    assert _d(trace['components'][0]['amount']) == Decimal('300.00')
    assert trace['coverage_status'] == 'complete'
    _assert_components_balance(trace)


def test_annual_prior_column_traces_prior_year_vouchers(db):
    """年报“上年”列下钻必须取上年区间，金额不得按本期凭证缩放。"""
    _ledger(db)
    _move(db, [('1122', Decimal('800'), Decimal('0')), ('6001', Decimal('0'), Decimal('800'))],
          move_date=date(2025, 6, 15), name='上年收入')
    _move(db, [('1122', Decimal('10000'), Decimal('0')), ('6001', Decimal('0'), Decimal('10000'))],
          move_date=date(2026, 3, 10), name='本年收入')
    current_report(db, _account_id(db), 'annual', '2026-12-31')

    trace = build_number_trace(db, _account_id(db), statement='income_statement', line='1',
                               anchor='annual:2026-01-01:2026-12-31', column='prior_amount')
    assert trace['amount'] == '800.00'
    assert len(trace['components']) == 1
    assert _d(trace['components'][0]['amount']) == Decimal('800.00')
    assert trace['components'][0]['period'] == '2025-06-15'
    assert trace['coverage_status'] == 'complete'
    _assert_components_balance(trace)


def test_interest_row_traces_bank_inflow_only(db):
    """第 19 行利息下钻与生成器同口径：只算银行流水 inflow，手续费不算且不缩放。"""
    _ledger(db)
    account_id = _account_id(db)
    bank = models.BankAccount(account_id=account_id, bank_name='虚构银行',
                              account_number='INT-1', balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    interest_txn = models.BankTransaction(is_reversed=False,
        account_id=account_id, bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal('100'), balance_after_l4=Decimal('100'),
        transaction_date_l1=datetime(2026, 9, 12), flow_category_l2='operating',
        cash_flow_item_code_l2='CF01', description='银行利息入账',
    )
    fee_txn = models.BankTransaction(is_reversed=False,
        account_id=account_id, bank_account_id=bank.id, transaction_type='outflow',
        amount_l1=Decimal('50'), balance_after_l4=Decimal('50'),
        transaction_date_l1=datetime(2026, 9, 13), flow_category_l2='operating',
        cash_flow_item_code_l2='CF01', description='银行手续费',
    )
    db.add_all([interest_txn, fee_txn])
    db.flush()
    _move(db, [('1002', Decimal('100'), Decimal('0')), ('6603', Decimal('0'), Decimal('100'))],
          move_date=date(2026, 9, 12), name='银行利息',
          source_type='bank_entry', source_id=interest_txn.id)
    _move(db, [('6603', Decimal('50'), Decimal('0')), ('1002', Decimal('0'), Decimal('50'))],
          move_date=date(2026, 9, 13), name='银行手续费',
          source_type='bank_entry', source_id=fee_txn.id)
    current_report(db, account_id, 'annual', '2026-12-31')

    trace = build_number_trace(db, account_id, statement='income_statement', line='19',
                               anchor='annual:2026-01-01:2026-12-31', column='cumulative_amount')
    assert trace['amount'] == '-100.00'
    assert len(trace['components']) == 1
    assert _d(trace['components'][0]['amount']) == Decimal('-100.00')
    # 组成项必须来自利息凭证本身：旧实现把手续费按比例缩放凑数，来源会是两条。
    assert [src['note'] for src in trace['components'][0]['sources']] == ['银行利息']
    assert trace['coverage_status'] == 'complete'
    _assert_components_balance(trace)


def test_prior_column_without_prior_periods_degrades_gracefully(db):
    """快照缺上年期间时不崩溃：组成项为空、覆盖率 unknown，不虚构金额。"""
    _ledger(db)
    _seed_ledger(db)
    report = current_report(db, _account_id(db), 'annual', '2026-12-31')
    report['periods'].pop('prior_year_start')
    report['periods'].pop('prior_year_end')
    version = ReportVersion(
        account_id=_account_id(db), report_type='annual', reference_date='2026-12-31',
        period_start='2026-01-01', period_end='2026-12-31',
        basis_note='缺上年期间降级测试', snapshot=report,
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()

    trace = build_number_trace(db, _account_id(db), statement='income_statement', line='1',
                               version_id=version.id, column='prior_amount')
    assert trace['components'] == []
    assert trace['coverage_status'] == 'unknown'


def test_saved_amount_does_not_receive_scaled_or_recalculated_current_components(db):
    """旧版本与当前金额不一致时，当前组成不缩放，也不标成历史组成。"""
    _ledger(db)
    _seed_ledger(db)
    expense = models.Expense(
        account_id=_account_id(db), category='商品维修费', functional_category='销售费用',
        amount_l1=Decimal('300'), expense_date_l1=datetime(2026, 9, 6),
        payment_method='company', payment_status='paid',
    )
    db.add(expense)
    db.flush()
    _move(db, [('6602', Decimal('300'), Decimal('0')), ('1002', Decimal('0'), Decimal('300'))],
          move_date=date(2026, 9, 6), name='商品维修费',
          source_type='expense', source_id=expense.id)
    report = current_report(db, _account_id(db), 'monthly', '2026-09-30')
    row = next(item for item in report['income_statement'] if item['line_no'] == 12)
    row['period_amount'] = 200.0
    version = ReportVersion(
        account_id=_account_id(db), report_type='monthly',
        reference_date='2026-09-30',
        period_start='2026-09-01', period_end='2026-09-30',
        basis_note='差额不缩放测试', snapshot=report,
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()

    trace = build_number_trace(db, _account_id(db), statement='income_statement', line='12',
                               version_id=version.id)
    assert trace['amount'] == '200.00'
    assert trace['components'] == [] and trace['coverage_status'] == 'unknown'
    assert trace['unexplained_balance'] is None and trace['difference']['amount'] is None
    assert any(item['code'] == 'historical_components_unavailable' for item in trace['unknowns'])
    live = build_number_trace(db, _account_id(db), statement='income_statement', line='12',
                              anchor='monthly:2026-09-01:2026-09-30')
    assert live['amount'] == '300.00'
    assert _component_total(live) == Decimal('300.00') and live['coverage_status'] == 'complete'


def _knowledge_rule(db, rule_id, links, *, body='测试正文', common_errors=None):
    """插入带来源和目标链接的规则版本，用于下钻中的规则/税种口径测试。"""
    rule = KnowledgeRule(
        rule_id=rule_id, version=1, domain='tax' if rule_id.startswith('TAX-') else 'accounting',
        scope='global', title=f'{rule_id} 标题', body=body, conditions={},
        effective_from='2020-01-01', effective_to=None, status='active',
        verification_status='verified', verification_note='', examples=[],
        common_errors=common_errors or [],
    )
    db.add(rule)
    db.flush()
    db.add(KnowledgeRuleSource(
        rule_version_id=rule.id, source_type='regulation', title='测试依据',
        document_no='TEST-001', url='https://example.invalid/rule',
        publish_date='2020-01-01', review_date='2026-10-01', excerpt='测试条款',
        is_primary=True,
    ))
    for target_type, target_key in links:
        db.add(KnowledgeRuleLink(rule_version_id=rule.id, target_type=target_type,
                                 target_key=target_key))
    db.flush()
    return rule


def test_trace_returns_row_source_links_and_one_line_summary(db, report):
    db.add(ReportSourceLink(
        account_id=_account_id(db), target_type='report_line', target_key='balance_sheet:BS-39',
        source_type='account_move', source_id='9001', role='evidence',
        amount=Decimal('200.00'), period='2026-09-10', verification='system_query',
        note='房租付款凭证',
    ))
    db.add(ReportSourceLink(
        account_id=_account_id(db), target_type='report_line', target_key='balance_sheet:39',
        source_type='user_statement', source_id='note-39', role='evidence',
        amount=None, period=None, verification='user_stated', note='用户口述来源',
    ))
    db.flush()
    trace = _trace(db, 'balance_sheet', 39)
    assert [link['note'] for link in trace['source_links']] == ['房租付款凭证', '用户口述来源']
    assert trace['source_summary'] == '行级来源：房租付款凭证 等 2 条'
    assert trace['source_summary'].count('\n') == 0


def test_trace_source_summary_uses_component_when_no_row_links(db, report):
    trace = _trace(db, 'balance_sheet', 39)
    assert trace['source_summary'].startswith('其他应付款 200.00')
    assert '等 1 项' not in trace['source_summary']


def test_trace_source_summary_is_not_zero_when_no_components(db, report):
    trace = _trace(db, 'balance_sheet', 5)
    assert trace['components'] == []
    assert trace['source_summary'] == '无逐笔来源'


def test_trace_pending_rule_carries_explicit_gap_reason(db, report):
    db.add(KnowledgeRuleGap(
        target_type='report_line', target_key='balance_sheet:39', scope='global',
        scope_key='global', reason='个人垫付规则待补充', status='waived', source_note='',
    ))
    db.flush()
    trace = _trace(db, 'balance_sheet', 39)
    pending = next(rule for rule in trace['rules'] if rule['id'] == 'RULE-PENDING')
    assert pending['gap_reason'] == '个人垫付规则待补充'


def test_component_exposes_tax_rule_ids_and_account_gap_reason(db, report):
    _knowledge_rule(db, 'ACC-GL-222110', [('account', '222110')],
                    body='应交城建税按实际缴纳的增值税计算。',
                    common_errors=['把附加税计入管理费用'])
    _knowledge_rule(db, 'TAX-SUR-TEST', [('tax_type', 'surcharge')],
                    body='附加税以实际缴纳的流转税为计税依据。')
    db.add(KnowledgeRuleGap(
        target_type='account', target_key='1405', scope='global', scope_key='global',
        reason='存货科目规则待补充', status='waived', source_note='',
    ))
    db.flush()

    trace = _trace(db, 'balance_sheet', 36)
    component = next(item for item in trace['components']
                     if item['account_code'] == '222110')
    assert component['tax_rule_ids'] == ['TAX-SUR-TEST']
    assert 'TAX-SUR-TEST' in trace['tax_rule_ids']
    assert 'TAX-SUR-TEST' in component['rule_ids']

    inventory = _trace(db, 'balance_sheet', 9)
    stock = next(item for item in inventory['components']
                 if item['account_code'] == '1405')
    assert stock['rule_ids'] == []
    assert stock['gap_reason'] == '存货科目规则待补充'


# ═══════════════════════════════════════════════════════════
# #34-B T5 变化解释
# ═══════════════════════════════════════════════════════════

def _version_at_period(db, report_type, period_end, basis_note='T5 上期保存版本'):
    snapshot = current_report(db, _account_id(db), report_type, period_end)
    version = ReportVersion(
        account_id=_account_id(db), report_type=report_type, reference_date=period_end,
        period_start=snapshot['period_start'], period_end=snapshot['period_end'],
        basis_note=basis_note, snapshot=snapshot,
        snapshot_sha256=report_fingerprint(snapshot),
    )
    db.add(version)
    db.flush()
    return version


def _historical_evidence(db, version, values):
    evidence = ReportEvidence(
        account_id=_account_id(db), version_id=version.id, kind='historical_report',
        filename='虚构历史报表.pdf', content=b'historical-report',
        sha256='f' * 64, extraction={'extracted_text': '', 'candidates': []},
    )
    db.add(evidence)
    db.flush()
    db.add(ReportEvidenceReview(
        account_id=_account_id(db), evidence_id=evidence.id, revision=1,
        payload={'values': values, 'note': '已查看原件并逐项核对',
                 'taxpayer_name': version.snapshot['taxpayer_name'],
                 'period_start': version.period_start, 'period_end': version.period_end},
    ))
    db.flush()
    return evidence


def test_bs_comparison_is_end_vs_start_with_component_changes(db, report):
    _move(db, [('1122', Decimal('150'), Decimal('0')),
               ('2241', Decimal('0'), Decimal('150'))],
          move_date=date(2025, 12, 31), name='上年个人垫付')
    trace = _trace(db, 'balance_sheet', 39)
    comparison = trace['comparison']

    assert trace['amount'] == '350.00'
    assert comparison['available'] is True
    assert comparison['basis'] == 'year_start'
    assert comparison['basis_label'] == '期末 vs 年初'
    assert comparison['current_label'] == '期末'
    assert comparison['prior_label'] == '年初'
    assert comparison['current_amount'] == '350.00'
    assert comparison['prior_amount'] == '150.00'
    assert comparison['change_amount'] == '200.00'
    assert comparison['change_direction'] == 'increase'
    assert comparison['prior_source'] == 'report_snapshot'
    assert comparison['prior_source_label'] == '报表年初列'
    assert comparison['prior_version_id'] is None
    assert comparison['attribution_status'] == 'available'
    change = next(item for item in comparison['component_changes']
                  if item['account_code'] == '2241')
    assert change['current_amount'] == '350.00'
    assert change['prior_amount'] == '150.00'
    assert change['change_amount'] == '200.00'
    assert comparison['unexplained_change'] == '0.00'
    assert comparison['readonly'] is True


def test_comparison_without_components_says_attribution_pending(db, report):
    comparison = _trace(db, 'balance_sheet', 5)['comparison']
    assert comparison['available'] is True
    assert comparison['change_amount'] == '0.00'
    assert comparison['component_changes'] == []
    assert comparison['attribution_status'] == 'pending'
    assert '变化归因待补充' in comparison['attribution_note']


def test_bs_comparison_treats_known_zero_opening_as_zero(db, report):
    comparison = _trace(db, 'balance_sheet', 39)['comparison']
    assert comparison['prior_amount'] == '0.00'
    assert comparison['change_amount'] == '200.00'
    change = next(item for item in comparison['component_changes']
                  if item['account_code'] == '2241')
    assert change['prior_amount'] == '0.00'
    assert change['change_amount'] == '200.00'
    assert comparison['attribution_status'] == 'available'
    assert comparison['unexplained_change'] == '0.00'


def test_is_comparison_uses_saved_prior_period_version(db, report):
    _move(db, [('1122', Decimal('8000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('8000'))],
          move_date=date(2026, 8, 15), name='八月收入')
    version = _version_at_period(db, 'monthly', '2026-08-31')
    trace = _trace(db, 'income_statement', 1)
    comparison = trace['comparison']

    assert trace['amount'] == '10000.00'
    assert comparison['available'] is True
    assert comparison['basis'] == 'prior_period'
    assert comparison['basis_label'] == '本期 vs 上期'
    assert comparison['prior_period'] == '2026-08-01~2026-08-31'
    assert comparison['prior_source'] == 'saved_version'
    assert comparison['prior_source_label'] == '保存版本'
    assert comparison['prior_version_id'] == version.id
    assert comparison['prior_amount'] == '8000.00'
    assert comparison['change_amount'] == '2000.00'
    assert comparison['change_direction'] == 'increase'
    assert comparison['attribution_status'] == 'pending'
    assert comparison['component_changes'] == []
    assert comparison['unexplained_change'] is None
    assert '未固化' in comparison['attribution_note']
    assert _component_total(trace) == Decimal('10000.00')


def test_is_comparison_recalculates_prior_period_when_not_saved(db, report):
    _move(db, [('1122', Decimal('8000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('8000'))],
          move_date=date(2026, 8, 15), name='八月收入')
    comparison = _trace(db, 'income_statement', 1)['comparison']
    assert comparison['prior_period'] == '2026-08-01~2026-08-31'
    assert comparison['prior_source'] == 'recalculated'
    assert comparison['prior_source_label'] == '实时重算'
    assert comparison['prior_version_id'] is None
    assert comparison['prior_amount'] == '8000.00'
    assert comparison['attribution_status'] == 'available'
    revenue_change = next(item for item in comparison['component_changes'] if item['account_code'] == '6001')
    assert (revenue_change['current_amount'], revenue_change['prior_amount'], revenue_change['change_amount']) == (
        '10000.00', '8000.00', '2000.00')
    assert comparison['unexplained_change'] == '0.00'


def test_quarterly_comparison_uses_previous_quarter(db, report):
    _move(db, [('1122', Decimal('4000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('4000'))],
          move_date=date(2026, 5, 10), name='二季度收入')
    trace = build_number_trace(db, _account_id(db), statement='income_statement', line='IS-1',
                               anchor='quarterly:2026-07-01:2026-09-30')
    comparison = trace['comparison']
    assert comparison['prior_period'] == '2026-04-01~2026-06-30'
    assert comparison['prior_source'] == 'recalculated'
    assert comparison['prior_amount'] == '4000.00'
    assert comparison['change_amount'] == '6000.00'


def test_cash_flow_comparison_uses_previous_month_transactions(db, report):
    bank = db.query(models.BankAccount).filter(
        models.BankAccount.account_number == 'TRACE-32').one()
    db.add(models.BankTransaction(is_reversed=False,
        account_id=_account_id(db), bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal('120'), balance_after_l4=Decimal('120'),
        transaction_date_l1=datetime(2026, 8, 12),
        flow_category_l2='operating', cash_flow_item_code_l2='CF01',
        description='八月虚构销售收款',
    ))
    db.flush()
    trace = _trace(db, 'cash_flow_statement', 1)
    comparison = trace['comparison']
    assert trace['amount'] == '500.00'
    assert comparison['prior_period'] == '2026-08-01~2026-08-31'
    assert comparison['prior_source'] == 'recalculated'
    assert comparison['prior_amount'] == '120.00'
    assert comparison['change_amount'] == '380.00'
    bank_change = next(item for item in comparison['component_changes']
                       if '银行流水' in item['label'])
    assert bank_change['current_amount'] == '300.00'
    assert bank_change['prior_amount'] == '120.00'
    assert bank_change['change_amount'] == '180.00'


def test_prior_year_column_keeps_comparison_unavailable(db, report):
    comparison = _trace(db, 'income_statement', 1, column='prior_amount')['comparison']
    assert comparison['available'] is False
    assert '上年列' in comparison['reason']
    assert comparison['readonly'] is True


def test_historical_report_shows_three_columns_and_keeps_92_87_out_of_profit(db, report):
    version = ReportVersion(
        account_id=_account_id(db), report_type='monthly', reference_date='2026-09-30',
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note='T5 历史衔接', snapshot=report,
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()
    _historical_evidence(db, version, [{
        'statement': 'balance_sheet', 'line_no': 51, 'column': 'end_amount',
        'amount': '6557.13', 'unit': '元', 'source': '旧报表第51行未分配利润',
    }])
    baseline = ReportBaselineDecision(
        account_id=_account_id(db), period=version.period_end, baseline_version_id=version.id,
        baseline_source='historical_report', decision_type='keep_difference',
        scope='balance_sheet',
        difference_items=[{'line_code': 'BS-51', 'amount': '92.87',
                           'reason': '旧表留存收益与账本利润差 92.87，保留历史衔接'}],
        status='active', revision=1, note='保留历史衔接差异', operator='user',
    evidence_refs=[],
    )
    db.add(baseline)
    db.flush()
    moves_before = db.query(AccountMove).count()
    versions_before = db.query(ReportVersion).count()
    warnings_before = db.query(ReportWarning).count()
    drafts_before = db.query(ReportExplanationDraft).count()

    trace = build_number_trace(db, _account_id(db), statement='balance_sheet', line='BS-51',
                               version_id=version.id)
    comparison = trace['comparison']
    assert trace['amount'] == '6650.00'
    assert comparison['change_amount'] == '6650.00'
    historical = comparison['historical'][0]
    assert historical['external_amount'] == '6557.13'
    assert historical['saved_amount'] == '6650.00'
    assert historical['current_amount'] == '6650.00'
    assert historical['difference'] == '-92.87'
    assert historical['current_difference'] == '-92.87'
    assert historical['source'] == '旧报表第51行未分配利润'
    assert '历史衔接差异' in comparison['historical_note']
    assert '不进入本期利润' in comparison['historical_note']
    assert f"基准决定 #{baseline.id}" in comparison['historical_note']

    assert db.query(AccountMove).count() == moves_before
    assert db.query(ReportVersion).count() == versions_before
    assert db.query(ReportWarning).count() == warnings_before
    assert db.query(ReportExplanationDraft).count() == drafts_before
    again = build_number_trace(db, _account_id(db), statement='balance_sheet', line='BS-51',
                               version_id=version.id)
    assert again['amount'] == '6650.00'
    assert again['comparison']['historical'][0]['difference'] == '-92.87'


# ═══════════════════════════════════════════════════════════
# 本例判断：首期 5 条样例行
# ═══════════════════════════════════════════════════════════

CASE_SAMPLE_RULES = [
    ('ACC-BS-039', 'balance_sheet', 39, '2241 贷方余额'),
    ('ACC-BS-009', 'balance_sheet', 9, '库存商品'),
    ('ACC-BS-036', 'balance_sheet', 36, '增值税明细净额'),
    ('ACC-BS-051', 'balance_sheet', 51, '损益类净额'),
    ('ACC-IS-031', 'income_statement', 31, '222105 本期计提'),
]


def _case_judgement(trace, rule_id):
    rule = next(item for item in trace['rules'] if item['id'] == rule_id)
    return rule['case_judgement']


@pytest.mark.parametrize('rule_id,statement,line,expected_fact', CASE_SAMPLE_RULES)
def test_case_judgement_applicable_for_sample_rows(db, report, rule_id, statement, line,
                                                   expected_fact):
    _knowledge_rule(db, rule_id, [('report_line', f'{statement}:{line}')])
    trace = _trace(db, statement, line)
    judgement = _case_judgement(trace, rule_id)
    assert judgement['rule_id'] == rule_id
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis']
    assert judgement['facts']
    assert all(item['label'] and item['value'] is not None for item in judgement['facts'])
    assert expected_fact in {item['label'] for item in judgement['facts']}


def test_case_judgement_manual_when_inventory_opening_is_unclassified(db):
    """期初存货只按总额过账、没有分类明细：其中三行转待确认，本例判断不自动确认。"""
    _ledger(db)
    opening = models.OpeningBalance(
        account_id=_account_id(db), date_l1=date(2026, 1, 1),
        inventory_value_l1=Decimal('113.00'), paid_in_capital_l1=Decimal('113.00'),
    )
    db.add(opening)
    db.flush()
    _move(db, [('1405', Decimal('113.00'), Decimal('0')),
               ('3001', Decimal('0'), Decimal('113.00'))],
          move_date=date(2026, 1, 1), name='期初余额',
          source_type='opening_balance', source_id=opening.id)
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    _knowledge_rule(db, 'ACC-BS-009', [('report_line', 'balance_sheet:9')])
    trace = _trace(db, 'balance_sheet', 9)
    judgement = _case_judgement(trace, 'ACC-BS-009')
    assert trace['amount'] == '113.00'
    assert [item['account_code'] for item in trace['components']] == ['1405']
    assert judgement['status'] == 'manual', judgement
    assert '待确认' in judgement['basis'] or '未分类' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_manual_when_income_tax_is_zero_but_profit_is_positive(db):
    _ledger(db)
    _move(db, [('1122', Decimal('10000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('10000'))], name='收入')
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    _knowledge_rule(db, 'ACC-IS-031', [('report_line', 'income_statement:31')])
    trace = _trace(db, 'income_statement', 31)
    judgement = _case_judgement(trace, 'ACC-IS-031')
    assert trace['amount'] == '0.00'
    assert judgement['status'] == 'manual', judgement
    assert '利润总额为正' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_unknown_for_rule_not_covered_in_first_phase(db, report):
    _knowledge_rule(db, 'ACC-GL-2241', [('report_line', 'balance_sheet:39')])
    trace = _trace(db, 'balance_sheet', 39)
    judgement = _case_judgement(trace, 'ACC-GL-2241')
    assert judgement['status'] == 'unknown', judgement
    assert '未接入本例判断' in judgement['basis']
    assert judgement['facts'] == []



def test_case_judgement_manual_when_income_tax_is_accrued_in_loss_period(db):
    _ledger(db)
    _move(db, [('1122', Decimal('100'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('100'))], name='收入')
    _move(db, [('6601', Decimal('300'), Decimal('0')),
               ('2241', Decimal('0'), Decimal('300'))], name='管理费用')
    _move(db, [('6801', Decimal('100'), Decimal('0')),
               ('222105', Decimal('0'), Decimal('100'))], name='所得税')
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    _knowledge_rule(db, 'ACC-IS-031', [('report_line', 'income_statement:31')])
    trace = _trace(db, 'income_statement', 31)
    judgement = _case_judgement(trace, 'ACC-IS-031')
    assert trace['amount'] == '100.00'
    assert judgement['status'] == 'manual', judgement
    assert '利润总额不支持自动确认所得税费用' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_manual_for_personal_ledger_income_tax(db, report):
    db.query(models.Account).filter(models.Account.code == 'test').one().type = 'personal'
    db.flush()
    _knowledge_rule(db, 'ACC-IS-031', [('report_line', 'income_statement:31')])
    trace = _trace(db, 'income_statement', 31)
    judgement = _case_judgement(trace, 'ACC-IS-031')
    assert judgement['status'] == 'manual', judgement
    assert '账本类型为个人' in judgement['basis']
    assert '企业所得税' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_manual_for_individual_business_income_tax(db, report):
    db.query(models.Account).filter(models.Account.code == 'test').one().type = 'individual_business'
    db.flush()
    _knowledge_rule(db, 'ACC-IS-031', [('report_line', 'income_statement:31')])
    trace = _trace(db, 'income_statement', 31)
    judgement = _case_judgement(trace, 'ACC-IS-031')
    assert judgement['status'] == 'manual', judgement
    assert '个体工商户' in judgement['basis']
    assert '企业所得税' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_manual_when_other_tax_detail_is_uncovered(db):
    _ledger(db)
    _move(db, [('6601', Decimal('30'), Decimal('0')),
               ('222119', Decimal('0'), Decimal('30'))], name='其他税费')
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    _knowledge_rule(db, 'ACC-BS-036', [('report_line', 'balance_sheet:36')])
    trace = _trace(db, 'balance_sheet', 36)
    judgement = _case_judgement(trace, 'ACC-BS-036')
    assert trace['amount'] == '30.00'
    assert judgement['status'] == 'manual', judgement
    assert '含规则未覆盖的其他税费明细' in judgement['basis']
    assert '222119' in judgement['basis']
    assert '不能把它们汇总成附加税负债' in judgement['basis']
    assert judgement['facts'] == []


def test_case_judgement_manual_when_tax_balance_sits_on_total_account(db):
    """期初把应交税费过账到 2221 总科目时，BS-36 明细汇总为 0 也不能判无税。"""
    _ledger(db)
    opening = models.OpeningBalance(
        account_id=_account_id(db), date_l1=date(2026, 1, 1),
        cash_balance_l1=Decimal('100.00'), tax_payable_l1=Decimal('100.00'),
    )
    db.add(opening)
    db.flush()
    _move(db, [('1001', Decimal('100.00'), Decimal('0')),
               ('2221', Decimal('0'), Decimal('100.00'))],
          move_date=date(2026, 1, 1), name='期初余额', source_type='opening_balance', source_id=opening.id)
    current_report(db, _account_id(db), 'monthly', '2026-09-30')
    _knowledge_rule(db, 'ACC-BS-036', [('report_line', 'balance_sheet:36')])
    trace = _trace(db, 'balance_sheet', 36)
    judgement = _case_judgement(trace, 'ACC-BS-036')
    assert trace['amount'] == '0.00'
    assert judgement['status'] == 'manual', judgement
    assert '未列示明细' in judgement['basis']
    assert judgement['facts'] == []


@pytest.mark.parametrize('rule_id,line', [
    ('ACC-BS-039', 39),
    ('ACC-BS-009', 9),
    ('ACC-BS-036', 36),
])
def test_case_judgement_zero_basis_uses_year_start_wording(db, report, rule_id, line):
    _knowledge_rule(db, rule_id, [('report_line', f'balance_sheet:{line}')])
    trace = _trace(db, 'balance_sheet', line, column='start_amount')
    judgement = _case_judgement(trace, rule_id)
    assert trace['amount'] == '0.00'
    assert judgement['status'] == 'applicable', judgement
    assert '年初' in judgement['basis']
    assert '本期期末' not in judgement['basis']
