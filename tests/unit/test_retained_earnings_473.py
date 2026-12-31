"""#473 未分配利润解释与主表同一归属（缺陷 12）。

主表第 51 行 = 留存收益（本年利润 4103 + 利润分配 4104/3004）+ 当期净利润（损益类净额）；
期初留存收益已过账在利润分配（4104），随利润分配只计一次。
ACC-BS-051 本例判断沿用同一归属，不再把期初留存收益单独加到已含期初的利润分配上。
"""
from test_support import command_session as command_fixtures
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from commands.base import dispatch
from commands.finance_commands import CreateOpeningBalance
import models
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from knowledge.case_judgement import CaseContext, judge_case
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_knowledge import KnowledgeRule, KnowledgeRuleLink, KnowledgeRuleSource
from services.report_trace import build_number_trace
from tests.factories import ensure_default_account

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


def _knowledge_rule(db, rule_id, links):
    rule = KnowledgeRule(
        rule_id=rule_id, version=1, domain='accounting', scope='global',
        title='会小企01表第51行 未分配利润', body='测试正文', conditions={},
        effective_from='2020-01-01', effective_to=None, status='active',
        verification_status='verified', verification_note='', examples=[],
        common_errors=[],
    )
    db.add(rule)
    db.flush()
    db.add(KnowledgeRuleSource(
        rule_version_id=rule.id, source_type='regulation', title='测试依据',
        document_no='TEST-001', url='', publish_date='2020-01-01',
        review_date='2020-01-02', excerpt='', is_primary=True,
    ))
    for target_type, target_key in links:
        db.add(KnowledgeRuleLink(rule_version_id=rule.id, target_type=target_type,
                                 target_key=target_key))
    db.flush()
    return rule


def _trace(db):
    return build_number_trace(db, _account_id(db), statement='balance_sheet', line='51',
                              anchor=ANCHOR)


def _judgement(trace):
    rule = next(item for item in trace['rules'] if item['id'] == 'ACC-BS-051')
    return rule['case_judgement']


def _facts(judgement):
    return {item['label']: item['value'] for item in judgement['facts']}


def _opening(db, **kwargs):
    return dispatch(CreateOpeningBalance(
        account_id=_account_id(db), operator='user', date='2026-01-01', **kwargs,
    ), db)


def test_single_opening_100_is_applicable_and_explained_as_100(db):
    _ledger(db)
    _opening(db, bank_balance=Decimal('100'), retained_earnings=Decimal('100'))
    _knowledge_rule(db, 'ACC-BS-051', [('report_line', 'balance_sheet:51')])

    trace = _trace(db)
    assert trace['amount'] == '100.00'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '本行金额与利润分配（4104/3004，含期初留存收益）余额一致，'
        '无本期利润或损益类余额，期初留存收益只计一次。')
    assert _facts(judgement) == {
        '期初留存收益（已含在利润分配）': '100.00',
        '本年利润（4103）': '0.00',
        '利润分配（4104/3004，含期初留存收益）': '100.00',
        '损益类净额': '0.00',
        '组成项合计': '100.00',
        '报表行金额': '100.00',
        '差额': '0.00',
    }


def test_unclosed_profit_keeps_opening_counted_once(db):
    _ledger(db)
    _opening(db, bank_balance=Decimal('100'), retained_earnings=Decimal('100'))
    _move(db, [('1002', Decimal('20'), Decimal('0')), ('6001', Decimal('0'), Decimal('20'))],
          move_date=date(2026, 9, 10), name='销售收入')
    _knowledge_rule(db, 'ACC-BS-051', [('report_line', 'balance_sheet:51')])

    trace = _trace(db)
    assert trace['amount'] == '120.00'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '未结转状态下，本行由利润分配（4104/3004，含期初留存收益）与损益类净额构成，'
        '未重复计入 4103，期初留存收益只计一次，合计与行金额一致。')
    facts = _facts(judgement)
    assert facts['期初留存收益（已含在利润分配）'] == '100.00'
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '100.00'
    assert facts['损益类净额'] == '20.00'
    assert facts['组成项合计'] == '120.00'
    assert facts['报表行金额'] == '120.00'
    assert facts['差额'] == '0.00'


