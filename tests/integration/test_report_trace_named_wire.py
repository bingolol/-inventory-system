"""Live/saved trace response witnesses from actual synthetic HTTP business data."""
import json
import logging

from enums import ReportVerification, _enum_values
from tests.factories import create_version, headers, review_body, upload
from tests.integration.test_ledger_identity import _new, _physical_snapshot
from tests.integration.test_report_details import _seed_knowledge_catalog
from tests.integration.test_report_trace_synthetic_api import ANCHOR, _warning


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_named_report_trace_live_saved_warning_and_comparison(client, db, fresh_tables):
    _seed_knowledge_catalog(db)
    enum_wire = _ok(client.get('/api/enums', headers=headers()))
    assert enum_wire['values']['report_verification'] == list(_enum_values(ReportVerification))
    _ok(client.post('/api/expenses', json={
        "functional_category": "管理费用", "category": "房租", "amount": "200.00",
        "expense_date": "2026-09-10", "payment_method": "private_advance",
        "payment_status": "unpaid", "advancer_name": "虚构垫付人", "advance_date": "2026-09-10",
    }, headers=headers()))
    version = create_version(client)
    evidence, _ = upload(client, version)
    _ok(client.post('/api/report-versions/evidence/review', json=review_body(
        version, evidence, values=[{
            'statement': 'balance_sheet', 'line_no': 39, 'column': 'end_amount',
            'amount': '92.87', 'unit': '元', 'source': '合成历史原件第39行',
        }]), headers=headers()))
    internal = _warning(db)
    warning_id = internal.id
    other = _new(client, "合成下钻隔离账")
    anchor = f"{version['report_type']}:{version['period_start']}:{version['period_end']}"
    query = {'statement': 'balance_sheet', 'line': 'BS-39', 'column': 'end_amount'}
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    live = _ok(client.get('/api/report-trace', params={**query, 'anchor_key': anchor}, headers=headers()))
    saved_url = f"/api/report-versions/{version['id']}/trace"
    saved = _ok(client.get(saved_url, params=query, headers=headers()))
    warning = _ok(client.get('/api/report-trace', params={
        'anchor_key': ANCHOR, 'statement': 'income_statement', 'line': 'IS-0',
        'column': 'end_amount', 'warning_id': warning_id,
    }, headers=headers()))
    prior_column = _ok(client.get('/api/report-trace', params={
        'anchor_key': anchor, 'statement': 'income_statement', 'line': 'IS-14', 'column': 'prior_amount',
    }, headers=headers()))
    for trace in (live, saved, warning, prior_column):
        assert trace['status'] == trace['coverage_status']
        assert trace['difference']['amount'] == trace['unexplained_balance']
        assert trace['comparison']['readonly'] is True
        assert all(isinstance(trace[key], list) for key in (
            'components', 'unknowns', 'rules', 'tax_rule_ids', 'source_links',
            'warnings', 'explanation_drafts'))
        assert 'baseline_diff' in trace and 'report_fingerprint' in trace
    assert live['amount'] == '200.00' and live['coverage_status'] == 'complete'
    assert live['version_id'] is None and live['unexplained_balance'] == '0.00'
    assert live['line']['code'] == saved['line']['code'] == 'BS-39'
    assert live['period'] == saved['period'] and live['anchor_key'] == saved['anchor_key'] == anchor
    assert any(source['source_type'] == 'account_move' and source['verification'] == 'system_query'
               for row in live['components'] for source in row['sources'])
    rules = {row['id']: row for row in live['rules']}
    assert rules['ACC-BS-039']['case_judgement']['status'] == 'applicable'
    assert rules['ACC-BS-039']['case_judgement']['facts']
    assert rules['ACC-GL-2241']['case_judgement']['status'] == 'unknown'
    assert live['comparison']['available'] is True
    assert saved['amount'] == live['amount'] and saved['version_id'] == version['id']
    assert saved['components'] == [] and saved['coverage_status'] == 'unknown'
    assert saved['unexplained_balance'] is None and isinstance(saved['snapshot_sources'], list)
    assert any(row['code'] == 'historical_components_unavailable' for row in saved['unknowns'])
    historical, = saved['comparison']['historical']
    assert historical['evidence_id'] == evidence['id'] and historical['line_no'] == 39
    assert historical['external_amount'] == '92.87'
    assert historical['saved_amount'] == historical['current_amount'] == '200.00'
    assert historical['difference'] == '-107.13'
    assert saved['comparison']['historical_note']
    assert warning['synthetic_warning'] is True and warning['amount'] is None
    assert warning['line']['row'] == 0 and warning['warnings'][0]['id'] == warning_id
    assert warning['coverage_status'] == 'unknown' and warning['comparison']['available'] is False
    assert prior_column['comparison']['available'] is False
    assert prior_column['column'] == 'prior_amount'
    denied = client.get(saved_url, params=query, headers=headers(other['id']))
    assert denied.status_code == 404
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before

    # Actual emitted wire, from synthetic tests only; consumed by the frontend
    # proof in an independent run to check the real decoder on true branches.
    logging.getLogger(__name__).info('TRACE_WIRE_EVIDENCE=%s', json.dumps(
        {'live': live, 'saved': saved, 'warning': warning, 'prior': prior_column},
        ensure_ascii=False))


