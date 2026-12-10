"""422 校验错误中文化与固定资产枚举校验回归。"""
import pytest
from pydantic import ValidationError

from tests.helpers import headers
from schemas.finance import FixedAssetOut
from schemas.invoice import FixedAssetBlock
from helpers import field




def asset_payload(**overrides):
    payload = {

        "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": 'company',
        "asset_code": "FA-LOCALIZE-001",
        "name": "虚构校验设备",
        "category": "机器设备",
        "original_value": "1000.00",
        "salvage_rate": "0",
        "useful_life": 12,
        "depreciation_method": "年限平均法",
        "start_date": "2026-01-01",
        "status": "在用",
    }
    payload.update(overrides)
    return payload


def test_fixed_asset_english_status_is_rejected_with_chinese_legal_values(client):
    response = client.post('/api/fixed-assets', json=asset_payload(status='in_use'), headers=headers())

    assert response.status_code == 422, response.text
    error = response.json()['error']
    details = error['data']['details']
    assert error['code'] == 'VALIDATION_ERROR'
    assert error['data']['field'] == 'status'
    assert '资产状态' in details
    assert 'in_use' in details
    assert '在用' in details and '停用' in details
    assert 'String should' not in details


def test_fixed_asset_english_depreciation_method_is_rejected_with_chinese_legal_values(client):
    response = client.post('/api/fixed-assets', json=asset_payload(depreciation_method='straight_line'), headers=headers())

    assert response.status_code == 422, response.text
    details = response.json()['error']['data']['details']
    assert '折旧方法' in details
    assert 'straight_line' in details
    assert '年限平均法' in details
    assert 'String should' not in details


def test_numeric_validation_message_is_chinese_and_points_to_the_field(client):
    response = client.post('/api/fixed-assets', json=asset_payload(tax_rate='13'), headers=headers())

    assert response.status_code == 422, response.text
    error = response.json()['error']
    details = error['data']['details']
    assert error['data']['field'] == 'tax_rate'
    assert '税率' in details
    assert '不能大于 1' in details
    assert '当前值：13' in details
    assert 'Input should' not in details


def test_fixed_asset_update_also_rejects_english_status(client):
    response = client.put('/api/fixed-assets/999999', json={'status': 'in_use'}, headers=headers())

    assert response.status_code == 422, response.text
    details = response.json()['error']['data']['details']
    assert '资产状态' in details
    assert '在用' in details


def test_invoice_fixed_asset_block_rejects_english_status():
    with pytest.raises(ValidationError) as failure:
        FixedAssetBlock(
            asset_code='FA-INVOICE-001',
            asset_name='虚构发票设备',
            salvage_rate='0',
            useful_life=12,
            start_date='2026-01-01',
            asset_status='in_use',
        )

    message = str(failure.value)
    assert 'asset_status' in message
    assert '在用' in message


def test_fixed_asset_output_still_reads_legacy_english_status():
    asset = FixedAssetOut(
        id=1,
        account_id=1,
        asset_code='FA-LEGACY-001',
        name='历史英文状态设备',
        original_value='1000.00',
        salvage_rate='0',
        useful_life=12,
        depreciation_method='年限平均法',
        start_date='2026-01-01',
        accumulated_depreciation='0',
        status='in_use',
        created_at='2026-01-01T00:00:00',
        updated_at='2026-01-01T00:00:00',
    )

    assert asset.status == 'in_use'