def test_closed_profit_keeps_opening_counted_once(db):
    _ledger(db)
    _opening(db, bank_balance=Decimal('100'), retained_earnings=Decimal('100'))
    _move(db, [('1002', Decimal('20'), Decimal('0')), ('6001', Decimal('0'), Decimal('20'))],
          move_date=date(2026, 9, 10), name='销售收入')
    _move(db, [('6001', Decimal('20'), Decimal('0')), ('4103', Decimal('0'), Decimal('20'))],
          move_date=date(2026, 9, 30), name='结转本月损益', source_type='period_close')
    _knowledge_rule(db, 'ACC-BS-051', [('report_line', 'balance_sheet:51')])

    trace = _trace(db)
    assert trace['amount'] == '120.00'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '已结转状态下，本行由本年利润（4103）与利润分配（4104/3004，含期初留存收益）构成，'
        '损益类已结平，期初留存收益只计一次，合计与行金额一致。')
    facts = _facts(judgement)
    assert facts['本年利润（4103）'] == '20.00'
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '100.00'
    assert facts['损益类净额'] == '0.00'
    assert facts['组成项合计'] == '120.00'
    assert facts['报表行金额'] == '120.00'
    assert facts['差额'] == '0.00'


def test_partially_closed_months_judged_applicable(db):
    """已月结后又发生未结转损益：4103 与损益类净额同时非零是正常状态，不再误报重复计算。"""
    _ledger(db)
    _opening(db, bank_balance=Decimal('100'), retained_earnings=Decimal('100'))
    _move(db, [('1002', Decimal('10'), Decimal('0')), ('6001', Decimal('0'), Decimal('10'))],
          move_date=date(2026, 8, 20), name='八月收入')
    _move(db, [('6001', Decimal('10'), Decimal('0')), ('4103', Decimal('0'), Decimal('10'))],
          move_date=date(2026, 8, 31), name='结转八月损益', source_type='period_close')
    _move(db, [('1002', Decimal('20'), Decimal('0')), ('6001', Decimal('0'), Decimal('20'))],
          move_date=date(2026, 9, 10), name='九月收入')
    _knowledge_rule(db, 'ACC-BS-051', [('report_line', 'balance_sheet:51')])

    trace = _trace(db)
    assert trace['amount'] == '130.00'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '部分期间已结转、部分未结转：本行由本年利润（4103）、利润分配'
        '（4104/3004，含期初留存收益）与未结转损益类净额构成，'
        '期初留存收益只计一次，合计与行金额一致。')
    facts = _facts(judgement)
    assert facts['本年利润（4103）'] == '10.00'
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '100.00'
    assert facts['损益类净额'] == '20.00'
    assert facts['组成项合计'] == '130.00'
    assert facts['报表行金额'] == '130.00'


def _direct_context(amount, components, *, opening_retained, crd):
    snapshot = SimpleNamespace(
        opening_balance=SimpleNamespace(retained_earnings_l1=opening_retained),
        crd=lambda code: crd[code],
    )
    return CaseContext(
        statement='balance_sheet', line_no=51, column='end_amount',
        amount=amount, components=tuple(components), report={}, snapshot=snapshot,
        start=datetime(2026, 9, 1), end=datetime(2026, 9, 30),
    )


def test_negative_opening_loss_is_judged_applicable():
    """期初亏损 -10（期初记借方 4104）在解释里同样只计一次，不再按 -20 要求人工。"""
    context = _direct_context(
        Decimal('-10.00'),
        [{'label': '利润分配', 'amount': '-10.00', 'account_code': '4104'}],
        opening_retained=Decimal('-10'),
        crd={'4103': Decimal('0'), '4104': Decimal('-10'), '3004': Decimal('0')},
    )
    judgement = judge_case('ACC-BS-051', context, version=1)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '本行金额与利润分配（4104/3004，含期初留存收益）余额一致，'
        '无本期利润或损益类余额，期初留存收益只计一次。')
    facts = _facts(judgement)
    assert facts['期初留存收益（已含在利润分配）'] == '-10.00'
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '-10.00'
    assert facts['组成项合计'] == '-10.00'
    assert facts['报表行金额'] == '-10.00'


def test_mismatch_stays_manual_and_message_drops_opening_addend():
    """核对不一致仍拦人工，提示里的算式不再把期初单独相加。"""
    context = _direct_context(
        Decimal('90.00'),
        [{'label': '利润分配', 'amount': '100.00', 'account_code': '4104'}],
        opening_retained=Decimal('100'),
        crd={'4103': Decimal('0'), '4104': Decimal('100'), '3004': Decimal('0')},
    )
    judgement = judge_case('ACC-BS-051', context, version=1)
    assert judgement['status'] == 'manual', judgement
    assert judgement['basis'] == (
        '未分配利润核对不一致（本年利润 0.00 + 利润分配 100.00 + 损益类 0.00 = 100.00，'
        '行金额 90.00），未解释差异需人工判断。')
    assert judgement['facts'] == []
