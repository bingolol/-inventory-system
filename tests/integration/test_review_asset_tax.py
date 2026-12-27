"""公开资产接口锁定购入原值、原发票税额与原始凭证。"""
import pytest
from decimal import Decimal
from helpers import get_account_id
from tests.integration.test_intake_business import complete_purchase, headers


@pytest.mark.parametrize('general,total,tax,asset_value', [(False, '113.00', '10.00', '113.00'), (True, '100.00', '13.00', '100.00'), (True, '113.00', '13.00', '100.00')])
def test_explicit_tax_change_cannot_overwrite_voucher(client, general, total, tax, asset_value):
    account_response = None
    if general:
        account_response = client.put(f'/api/accounts/{get_account_id()}', json={
            'name': '虚构一般纳税人', 'taxpayer_type': 'general',
            'effective_date': '2026-01-01', 'basis': '测试一般纳税人登记'}, headers=headers())
    assert not general or account_response.status_code == 200, account_response.text
    intake_id, _ = complete_purchase(client, '虚构税额更正.pdf')
    base = f'/api/intakes/{intake_id}/business'
    response = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
        'business_kind': 'fixed_asset', 'purpose': 'self_use', 'settlement': 'unpaid',
        'asset_code': 'TAX-REVIEW', 'asset_name': '虚构设备',
        'asset_start_date': '2026-10-01', 'useful_life': 36, 'salvage_rate': '0.05',
        'input_tax_deducted': general, **({'input_tax_deduction_date': '2026-10-02'} if general else {}),
    }}, headers=headers())
    assert response.status_code == 200, response.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
    assert result['status'] == 'executed', result
    asset_id = result['result']['business_id']
    endpoint = f'/api/fixed-assets/{asset_id}/with-invoice'
    missing = client.put(endpoint, json={'original_value': '113.00'}, headers=headers())
    assert missing.status_code == 422, missing.text
    assert missing.json()['error']['data']['field'] == 'tax_amount'
    updated = client.put(endpoint, json={'original_value': total, 'tax_amount': tax}, headers=headers())
    assert updated.status_code == 403, updated.text
    assert updated.json()['error']['code'] == 'READONLY_DATA'
    assets = client.get('/api/fixed-assets', headers=headers()).json()['items']
    card = next(row for row in assets if row['id'] == asset_id)
    assert Decimal(str(card['original_value'])) == Decimal(asset_value)
    response = client.get('/api/finance/journal/moves', headers=headers())
    assert response.status_code == 200, response.text
    rows = response.json()['items']
    source = [row for row in rows if row['source_model'] == 'fixed_asset_purchase' and row['source_id'] == asset_id]
    assert len(source) == 1, source
    assert not any(row['is_reversal'] for row in source)

    latest = max((row for row in source if not row['is_reversal']), key=lambda row: row['id'])
    detail = client.get(f"/api/finance/journal/moves/{latest['id']}", headers=headers()).json()
    amounts = {line['account_code']: (Decimal(str(line['debit'])), Decimal(str(line['credit']))) for line in detail['lines']}
    assert amounts['1601'] == (Decimal(asset_value), Decimal('0'))
    assert amounts['2202'] == (Decimal('0'), Decimal('113.00'))
    if general:
        assert amounts['222102'] == (Decimal('13.00'), Decimal('0'))
    else:
        assert '222102' not in amounts
