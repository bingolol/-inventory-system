"""01—08公开入口的跨任务衔接回归，全部使用隔离虚构数据。"""
from decimal import Decimal
from test_support.ledger_binding import discovered_test_selection
import pytest

from helpers import add_order_action, get_account_id, order_lines
from tests.factories import complete_purchase, headers, create_intake


@pytest.mark.parametrize('field,value', [('seller_name', '另一销方'), ('buyer_name', '另一买方'), ('tax_rate', '0.06')])
def test_same_number_and_amount_still_reject_conflicting_parties_or_rate(client, field, value):
    first = create_intake(client, '已登记票面.pdf')
    draft = {
"certification_status": 'n_a', "is_red_invoice": False,'invoice_no': 'PARTY-CONFLICT', 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构销方', 'buyer_name': '虚构买方',
        'issue_date': '2026-09-28', 'tax_rate': '0.01', 'amount_with_tax': '113.00', 'tax_amount': '1.00'}
    assert client.patch(f'/api/intakes/{first}', json=draft, headers=headers()).status_code == 200
    posted = client.post(f'/api/intakes/{first}/post', headers=headers(),
                         json=order_lines(amount_with_tax='113.00', tax_amount='1.00', tax_rate='0.01'))
    assert posted.status_code == 200, posted.text
    second = create_intake(client, '冲突票面原件.pdf')
    response = client.patch(f'/api/intakes/{second}', json={**draft, field: value}, headers=headers())
    assert response.status_code == 409, response.text
    assert field in response.json()['error']['data']['conflicts']
    assert field not in response.json()['error']['message']


def test_late_official_invoice_does_not_silently_link_conflicting_intake(client):
    intake_id = create_intake(client, '冲突原件.pdf')
    draft = {
"certification_status": 'n_a', "is_red_invoice": False,'invoice_no': 'REVIEW-LATE-INVOICE', 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '虚构供应商', 'issue_date': '2026-09-28', 'tax_rate': '0.01',
        'amount_with_tax': '113.00', 'tax_amount': '1.00'}
    assert client.patch(f'/api/intakes/{intake_id}', json=draft, headers=headers()).status_code == 200
    created = client.post('/api/invoices', json=add_order_action({
        "certification_status": 'n_a', "is_red_invoice": False,**draft, 'amount_with_tax': '999.00',
        'amount_without_tax': '998.00'}), headers=headers())
    assert created.status_code == 200, created.text
    response = client.post(f'/api/intakes/{intake_id}/post', headers=headers())
    assert response.status_code == 409, response.text
    assert 'amount_with_tax' in response.json()['error']['data']['conflicts']
    saved = client.get(f'/api/intakes/{intake_id}', headers=headers()).json()
    assert saved['status'] == 'pending'
    assert saved['invoice_id'] is None
    assert saved['amount_with_tax'] == '113.00'


def test_undeducted_asset_repeated_and_changed_invoice_updates_preserve_tax_treatment(client):
    response = client.put(f'/api/accounts/{get_account_id()}', json={
        'name': '虚构未抵扣公司', 'taxpayer_type': 'general',
        'effective_date': '2026-01-01', 'basis': '测试一般纳税人登记'}, headers=headers())
    assert response.status_code == 200, response.text
    intake_id, _ = complete_purchase(client, '未抵扣资产.pdf')
    base = f'/api/intakes/{intake_id}/business'
    changed = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
        'business_kind': 'fixed_asset', 'purpose': 'self_use', 'settlement': 'unpaid',
        'asset_code': 'UNDEDUCTED-REVIEW', 'asset_name': '未抵扣设备', 'asset_start_date': '2026-10-01',
        'useful_life': 36, 'salvage_rate': '0.05', 'input_tax_deducted': False}}, headers=headers())
    assert changed.status_code == 200, changed.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    executed = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
    assert executed['status'] == 'executed', executed
    asset_id = executed['result']['business_id']
    endpoint = f'/api/fixed-assets/{asset_id}/with-invoice'
    for total, tax in [('113.00', '13.00'), ('226.00', '26.00')]:
        response = client.put(endpoint, json={'original_value': total, 'tax_amount': tax}, headers=headers())
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "READONLY_DATA"
        moves = client.get('/api/finance/journal/moves', headers=headers()).json()['items']
        asset_moves = [row for row in moves if row['source_model'] == 'fixed_asset_purchase' and row['source_id'] == asset_id]
        assert len(asset_moves) == 1
        latest = max((row for row in asset_moves if not row['is_reversal']), key=lambda row: row['id'])
        voucher = client.get(f"/api/finance/journal/moves/{latest['id']}", headers=headers()).json()
        assert voucher['date'][:10] == '2026-09-28'
        amounts = {line['account_code']: Decimal(str(line['debit'])) for line in voucher['lines']}
        assert amounts['1601'] == Decimal('113.00')
        assert '222102' not in amounts


