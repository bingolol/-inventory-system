"""#131 费用功能分类护栏：接口拒绝非法值，合法 4 值在费用创建与收件执行两条链路行为不变。"""
import uuid

from enums import EXPENSE_FUNCTIONAL_CATEGORIES
from tests.factories import create_intake, headers

EXPENSE_FACTS_BASE = {
    'business_kind': 'expense', 'purpose': 'expense', 'actual_date': '2026-09-01',
    'delivery_completed': True, 'amount_with_tax': '1300.00', 'tax_amount': '0.00',
    'has_invoice': False, 'expense_category': '房租', 'settlement': 'unpaid',
}


def _post_expense(client, functional_category=None):
    body = {"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid', 'category': '办公用品', 'amount': '100.00', 'expense_date': '2026-09-10',
            "description": f"虚构功能分类-{uuid.uuid4().hex[:8]}"}
    if functional_category is not None:
        body['functional_category'] = functional_category
    return client.post('/api/expenses', headers=headers(), json=body)


def _save_facts(client, intake_id, functional_category, expected_revision=0):
    return client.patch(f'/api/intakes/{intake_id}/business/facts', headers=headers(),
        json={'expected_revision': expected_revision, 'changes': {
            **EXPENSE_FACTS_BASE, 'functional_category': functional_category}})


class TestExpenseApiGuardrail:
    def test_illegal_functional_category_lists_four_legal_values_and_leaves_no_trace(self, client):
        expenses_before = client.get('/api/expenses', headers=headers()).json()['total']
        moves_before = client.get('/api/finance/journal/moves', headers=headers()).json()['total']
        response = _post_expense(client, '营业成本')
        assert response.status_code == 422, response.text
        error = response.json()['error']
        assert error['code'] == 'EXPENSE_FUNCTIONAL_CATEGORY_INVALID'
        assert error['action'] == 'user_select'
        for value in EXPENSE_FUNCTIONAL_CATEGORIES:
            assert value in error['message'], error['message']
        assert error['data']['functional_category'] == '营业成本'
        assert error['data']['valid_values'] == EXPENSE_FUNCTIONAL_CATEGORIES
        assert error['action_data']['options'] == EXPENSE_FUNCTIONAL_CATEGORIES
        assert error['ai_instruction'].startswith('STOP_RETRYING.')
        assert client.get('/api/expenses', headers=headers()).json()['total'] == expenses_before
        assert client.get('/api/finance/journal/moves', headers=headers()).json()['total'] == moves_before

    def test_four_legal_functional_categories_create_expense_unchanged(self, client):
        for value in EXPENSE_FUNCTIONAL_CATEGORIES:
            response = _post_expense(client, value)
            assert response.status_code == 200, (value, response.text)
            assert response.json()['data']['functional_category'] == value

    def test_missing_functional_category_keeps_management_default(self, client):
        response = _post_expense(client)
        assert response.status_code == 200, response.text
        assert response.json()['data']['functional_category'] == '管理费用'


class TestIntakeChainGuardrail:
    def test_illegal_functional_category_rejected_before_any_expense_exists(self, client):
        intake_id = create_intake(client, '非法功能分类.pdf')
        response = _save_facts(client, intake_id, '营业成本')
        assert response.status_code == 422, response.text
        assert not client.get('/api/expenses', headers=headers()).json()['items']

    def test_four_legal_functional_categories_execute_through_intake(self, client):
        for value in EXPENSE_FUNCTIONAL_CATEGORIES:
            intake_id = create_intake(client, f'功能分类{value}.pdf')
            base = f'/api/intakes/{intake_id}/business'
            assert _save_facts(client, intake_id, value).status_code == 200, value
            preview = client.post(base + '/preview', headers=headers())
            assert preview.status_code == 200, (value, preview.text)
            executed = client.post(base + '/execute', headers=headers(),
                json={'preview_token': preview.json()['preview_token']})
            assert executed.status_code == 200, (value, executed.text)
            assert executed.json()['result']['business_type'] == 'expense', value
