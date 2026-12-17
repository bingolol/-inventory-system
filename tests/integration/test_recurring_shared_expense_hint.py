"""同属期多份计划误命中同一张费用单时，只提醒核对，不能给重复补账建议。"""
import asyncio
from decimal import Decimal

import models
from commands.month_end_pending import _recurring_gaps
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, Ledger, LedgerAccountBalance
from tests.integration.test_mcp_reminder_facts import (
    _facts, _snap, _session, _CREATE, _GAPS, _LEDGER, _PLAN, _PERIOD,
)


def test_one_bill_for_two_rent_plans_needs_review_not_two_postings(client, db, fresh_tables, tmp_path):
    """甲乙仓租金计划各600，10月仅甲仓实际应付580元；核实甲后乙不能自动算已落实。"""
    account_id = get_account_id()
    ledger = db.query(Ledger).filter_by(code=db.get(models.Account, account_id).code).one()
    before = _snap(db, *_LEDGER)
    payment_state = _snap(db, models.Payment, models.BankAccount, models.BankTransaction)
    month = {'period': '2026-10'}
    headers = make_headers(account_id=account_id)
    path = '/api/recurring-expense-plans'

    def web():
        result = client.get(path + '/gaps', params=month, headers=headers)
        assert result.status_code == 200
        return result.json()

    async def flow():
        async with _session(db, tmp_path) as call:
            plans = {}
            for label in ('甲仓', '乙仓'):
                params = dict(_facts('room-' + label), notes='独立合同：' + label,
                              fact_source='虚构店主提供两处独立仓库报价')
                assert (await call(_CREATE, dict(params, dry_run=True)))['dry_run']
                plans[label] = (await call(_CREATE, params))['result']['id']
            assert plans['甲仓'] != plans['乙仓'] and _snap(db, *_LEDGER) == before
            check = (await call(_GAPS, month))['result']
            assert check['pending_count'] == 2 and not check.get('review_required_count')
            assert len(_recurring_gaps(db, account_id, month['period'])) == 2

            # 仅一张实际费用，未付款。不把600元的提醒写入总账。
            params = dict(category='房租', functional_category='管理费用', amount='580.00',
                          expense_date='2026-10-12', payment_method='company', request_id='room-a-actual',
                          description='虚构：10 月仅甲仓应付580元，乙仓待核对。')
            preview = await call('create_expense', dict(params, dry_run=True))
            assert preview['dry_run'] and preview['payment_status'] == 'unpaid'
            assert _snap(db, *_LEDGER) == before
            assert (await call('create_expense', params))['ok']
            expense = db.query(models.Expense).one()
            assert expense.account_id == account_id and expense.amount_l1 == Decimal('580.00')
            assert expense.payment_status == 'unpaid'
            entry, = (await call('list_journal_entries', {'move_type': 'expense'}))['entries']
            assert entry['state'] == 'posted' and entry['source_id'] == expense.id
            assert {(line['account_code'], line['debit'], line['credit']) for line in entry['lines']} == {
                ('6601', 580, 0), ('2202', 0, 580)}
            move = db.query(AccountMove).one()
            assert move.ledger_id == ledger.id and move.id == entry['id']
            assert db.query(AccountMoveLine).count() == 2
            balances = db.query(LedgerAccount.code, LedgerAccountBalance.debit_total_l4,
                                LedgerAccountBalance.credit_total_l4, LedgerAccountBalance.balance_l4).join(
                LedgerAccountBalance, LedgerAccountBalance.ledger_account_id == LedgerAccount.id
            ).filter(LedgerAccount.ledger_id == ledger.id, LedgerAccount.code.in_(['6601', '2202'])).all()
            assert set(map(tuple, balances)) == {('6601', 580, 0, 580), ('2202', 0, 580, -580)}
            assert _snap(db, models.Payment, models.BankAccount, models.BankTransaction) == payment_state

            posted = _snap(db, *_LEDGER, _PLAN)
            view = (await call(_GAPS, month))['result']
            for report in (view, web()):
                assert len(report['items']) == 2 and report['pending_count'] == 0
                assert report['review_required_count'] == 2 and '需核对' in report['coverage_note']
                for item in report['items']:
                    assert item['requires_review'] and item['link_source'] == 'auto'
                    assert item['state'] == 'expense_linked' and '核对' in item['state_label']
                    assert item['expense_id'] == expense.id and item['voucher']['id'] == entry['id']
                    assert '不缺漏' not in item['impact'] and '不要直接补记' in item['impact']
                    assert Decimal(str(item['amount'])) == 600  # 这是计划额，不是发生额
            row, = (await call('list_expenses', dict(date_from='2026-10-01', date_to='2026-10-31',
                                                     category='房租', is_reversed=False)))['expenses']
            assert row['id'] == expense.id and Decimal(str(row['amount'])) == 580
            assert row['payment_status'] == 'unpaid' and '仅甲仓' in row['description']
            assert not _recurring_gaps(db, account_id, month['period'])  # 月结原判断未改
            assert not _snap(db, _PERIOD)[0] and _snap(db, *_LEDGER, _PLAN) == posted

            # 用户核实后从网页 API 明确关联甲仓：不改变任何实际费用或凭证。
            link = client.post(path + '/links', headers=headers, json={
                'plan_id': plans['甲仓'], 'expense_id': expense.id,
                'items': [dict(month, amount='580.00')], 'notes': '虚构确认：本月只属于甲仓',
                'request_id': 'room-a-linked'})
            assert link.status_code == 200, link.text
            persisted = _snap(db, _PERIOD)
            assert len(persisted[0]) == 1
            for report in ((await call(_GAPS, month))['result'], web()):
                assert report['review_required_count'] == 1
                rows = {row['plan_id']: row for row in report['items']}
                actual, uncertain = rows[plans['甲仓']], rows[plans['乙仓']]
                assert not actual.get('requires_review') and actual['link_source'] == 'explicit'
                assert Decimal(str(actual['amount'])) == 580
                assert uncertain['requires_review'] and uncertain['link_source'] == 'auto'
                assert Decimal(str(uncertain['amount'])) == 600
            assert _snap(db, _PERIOD) == persisted and _snap(db, *_LEDGER, _PLAN) == posted
            print('F: two 600 plans, one unpaid 580; 6601 +580, 2202 credit 580; review 2 -> 1; no extra posting')

    asyncio.run(flow())
