"""HTTP and real stdio report reads on one isolated synthetic ledger."""
import asyncio
from decimal import Decimal
import hashlib

import models
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance
from models_reporting import ReportVersion, ReportWarning, ReportEvidence, ReportSourceLink
from models_todos import TodoDecision
from tests.helpers import get_entity_id, make_headers
from tests.integration.audit_transport_context import fresh
from tests.fixtures.report_xls_template import build_template

DATE = '2026-09-30'
START = '2026-07-01'
ANCHOR = 'quarterly:2026-07-01:2026-09-30'


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _facts(db):
    """Actual persisted report, GL and business rows; not request-derived values."""
    db.rollback()
    tables = (models.Account, Ledger, LedgerAccount, LedgerAccountBalance, models.BankAccount,
              models.BankTransaction, models.Expense, AccountMove, AccountMoveLine,
              ReportVersion, ReportWarning, ReportSourceLink, ReportEvidence, TodoDecision)
    with db.get_bind().connect() as conn:
        return {table.__tablename__: [tuple(row) for row in conn.execute(
            table.__table__.select().order_by(table.id))] for table in tables}


def test_report_tools_same_http_gaps_numbers_reconciliation_and_missing_ledger(client, db, tmp_path, fresh_tables):
    h = make_headers(account_id=1)
    bank = get_entity_id(_ok(client.post('/api/bank-accounts', headers=h, json={
        'bank_name': '合成报表对照银行', 'account_number': 'MCP-REPORT-READS', 'balance': 0,
    })))
    tx = get_entity_id(_ok(client.post('/api/bank-transactions', headers=h, json={
        'bank_account_id': bank, 'transaction_type': 'inflow', 'amount': '15.00',
        'transaction_date': '2026-09-10', 'description': '待确认利息回单',
        'reference_no': 'MCP-REPORT-READS-1', 'client_request_id_l1': 'mcp-report-reads-1',
    })))
    assert bank and tx
    bs_params = {'date': DATE, 'trace': True, 'reconcile': True}
    is_params = {'start_date': START, 'end_date': DATE, 'trace': True, 'reconcile': True}
    bs_path = '/api/financial-reports/balance-sheet'
    is_path = '/api/financial-reports/income-statement'

    async def scenario():
        async with fresh(db, tmp_path) as call:
            before = _facts(db)
            web = _ok(client.get(bs_path, headers=h, params=bs_params))
            assert any(gap['code'] == 'bank_ledger_missing' for gap in web['_gaps'])
            agent = await call('get_balance_sheet', {'date': DATE})
            assert agent['ok'] is True, agent
            expected = {key: value for key, value in web.items() if key != '_reconciliation'}
            assert agent['balance_sheet'] == expected
            assert agent['reconciliation'] == web['_reconciliation']
            short = await call('get_balance_sheet', {'date': DATE, 'summary_only': True})
            assert short['ok'] is True and short['balanced'] == web['balanced']
            assert short['_gaps'] == web['_gaps']
            assert short['summary'] == agent['summary'] and 'balance_sheet' not in short
            assert _facts(db) == before

            # A genuine HTTP recognition resolves the bank ledger gap. A real company
            # unpaid expense leaves an actual payable and period profit to read back.
            _ok(client.post(f'/api/bank-transactions/{tx}/recognize', headers=h,
                            json={'entry_type': 'interest_income', 'basis': '已核对实际利息回单'}))
            expense = _ok(client.post('/api/expenses', headers=h, json={
                'functional_category': '管理费用', 'category': '房租', 'amount': '123.45',
                'expense_date': '2026-09-11', 'payment_method': 'company', 'payment_status': 'unpaid',
                'request_id': 'mcp-report-reads-expense',
            }))
            assert get_entity_id(expense)
            before = _facts(db)
            bs = _ok(client.get(bs_path, headers=h, params=bs_params))
            income = _ok(client.get(is_path, headers=h, params=is_params))
            assert '_gaps' not in bs and bs['balanced'] is True
            agent_bs = await call('get_balance_sheet', {'date': DATE})
            agent_is = await call('get_income_statement', {'start_date': START, 'end_date': DATE})
            assert agent_bs['ok'] and agent_is['ok']
            assert agent_bs['balance_sheet'] == {k: v for k, v in bs.items() if k != '_reconciliation'}
            assert agent_is['income_statement'] == {k: v for k, v in income.items() if k != '_reconciliation'}
            assert agent_bs['reconciliation'] == bs['_reconciliation']
            assert agent_is['reconciliation'] == income['_reconciliation']
            assert Decimal(str(agent_bs['summary']['monetary_funds'])) == Decimal('15.00')
            assert Decimal(str(agent_bs['summary']['accounts_payable'])) == Decimal('123.45')
            assert Decimal(str(agent_is['summary']['net_profit'])) == Decimal('-108.45')
            for key, value in agent_is['summary'].items():
                assert value == income[key]['value'], key
            for key, value in agent_bs['summary'].items():
                assert value == bs[key]['value'], key
            assert {'revenue', 'cost_of_goods_sold', 'total_operating_expenses',
                    'gross_profit_total', 'income_tax_expense'} <= agent_is['summary'].keys()
            assert _facts(db) == before

            # New account creation initializes GL today. Deliberately import the
            # older legitimate metadata-only shape, with verified permanent identity,
            # instead of disabling the production account creation/ownership guard.
            legacy = models.Account(name='合成历史未初始化账簿', code='MCP-REPORT-LEGACY', type='company',
                                    taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city',
                                    gl_ownership_verified=True, lifecycle_state='active', lifecycle_revision=1)
            db.add(legacy)
            db.commit()
            aid, uid = legacy.id, legacy.ledger_uid
            assert db.query(Ledger).filter_by(account_uid=uid).one_or_none() is None
            context = await call('get_connection_context')
            discovered = next(row for row in context['accounts'] if row['id'] == aid)
            assert discovered['ledger_uid'] == uid
            selected = await call('set_current_account', {
                'account_id': aid, 'ledger_uid': uid, 'instance_id': context['identity']['instance_id'],
            })
            assert selected['current_account']['id'] == aid
            other_h = make_headers(account_id=aid)
            before = _facts(db)
            for path, params, tool, args in (
                (bs_path, bs_params, 'get_balance_sheet', {'date': DATE}),
                (bs_path, bs_params, 'get_balance_sheet', {'date': DATE, 'summary_only': True}),
                (is_path, is_params, 'get_income_statement', {'start_date': START, 'end_date': DATE}),
                (is_path, {**is_params, 'reconcile': False}, 'get_income_statement',
                 {'start_date': START, 'end_date': DATE, 'reconcile': False}),
            ):
                response = client.get(path, headers=other_h, params=params)
                assert response.status_code == 409, response.text
                actual = await call(tool, args)
                assert not actual.get('ok'), actual
                assert actual['error']['code'] == response.json()['error']['code'] == 'LEDGER_NOT_INITIALIZED'
                assert actual['error']['data'] == response.json()['error']['data']
            assert _facts(db) == before

    asyncio.run(scenario())


