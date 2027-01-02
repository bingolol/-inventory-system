"""Same-amount real reclassification must not change frozen report source evidence."""
import asyncio
from decimal import Decimal

from database import Base
from tests.helpers import get_entity_id, make_headers
from tests.integration.audit_transport_context import fresh

ANCHOR = 'quarterly:2026-07-01:2026-09-30'
DATE = '2026-09-30'


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _facts(db):
    db.rollback()
    tracked = {'accounts', 'ledgers', 'ledger_accounts', 'ledger_account_balances',
               'account_moves', 'account_move_lines', 'bank_accounts', 'bank_transactions',
               'bank_transaction_classifications', 'cash_flow_transactions', 'report_versions',
               'report_source_links', 'report_warnings', 'report_explanation_drafts',
               'report_evidence', 'todo_decisions'}
    with db.get_bind().connect() as conn:
        return {table.name: sorted(map(repr, conn.execute(table.select()).all()))
                for table in Base.metadata.sorted_tables if table.name in tracked}


def _report(client, headers, report_type='quarterly', day=DATE):
    return _ok(client.get('/api/financial-reports/cwbb-xqykjzz', headers=headers,
                          params={'report_type': report_type, 'date': day}))


def _save(client, headers, report_type='quarterly', day=DATE):
    report = _report(client, headers, report_type, day)
    return _ok(client.post('/api/report-versions', headers=headers, json={
        'report_type': report_type, 'date': day, 'basis_note': '合成原判断的固定报表',
        'expected_fingerprint': report['prepared_fingerprint'],
    }))


def _claim(client, headers, tx, code, reason):
    return _ok(client.post(f'/api/bank-transactions/{tx}/classify', headers=headers,
                           json={'cash_flow_item_code': code, 'basis': reason}))


def _trace(client, headers, *, version=None, column='period_amount', line='CF-1'):
    params = {'statement': 'cash_flow_statement', 'line': line, 'column': column}
    path = f'/api/report-versions/{version}/trace' if version is not None else '/api/report-trace'
    if version is None:
        params['anchor_key'] = ANCHOR
    return _ok(client.get(path, headers=headers, params=params))


def _bank_refs(sources):
    return {int(source['source_id']) for source in sources if source['source_type'] == 'bank_entry'}


def _live_refs(trace):
    return _bank_refs([source for component in trace['components'] for source in component['sources']])


def test_same_amount_swapped_bank_claims_never_replace_saved_trace(client, db, tmp_path, fresh_tables):
    h = make_headers(account_id=1)
    account_id = 1
    bank_id = get_entity_id(_ok(client.post('/api/bank-accounts', headers=h, json={
        'bank_name': '合成现金流历史银行', 'account_number': 'HISTORICAL-CF', 'balance': 0,
    })))

    def register(amount, day, label, initial_code):
        tx_id = get_entity_id(_ok(client.post('/api/bank-transactions', headers=h, json={
            'bank_account_id': bank_id, 'transaction_type': 'inflow', 'amount': amount,
            'transaction_date': day, 'description': label, 'reference_no': label,
            'client_request_id_l1': label,
        })))
        # The original bank fact and its journal remain untouched by the subsequent
        # explicit presentation decision. The synthetic claim is the user's judgment.
        _ok(client.post(f'/api/bank-transactions/{tx_id}/recognize', headers=h, json={
            'entry_type': 'interest_income', 'basis': '合成回单已核对至银行金额',
        }))
        _claim(client, h, tx_id, initial_code, '合成保存前的现金流分类判断')
        return tx_id

    earlier = register('10.00', '2026-05-10', 'H-PRIOR-CF', 'CF01')
    first = register('90.00', '2026-09-10', 'H-FIRST-CF', 'CF01')
    second = register('90.00', '2026-09-11', 'H-SECOND-CF', 'CF02')
    assert len({earlier, first, second}) == 3
    before = _report(client, h)
    assert before['precheck']['ready'] is True, before['precheck']
    assert _live_refs(_trace(client, h)) == {first}
    assert _live_refs(_trace(client, h, column='cumulative_amount')) == {earlier, first}
    version = _save(client, h)
    vid = version['id']
    initial_frozen_rows = _facts(db)
    frozen = _trace(client, h, version=vid)
    assert frozen['amount'] == '90.00'
    assert _bank_refs(frozen['source_links']) == _bank_refs(frozen['snapshot_sources']) == {first}
    old_cumulative = _trace(client, h, version=vid, column='cumulative_amount')
    assert old_cumulative['amount'] == '100.00'
    assert old_cumulative['source_links'] == []  # 默认本期链接不得串入累计列
    assert _bank_refs(old_cumulative['snapshot_sources']) == {earlier, first}
    assert frozen['components'] == old_cumulative['components'] == []
    assert frozen['coverage_status'] == old_cumulative['coverage_status'] == 'unknown'
    assert _facts(db) == initial_frozen_rows

    # Swap only the classification decisions on two equal amounts. The displayed
    # report amounts remain identical, the underlying legal claim identities change.
    _claim(client, h, first, 'CF02', '合成复核后改判第一笔')
    _claim(client, h, second, 'CF01', '合成复核后改判第二笔')
    current = _report(client, h)
    assert [(row['line_no'], row['period_amount'], row['cumulative_amount'])
            for row in current['cash_flow_statement']] == [
                (row['line_no'], row['period_amount'], row['cumulative_amount'])
                for row in before['cash_flow_statement']]
    assert current['prepared_fingerprint'] != before['prepared_fingerprint']
    stable = _facts(db)

    live = _trace(client, h)
    live_cumulative = _trace(client, h, column='cumulative_amount')
    assert live['amount'] == '90.00' and live_cumulative['amount'] == '100.00'
    assert _live_refs(live) == {second}
    assert _live_refs(live_cumulative) == {earlier, second}
    assert live['coverage_status'] == live_cumulative['coverage_status'] == 'complete'
    assert Decimal(live['difference']['amount']) == 0
    assert Decimal(live_cumulative['difference']['amount']) == 0

    historical = _trace(client, h, version=vid)
    historic_cumulative = _trace(client, h, version=vid, column='cumulative_amount')
    assert historical['report_fingerprint'] == historic_cumulative['report_fingerprint'] == version['snapshot_sha256']
    assert historical['amount'] == live['amount']
    assert _bank_refs(historical['source_links']) == _bank_refs(historical['snapshot_sources']) == {first}
    assert _bank_refs(historic_cumulative['snapshot_sources']) == {earlier, first}
    assert historic_cumulative['source_links'] == []
    for trace in (historical, historic_cumulative):
        assert trace['components'] == [] and trace['coverage_status'] == 'unknown'
        assert trace['difference']['amount'] is None and trace['unexplained_balance'] is None
        assert any(item['code'] == 'historical_components_unavailable' for item in trace['unknowns'])
    assert _ok(client.get(f'/api/report-versions/{vid}', headers=h))['snapshot'] == version['snapshot']
    assert _facts(db) == stable

    async def scenario():
        async with fresh(db, tmp_path) as call:
            agent = await call('get_number_trace', {
                'version_id': vid, 'statement': 'cash_flow_statement', 'line': 'CF-1', 'column': 'period_amount',
            })
            assert 'error' not in agent, agent
            assert agent['version_id'] == vid and agent['amount'] == '90.00'
            assert _bank_refs(agent['source_links']) == _bank_refs(agent['snapshot_sources']) == {first}
            assert agent['components'] == [] and agent['coverage_status'] == 'unknown'
            assert agent['report_fingerprint'] == historical['report_fingerprint']
            assert agent['components_basis'] == historical['components_basis']
            now = await call('get_number_trace', {
                'anchor_key': ANCHOR, 'statement': 'cash_flow_statement', 'line': 'CF-1', 'column': 'period_amount',
            })
            assert now['amount'] == '90.00' and _live_refs(now) == {second}
            assert now['version_id'] is None and now['coverage_status'] == 'complete'
            assert _facts(db) == stable

    asyncio.run(scenario())
    assert account_id == version['account_id']
    assert _facts(db) == stable


