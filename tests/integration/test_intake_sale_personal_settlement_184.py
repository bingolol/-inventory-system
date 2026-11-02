"""#184 接口层：销售 + 个人垫付在保存事实这一步就被拒，采购侧行为不变。

响应信封用 {ok, error:{code,message}}；本文件不碰真实账本，只用测试库与虚构资料。
"""
from tests.factories import create_intake, headers


SALE_AND_PERSONAL = {
    'business_kind': 'sale', 'purpose': 'service', 'actual_date': '2026-09-28',
    'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人',
}


class TestSaveFactsRejectsSalePersonalAdvance:
    def test_first_save_is_rejected_and_nothing_is_stored(self, client):
        intake_id = create_intake(client, '销售垫付-首次保存184.pdf')
        endpoint = f'/api/intakes/{intake_id}/business'

        response = client.patch(endpoint + '/facts',
                                json={'expected_revision': 0, 'changes': SALE_AND_PERSONAL},
                                headers=headers())

        assert response.status_code == 422, response.text
        error = response.json()['error']
        assert error['code'] == 'INTAKE_SETTLEMENT_INVALID'
        assert '个人垫付' in error['message']
        saved = client.get(endpoint, headers=headers()).json()
        assert saved['revision'] == 0
        assert saved['facts'] == {}

    def test_saved_company_settlement_cannot_be_switched_to_personal(self, client):
        intake_id = create_intake(client, '销售垫付-改个人184.pdf')
        endpoint = f'/api/intakes/{intake_id}/business'
        first = client.patch(endpoint + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'sale', 'purpose': 'service', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'settlement': 'company', 'bank_account_id': 1,
        }}, headers=headers())
        assert first.status_code == 200, first.text
        assert first.json()['revision'] == 1

        second = client.patch(endpoint + '/facts', json={'expected_revision': 1, 'changes': {
            'settlement': 'personal', 'advancer_name': '虚构垫付人'}}, headers=headers())

        assert second.status_code == 422, second.text
        assert second.json()['error']['code'] == 'INTAKE_SETTLEMENT_INVALID'
        reloaded = client.get(endpoint, headers=headers()).json()
        assert reloaded['revision'] == 1                    # 被拒的保存不推进版本
        assert reloaded['facts']['settlement'] == 'company'

    def test_business_kind_switch_to_sale_rejects_stored_personal_advance(self, client):
        """先存采购+个人垫付，再把业务类型改成销售：合并后的事实同样被拒。"""
        intake_id = create_intake(client, '销售垫付-改类型184.pdf')
        endpoint = f'/api/intakes/{intake_id}/business'
        first = client.patch(endpoint + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人',
        }}, headers=headers())
        assert first.status_code == 200, first.text

        second = client.patch(endpoint + '/facts', json={'expected_revision': 1, 'changes': {
            'business_kind': 'sale', 'purpose': 'service'}}, headers=headers())

        assert second.status_code == 422, second.text
        assert second.json()['error']['code'] == 'INTAKE_SETTLEMENT_INVALID'
        assert client.get(endpoint, headers=headers()).json()['revision'] == 1


class TestPurchasePersonalAdvanceUnchanged:
    def test_purchase_with_personal_advance_still_saves(self, client):
        intake_id = create_intake(client, '采购垫付-仍放行184.pdf')
        endpoint = f'/api/intakes/{intake_id}/business'

        response = client.patch(endpoint + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人',
        }}, headers=headers())

        assert response.status_code == 200, response.text
        assert response.json()['facts']['settlement'] == 'personal'


class TestEnumsEndpointExposesCombination:
    def test_sale_settlement_options_exclude_personal_advance(self, client):
        payload = client.get('/api/enums', headers=headers()).json()

        allowed = payload['values']['intake_settlement_by_business_kind']
        assert allowed['sale'] == ['unpaid', 'company']
        assert 'personal' in allowed['purchase']
        assert payload['labels']['intake_settlement']['personal'] == '个人垫付'
