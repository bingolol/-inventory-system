"""Actual current report and preview retain the requested ledger and period."""
from tests.helpers import headers
from tests.fixtures.report_xls_template import build_template


def test_current_cwbb_and_preview_do_not_mix_ledgers(client):
    first = headers()
    created = client.post('/api/accounts', headers=first, json={
        'name': '合成报表隔离账本', 'code': 'SYN-CWBB-ISO', 'type': 'company',
        'taxpayer_type': 'general', 'urban_tax_rate_tier': 'city',
    })
    assert created.status_code == 200, created.text
    second = headers(created.json()['id'])
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    reports = []
    for hdr in (first, second):
        response = client.get('/api/financial-reports/cwbb-xqykjzz',
                              params={**form, 'reconcile': True}, headers=hdr)
        assert response.status_code == 200, response.text
        report = response.json()
        assert report['account_id'] == int(hdr['X-Account-ID'])
        assert (report['report_type'], report['period_start'], report['period_end']) == (
            'quarterly', '2026-07-01', '2026-09-30')
        for field in ('balance_sheet', 'income_statement', 'cash_flow_statement'):
            assert isinstance(report[field], list) and report[field]
        reports.append(report)
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form, headers=first,
                          files={'template': ('合成模板.xls', build_template(), 'application/vnd.ms-excel')})
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result['report']['account_id'] == reports[0]['account_id'] != reports[1]['account_id']
    assert result['report']['prepared_fingerprint'] == reports[0]['prepared_fingerprint']
    assert (result['report']['period_start'], result['report']['period_end']) == ('2026-07-01', '2026-09-30')
