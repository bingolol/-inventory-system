"""#473 未分配利润解释与主表同一归属（缺陷 12）。

主表第 51 行与 ACC-BS-051 本例判断使用同一归属：期初留存收益已过账在
利润分配（4104），只计一次。单一期初 100、未结转、已结转三种场景，
第 51 行与解释一致，核对状态不再要求人工判断。
"""
from datetime import date
from decimal import Decimal

import pytest

from helpers import get_account_id, headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


@pytest.fixture(autouse=True)
def _fresh_per_test(fresh_tables):
    yield


def _opening(client, h, **overrides):
    payload = {
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": "0", "accounts_receivable": "0",
        "inventory_value": "0", "fixed_assets_original": "0",
        "accumulated_depreciation": "0", "intangible_assets_original": "0",
        "accumulated_amortization": "0", "accounts_payable": "0",
        "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": "0", "retained_earnings": "0", "force": False,
    }
    payload.update(overrides)
    return client.post("/api/opening-balances", json=payload, headers=h)


def _seed_knowledge_catalog(db):
    from knowledge.catalog import load_default_catalog
    from knowledge.seed import apply_catalog
    apply_catalog(db, load_default_catalog())
    db.commit()


def _move(db, lines, move_date, source_type=None):
    """直写一笔已过账凭证布置收入/结转场景（绕过业务引擎，仅用于布置数据）。"""
    from finance_integration import get_or_create_ledger_id

    db.rollback()
    ledger_id = get_or_create_ledger_id(db, get_account_id())
    move = AccountMove(ledger_id=ledger_id, name='测试凭证', move_type='manual',
                       date_l1=move_date, state="draft", source_type=source_type)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code).one()
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=la.id,
                               debit_l2=debit, credit_l2=credit,
                               amount_residual_l2=debit or credit))
    db.flush()
    move.state = "posted"
    db.commit()
    return move


def _report_and_anchor(client):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'monthly', 'date': '2026-09-30'},
                          headers=headers())
    assert response.status_code == 200, response.text
    report = response.json()
    anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"
    return report, anchor


def _row51(report):
    return next(row for row in report['balance_sheet'] if row['line_no'] == 51)


def _trace(client, anchor):
    response = client.get('/api/report-trace', params={
        'anchor_key': anchor, 'statement': 'balance_sheet', 'line': 'BS-51',
        'column': 'end_amount',
    }, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _judgement(trace):
    return next(rule['case_judgement'] for rule in trace['rules']
                if rule['id'] == 'ACC-BS-051')


def _facts(judgement):
    return {item['label']: item['value'] for item in judgement['facts']}


def test_single_opening_100_row_and_judgement_both_100(client, db):
    _seed_knowledge_catalog(db)
    h = headers()
    resp = _opening(client, h, bank_balance="100", retained_earnings="100")
    assert resp.status_code == 200, resp.text

    report, anchor = _report_and_anchor(client)
    assert _row51(report)['end_amount'] == 100
    trace = _trace(client, anchor)
    assert trace['amount'] == '100.00'
    assert trace['coverage_status'] == 'complete'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '本行金额与利润分配（4104/3004，含期初留存收益）余额一致，'
        '无本期利润或损益类余额，期初留存收益只计一次。')
    facts = _facts(judgement)
    assert facts['期初留存收益（已含在利润分配）'] == '100.00'
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '100.00'
    assert facts['组成项合计'] == '100.00'
    assert facts['报表行金额'] == '100.00'


def test_unclosed_profit_row_and_judgement_agree(client, db):
    _seed_knowledge_catalog(db)
    h = headers()
    assert _opening(client, h, bank_balance="100", retained_earnings="100").status_code == 200
    _move(db, [('1002', Decimal('20'), Decimal('0')), ('6001', Decimal('0'), Decimal('20'))],
          date(2026, 9, 10))

    report, anchor = _report_and_anchor(client)
    assert _row51(report)['end_amount'] == 120
    trace = _trace(client, anchor)
    assert trace['amount'] == '120.00'
    assert trace['coverage_status'] == 'complete'
    judgement = _judgement(trace)
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis'] == (
        '未结转状态下，本行由利润分配（4104/3004，含期初留存收益）与损益类净额构成，'
        '未重复计入 4103，期初留存收益只计一次，合计与行金额一致。')
    facts = _facts(judgement)
    assert facts['利润分配（4104/3004，含期初留存收益）'] == '100.00'
    assert facts['损益类净额'] == '20.00'
    assert facts['组成项合计'] == '120.00'
    assert facts['报表行金额'] == '120.00'
    assert facts['差额'] == '0.00'


def test_closed_profit_row_and_judgement_agree(client, db):
    _seed_knowledge_catalog(db)
    h = headers()
    assert _opening(client, h, bank_balance="100", retained_earnings="100").status_code == 200
    _move(db, [('1002', Decimal('20'), Decimal('0')), ('6001', Decimal('0'), Decimal('20'))],
          date(2026, 9, 10))
    _move(db, [('6001', Decimal('20'), Decimal('0')), ('4103', Decimal('0'), Decimal('20'))],
          date(2026, 9, 30), source_type='period_close')

    report, anchor = _report_and_anchor(client)
    assert _row51(report)['end_amount'] == 120
    trace = _trace(client, anchor)
    assert trace['amount'] == '120.00'
    assert trace['coverage_status'] == 'complete'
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
