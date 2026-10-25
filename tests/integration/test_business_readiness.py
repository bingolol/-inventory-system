"""报表预检必须定位具体业务来源，不以同商品汇总代替。"""
from helpers import make_headers, get_account_id
from factories import api_create_product
from tests.fixtures.report_xls_template import build_template


def test_future_test_adjustment_does_not_taint_historical_regular_adjustment(client):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构跨期调整产品')
    for quantity, day, reason in [(1, '2026-09-20', '正式盘盈'), (2, '2026-10-20', '调整测试')]:
        response = client.put(f'/api/inventory/{product}', json={'quantity': quantity, 'unit_cost': '1000',
            'adjust_date': day, 'reason': reason}, headers=h)
        assert response.status_code == 200, response.text
    q3 = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=h).json()
    assert not any(row['code'] == 'suspicious_source' for row in q3['precheck']['issues'])
    october = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'monthly', 'date': '2026-10-31'}, headers=h).json()
    suspect = [row for row in october['precheck']['issues'] if row['code'] == 'suspicious_source']
    assert len(suspect) == 1
    assert suspect[0]['amount'] == '1000.00'


def test_unrelated_regular_adjustment_cannot_cancel_unreviewed_test_source(client):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构同商品不同来源')
    for quantity, day, reason in [(1, '2026-09-20', '调整测试'), (0, '2026-09-21', '正式盘亏')]:
        response = client.put(f'/api/inventory/{product}', json={'quantity': quantity, 'unit_cost': '1000',
            'adjust_date': day, 'reason': reason}, headers=h)
        assert response.status_code == 200, response.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=h).json()
    assert any(row['code'] == 'suspicious_source' for row in report['precheck']['issues'])


def test_non_padded_business_date_is_normalized_before_historical_cutoff(client):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构非补零日期来源')
    response = client.put(f'/api/inventory/{product}', json={'quantity': 1, 'unit_cost': '1000',
        'adjust_date': '2026-1-10', 'reason': '调整测试'}, headers=h)
    assert response.status_code == 200, response.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=h).json()
    assert any(row['code'] == 'suspicious_source' for row in report['precheck']['issues'])


def test_new_test_reason_without_inventory_movement_does_not_look_like_legacy_unknown(client):
    h = make_headers(operator='user', account_id=get_account_id())
    unchanged, _ = api_create_product(client, h, name='虚构无变化库存商品')
    response = client.put(f'/api/inventory/{unchanged}', json={'quantity': 0,
        'adjust_date': '2026-09-21', 'reason': '调整测试，仅演示无库存流水'}, headers=h)
    assert response.status_code == 200, response.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=h).json()
    assert not any(row['code'] == 'suspicious_source' for row in report['precheck']['issues'])


def test_suspicious_source_blocks_report_finalization_and_template_export(client):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构报表阻断异常来源')
    response = client.put(f'/api/inventory/{product}', json={'quantity': 1, 'unit_cost': '1000',
        'adjust_date': '2026-09-15', 'reason': '调整测试'}, headers=h)
    assert response.status_code == 200, response.text
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form,
        files={'template': ('虚构模板.xls', template)}, headers=h)
    assert preview.status_code == 200, preview.text
    assert preview.json()['ready'] is False
    exported = client.post('/api/export/cwbb-xqykjzz', data={**form,
        'expected_fingerprint': preview.json()['fingerprint']}, files={'template': ('虚构模板.xls', template)}, headers=h)
    assert exported.status_code == 422, exported.text
    assert exported.json()['error']['code'] == 'REPORT_NOT_READY'