def test_saved_report_export_live_pending_gate_is_identical_in_http_and_stdio(client, db, tmp_path, fresh_tables):
    h = make_headers(account_id=1)
    report = _ok(client.get('/api/financial-reports/cwbb-xqykjzz', headers=h,
                            params={'report_type': 'quarterly', 'date': DATE}))
    assert report['precheck']['ready'] is True
    version = _ok(client.post('/api/report-versions', headers=h, json={
        'report_type': 'quarterly', 'date': DATE, 'basis_note': '未核年初的实际内部留底',
        'expected_fingerprint': report['prepared_fingerprint'],
    }))
    template = tmp_path / '合成模板.xls'
    content = build_template()
    template.write_bytes(content)
    files = {'template': (template.name, content)}
    version_path = f"/api/report-versions/{version['id']}"
    arguments = {'version_id': version['id'], 'file_path': str(template)}

    async def scenario():
        async with fresh(db, tmp_path) as call:
            # Same current checks, same selected template, no prior refresh: both refuse.
            for refreshed in (False, True):
                before = _facts(db)
                assert len(before['report_warnings']) == (1 if refreshed else 0)
                web = _ok(client.post(version_path + '/export/preview', files=files, headers=h))
                agent = await call('preview_report_version_export', arguments)
                assert web['ready'] is False and agent['ready'] is False
                assert agent['gate'] == web['gate'] and agent['fingerprint'] == web['fingerprint']
                assert any(item.get('check_code') == 'opening_balance_check' for item in web['gate']['blockers'])
                web_denied = client.post(version_path + '/export', files=files, headers=h,
                                         data={'expected_fingerprint': web['fingerprint']})
                agent_denied = await call('export_report_version', {
                    **arguments, 'expected_fingerprint': agent['fingerprint'], 'dry_run': False})
                assert web_denied.status_code == 422, web_denied.text
                assert web_denied.json()['error']['code'] == agent_denied['error']['code'] == 'REPORT_NOT_READY'
                assert _facts(db) == before
                assert _ok(client.get(version_path, headers=h))['snapshot'] == version['snapshot']
                if not refreshed:
                    refresh = _ok(client.post('/api/report-precheck/refresh', headers=h, json={'anchor_key': ANCHOR}))
                    assert refresh['warning_ids'] and refresh['counts']['pending'] == 1

            warning, = _ok(client.get('/api/report-warnings', headers=h, params={'anchor_key': ANCHOR}))['items']
            assert warning['status'] == 'open' and warning['check_code'] == 'opening_balance_check'
            decided = _ok(client.post(f"/api/report-warnings/{warning['id']}/decision", headers=h, json={
                'warning_id': warning['id'], 'expected_revision': warning['decision_revision'],
                'expected_fingerprint': warning['fingerprint'], 'decision': 'waive',
                'reason': '本合成账套上年无业务及保存版本，已核实期初余额',
            }))
            assert decided['warning']['status'] == 'waived'
            before = _facts(db)
            web = _ok(client.post(version_path + '/export/preview', files=files, headers=h))
            agent = await call('preview_report_version_export', arguments)
            assert web['ready'] is True and agent['ready'] is True
            assert agent['gate'] == web['gate'] and agent['fingerprint'] == web['fingerprint']
            artifact = await call('export_report_version', {
                **arguments, 'expected_fingerprint': agent['fingerprint'], 'dry_run': False})
            assert artifact['version_id'] == version['id'], artifact
            downloaded = client.get(artifact['download_url'], headers=h)
            assert downloaded.status_code == 200, downloaded.text[:100]
            assert hashlib.sha256(downloaded.content).hexdigest() == artifact['sha256']
            after = _facts(db)
            assert len(after['report_evidence']) == len(before['report_evidence']) + 1
            assert {k: v for k, v in after.items() if k != 'report_evidence'} == {
                k: v for k, v in before.items() if k != 'report_evidence'}

    asyncio.run(scenario())