def test_named_trace_actual_baseline_invoice_source_and_conflicting_catalog(client, db, fresh_tables):
    """A normal baseline decision + two genuine sales; then a synthetic old catalog conflict."""
    from models import Invoice
    from models_knowledge import KnowledgeRule, KnowledgeRuleLink, KnowledgeRuleSource
    from tests.integration.test_report_version_source_chain_212 import _add_two_sales_invoices

    _seed_knowledge_catalog(db)
    old = create_version(client)
    _add_two_sales_invoices(client)
    new = create_version(client)
    query = {'statement': 'income_statement', 'line': 'IS-1', 'column': 'period_amount'}
    anchor = f"{new['report_type']}:{new['period_start']}:{new['period_end']}"
    old_amount = next(row['period_amount'] for row in old['snapshot']['income_statement'] if row['line_no'] == 1)
    new_amount = next(row['period_amount'] for row in new['snapshot']['income_statement'] if row['line_no'] == 1)
    assert old_amount == 0 and new_amount == 201
    baseline = _ok(client.post('/api/report-baselines', headers=headers(), json={
        'baseline_version_id': old['id'], 'baseline_source': 'internal_report',
        'scope': 'income_statement', 'decision_type': 'no_retroactive_correction',
        'difference_items': [{
            'statement': 'income_statement', 'line_code': 'IS-1',
            'baseline_amount': '0.00', 'current_amount': '201.00', 'difference': '201.00',
            'reason': '合成旧报表之后实际新增两张销售发票，保留旧版不追溯覆盖',
        }],
        'note': '实际两个已保存版本的收入差异单列',
    }))
    assert baseline['baseline_version_id'] == old['id'] and baseline['status'] == 'active'
    invoice_rows = {row.invoice_no: row.id for row in db.query(Invoice).filter(
        Invoice.invoice_no.in_(('INV-212-0', 'INV-212-1'))).all()}
    assert len(invoice_rows) == 2
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    live = _ok(client.get('/api/report-trace', params={**query, 'anchor_key': anchor}, headers=headers()))
    frozen = _ok(client.get(f"/api/report-versions/{new['id']}/trace", params=query, headers=headers()))
    old_trace = _ok(client.get(f"/api/report-versions/{old['id']}/trace", params=query, headers=headers()))
    assert live['amount'] == '201.00' and live['coverage_status'] == 'complete'
    assert old_trace['amount'] == '0.00' and old_trace['version_id'] == old['id']
    for row in (live, old_trace):
        assert row['baseline_diff'] == {'baseline_decision_id': baseline['id'], **baseline['difference_items'][0]}
        assert '不追溯覆盖' in row['baseline_diff']['reason']
    assert frozen['version_id'] == new['id'] and frozen['baseline_diff'] is None
    assert frozen['amount'] == '201.00' and frozen['components'] == []
    sources = [source for part in live['components'] for source in part['sources']
               if source['source_type'] == 'invoice']
    assert {source['invoice_no']: int(source['source_id']) for source in sources} == invoice_rows
    assert {source['amount'] for source in sources} == {'101.00', '102.00'}
    assert {source['issue_date'][:10] for source in sources} == {'2026-09-10', '2026-09-11'}
    for source in sources:
        assert source['direction'] == 'out' and source['counterparty_role'] == 'buyer'
        assert source['counterparty_name'] and source['note'] and source['invoice_type'] == 'special'
        assert source['verification'] == 'system_query'
        assert source['display_ref'] == source['invoice_no']
    links = [source for source in frozen['source_links'] if source['source_type'] == 'invoice']
    assert {int(source['source_id']) for source in links} == set(invoice_rows.values())
    assert {source['display_ref'] for source in links} == set(invoice_rows)
    assert all(source['display_ref_basis'] == 'current_locator_only' for source in links)
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before

    # Explicit historical anomaly in this independent synthetic test DB only:
    # same two eligible rule versions as unit test_rules_for_trace_degrades_version_conflict.
    # No production rule creation or guard bypass; actual trace still uses real HTTP and resolver.
    v1 = db.query(KnowledgeRule).filter_by(rule_id='ACC-IS-001', version=1).one()
    v2 = KnowledgeRule(rule_id=v1.rule_id, version=2, domain='accounting', scope='global',
                       title='合成历史冲突版本', body='同一实际生效日冲突', conditions={},
                       effective_from=v1.effective_from, effective_to=None, status='active',
                       verification_status='verified', verification_note='', examples=[], common_errors=[])
    db.add(v2)
    db.flush()
    source = db.query(KnowledgeRuleSource).filter_by(rule_version_id=v1.id).first()
    link = db.query(KnowledgeRuleLink).filter_by(rule_version_id=v1.id).first()
    assert source is not None and link is not None
    db.add(KnowledgeRuleSource(
        rule_version_id=v2.id, source_type=source.source_type, title=source.title,
        document_no=source.document_no, url=source.url, publish_date=source.publish_date,
        review_date=source.review_date, excerpt=source.excerpt, is_primary=True))
    db.add(KnowledgeRuleLink(rule_version_id=v2.id,
                             target_type=link.target_type, target_key=link.target_key))
    db.commit()
    db.rollback()
    anomaly_before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    conflict = _ok(client.get('/api/report-trace', params={**query, 'anchor_key': anchor}, headers=headers()))
    assert conflict['amount'] == live['amount'] and conflict['coverage_status'] == live['coverage_status']
    conflicted_rule, = conflict['rules']
    assert conflicted_rule['id'] == 'RULE-CONFLICT'
    assert conflicted_rule['status'] == 'conflict' and conflicted_rule['title'] == '规则版本冲突'
    assert conflicted_rule['gap_reason'] and conflicted_rule['targets'] == []
    assert not conflicted_rule.get('case_judgement')
    assert conflict['baseline_diff'] == live['baseline_diff']
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == anomaly_before
    logging.getLogger(__name__).info('TRACE_WIRE_EXTRA_EVIDENCE=%s', json.dumps(
        {'invoice_live': live, 'invoice_saved': frozen, 'historical_baseline': old_trace,
         'conflicting_rules': conflict}, ensure_ascii=False))
