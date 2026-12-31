"""费用幂等键与同内容短时重复的 409 契约。"""
import uuid

from models import Expense

H = {'X-Account-ID': '1', 'X-Operator': 'user'}


def _payload(**extra):
    return {
        "functional_category": "管理费用",
        "payment_status": "unpaid",
        "category": "房租",
        "amount": "321.00",
        "expense_date": "2026-09-10",
        "payment_method": "company",
        "description": "虚构幂等测试",
        **extra,
    }


def test_same_request_id_returns_first_expense(client, db):
    request_id = f"req-{uuid.uuid4().hex}"
    first = client.post('/api/expenses', headers=H, json=_payload(request_id=request_id))
    assert first.status_code == 200, first.text
    first_id = first.json()['entity_id']

    second = client.post('/api/expenses', headers=H, json=_payload(request_id=request_id))
    assert second.status_code == 200, second.text
    assert second.json()['entity_id'] == first_id
    assert second.json()['data']['request_id'] == request_id
    assert second.json()['changes'].get('replayed') is True

    # Reopening a lost response looks up the exact request, independently of list pagination.
    for key, expected in ((request_id, [first_id]), (f"missing-{request_id}", [])):
        found = client.get('/api/expenses', headers=H, params={'request_id': key})
        assert found.status_code == 200, found.text
        assert found.json()['total'] == len(expected)
        assert [item['id'] for item in found.json()['items']] == expected

    # 同键不同事实不是第二笔、也不是修改原凭证，HTTP与MCP一致拒绝。
    for changed in ({"amount": "999.00"}, {"category": "办公用品"}):
        conflict = client.post('/api/expenses', headers=H,
            json=_payload(request_id=request_id, **changed))
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "DUPLICATE_ENTRY"
    db.expire_all()
    rows = db.query(Expense).filter(Expense.request_id == request_id).all()
    assert len(rows) == 1, "同 request_id 只能有一条费用"
    assert rows[0].id == first_id
    assert rows[0].category == "房租" and rows[0].amount_l1 == 321


def test_same_content_without_request_id_within_window_conflicts(client, db):
    description = f"虚构短时重复-{uuid.uuid4().hex[:8]}"
    first = client.post('/api/expenses', headers=H,
                        json=_payload(description=description))
    assert first.status_code == 200, first.text

    duplicate = client.post('/api/expenses', headers=H,
                            json=_payload(description=description))
    assert duplicate.status_code == 409, duplicate.text
    error = duplicate.json()["error"]
    assert error["code"] == "EXPENSE_DUPLICATE_SUSPECTED"
    first_id = first.json()['entity_id']
    assert error["data"]["confirm_field"] == "confirm_duplicate_expense_id"
    assert error["data"]["confirm_value"] == first_id
    assert "confirm_duplicate_expense_id" in error["message"]

    # 换了 request_id 也拦：内容重复不看幂等键
    another = client.post('/api/expenses', headers=H, json=_payload(
        description=description, request_id=f"req-{uuid.uuid4().hex}"))
    assert another.status_code == 409, another.text
    assert another.json()["error"]["code"] == "EXPENSE_DUPLICATE_SUSPECTED"

    rows = db.query(Expense).filter(Expense.description == description).all()
    assert len(rows) == 1

    # 错误确认值不能绕过窗口
    wrong = client.post('/api/expenses', headers=H, json=_payload(
        description=description, request_id=f"req-{uuid.uuid4().hex}",
        confirm_duplicate_expense_id=first_id + 999))
    assert wrong.status_code == 409, wrong.text

    # 用户确认后带精确 expense_id 重试，才允许同内容再记一笔
    confirmed = client.post('/api/expenses', headers=H, json=_payload(
        description=description, request_id=f"req-{uuid.uuid4().hex}",
        confirm_duplicate_expense_id=first_id))
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()['entity_id'] != first_id
    assert db.query(Expense).filter(Expense.description == description).count() == 2
