"""Synthetic actual entrypoint: an archive read is not a new formal export."""
from tests.factories import create_version,headers
from tests.fixtures.report_xls_template import build_template
from tests.fixtures.report_export_preconditions import save_prior_year_for_export


def test_saved_report_new_export_rechecks_same_period_gate_but_original_file_is_readable(client,fresh_tables):
    save_prior_year_for_export(client, headers())
    version=create_version(client)
    version_id=version['id']
    files={'template':('合成模板.xls',build_template())}
    preview_url=f'/api/report-versions/{version_id}/export/preview'
    export_url=f'/api/report-versions/{version_id}/export'
    initial=client.post(preview_url,files=files,headers=headers())
    assert initial.status_code==200,initial.text
    assert initial.json()['ready'],initial.text
    fp=initial.json()['fingerprint']
    original=client.post(export_url,files=files,data={'expected_fingerprint':fp},headers=headers())
    assert original.status_code==200,original.text[:200]
    eid=int(original.headers['x-report-export-id'])
    archive_url=f'/api/report-versions/{version_id}/evidence/{eid}/file'
    # Register a distinct source from the same saved report's actual period.
    warning=client.post('/api/report-warnings',headers=headers(),json={
        'source':'external_tax_page','report_type':version['report_type'],'period_start':version['period_start'],
        'period_end':version['period_end'],'item':{'row_code':'BS-36','column_code':'end_amount',
          'current_value':'1.00','expected_value':'2.00','unit':'元','category':'must_fix','source_text':'合成实际待核警告'}})
    assert warning.status_code==200,warning.text
    warning_id=warning.json()['created'][0]
    now=client.post(preview_url,files=files,headers=headers())
    assert now.status_code==200,now.text
    assert not now.json()['ready']
    assert any(item.get('warning_id')==warning_id for item in now.json()['gate']['blockers'])
    assert now.json()['fingerprint']!=fp
    for token in (fp,now.json()['fingerprint']):
        denied=client.post(export_url,files=files,data={'expected_fingerprint':token},headers=headers())
        assert denied.status_code in (409,422),denied.text[:300]
    historical=client.get(archive_url,headers=headers())
    assert historical.status_code==200 and historical.content==original.content
    detail=client.get(f'/api/report-versions/{version_id}',headers=headers()).json()
    assert [row['id'] for row in detail['evidence'] if row['kind']=='export_file']==[eid]
    assert detail['snapshot']==version['snapshot'] and detail['submission_status']=='no_evidence'