def test_assistant_surcharge_preview_can_read_existing_vat_declaration(client):
    # 专票形成正数本地税额；只测试本地声明和参考资料读取，不发送到税务机关。
    invoice = client.post('/api/invoices', json=add_order_action({
        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': 'SURCHARGE-PREVIEW', 'direction': 'out', 'invoice_type': 'special',
        'counterparty_name': '虚构客户', 'issue_date': '2026-09-28', 'tax_rate': '0.01',
        'amount_without_tax': '100.00', 'tax_amount': '1.00', 'amount_with_tax': '101.00',
    }), headers=headers())
    assert invoice.status_code == 200, invoice.text
    declared = client.post('/api/tax/declare', json={'period': '2026-Q3', 'taxpayer_type': 'small_scale'}, headers=headers())
    assert declared.status_code == 200, declared.text
    from mcp_server import tools
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
    result = tools.declare_surcharge({
        'period': '2026-Q3',
        'urban_construction_tax_l1': 0.07,
        'education_surcharge_l1': 0,
        'local_education_surcharge_l1': 0,
        'dry_run': True,
    })
    assert result['suggested_amounts'] is not None, result
    # 种子精确值（#122）：专票税额 1.00，城建税 7%（未减半）= 0.07；小规模教育附加豁免为 0
    assert result['suggested_amounts']['urban'] == 0.07
    assert result['suggested_amounts']['edu'] == 0.0
    assert result['suggested_amounts']['local_edu'] == 0.0


def test_mixed_line_rates_keep_explicit_total_tax_without_recalculating_from_header(client):
    from factories import api_create_product
    intake_id, product_id = complete_purchase(client, '混合税率核对.pdf')
    second_product, _ = api_create_product(client, headers(), name='第二种虚构备件')
    # 沿用已批准旧票面头字段约定；13%只是明确填写的头字段，整票税额固定取票面19。
    changed = client.patch(f'/api/intakes/{intake_id}', json={
        'amount_with_tax': '219.00', 'tax_amount': '19.00', 'tax_rate': '0.13'}, headers=headers())
    assert changed.status_code == 200, changed.text
    base = f'/api/intakes/{intake_id}/business'
    # 明细单价为含税口径（各行含税合计=价税合计）：113×1 + 106×1 = 219，
    # 税额 13（13%）+ 6（6%）= 19，与票面头字段一致；
    # 行税额契约（#92）：多行含税票必须逐行给 tax_amount，不能只写整票头字段
    changed = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
        'amount_with_tax': '219.00', 'tax_amount': '19.00', 'settlement': 'unpaid',
        'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '113.00', 'tax_rate': '0.13',
                   'tax_amount': '13.00'},
                  {'product_id': second_product, 'quantity': 1, 'unit_price': '106.00', 'tax_rate': '0.06',
                   'tax_amount': '6.00'}]}}, headers=headers())
    assert changed.status_code == 200, changed.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    assert sum(Decimal(row['value']) for row in preview['preview']['inventory_changes']) == Decimal('219.00')
    executed = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
    assert executed['status'] == 'executed', executed
    invoices = client.get('/api/invoices', headers=headers()).json()['items']
    assert len(invoices) == 1
    assert Decimal(str(invoices[0]['tax_amount'])) == Decimal('19.00')