def test_warning_id_cannot_switch_frozen_report_period_or_column(client, db, fresh_tables):
    h = make_headers(account_id=1)
    first = _save(client, h, 'monthly', '2026-08-31')
    second = _save(client, h, 'monthly', '2026-09-30')

    def get_warning(version):
        refreshed = _ok(client.post('/api/report-precheck/refresh', headers=h, json={'version_id': version['id']}))
        row = next(item for item in refreshed['checks'] if item['check_code'] == 'opening_balance_check')
        assert row['line_code'] == 'BS-0' and row['level'] == 'pending'
        return row['warning_id']

    own, other = get_warning(first), get_warning(second)
    assert own != other
    path = f"/api/report-versions/{first['id']}/trace"
    params = {'statement': 'balance_sheet', 'line': 'BS-0', 'column': 'start_amount'}
    valid = _ok(client.get(path, headers=h, params={**params, 'warning_id': own}))
    assert valid['synthetic_warning'] and valid['version_id'] == first['id']
    assert valid['amount'] is None and valid['components'] == []
    stable = _facts(db)
    for bad in ({**params, 'warning_id': other}, {**params, 'warning_id': own, 'column': 'end_amount'}):
        rejected = client.get(path, headers=h, params=bad)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()['error']['code'] == 'REPORT_TRACE_INVALID'
    assert _facts(db) == stable


def test_frozen_trace_does_not_authenticate_changed_snapshot_with_old_hash(client, db, fresh_tables):
    from copy import deepcopy
    from models_reporting import ReportVersion

    h = make_headers(account_id=1)
    version = _save(client, h)
    stored = db.get(ReportVersion, version['id'])
    changed = deepcopy(stored.snapshot)
    line = next(row for row in changed['cash_flow_statement'] if row['line_no'] == 1)
    line['period_amount'] = 123.45
    original_engine = db.get_bind()
    # Put a deliberately contradictory legacy snapshot into an independent copied
    # synthetic DB; never update the original version under its installed guards.
    db.load_history((stored, {'snapshot': changed}))
    assert db.get_bind() is not original_engine
    with original_engine.connect() as conn:
        raw = conn.execute(ReportVersion.__table__.select().where(
            ReportVersion.id == version['id'])).mappings().one()
    assert raw['snapshot'] == version['snapshot'] and raw['snapshot_sha256'] == version['snapshot_sha256']
    before = _facts(db)
    rejected = client.get(f"/api/report-versions/{version['id']}/trace", headers=h, params={
        'statement': 'cash_flow_statement', 'line': 'CF-1', 'column': 'period_amount',
    })
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'REPORT_EVIDENCE_INVALID'
    assert _facts(db) == before
