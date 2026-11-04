"""待办按季度属期解析附加税申报，不能把 YYYY-Qn 当 YYYY-MM 读取。"""
from datetime import date, datetime
from decimal import Decimal

from models_finance import SurchargeDeclaration
from services.business_todos import _declared_unpaid
from tests.factories import ensure_default_account


def test_quarter_surcharge_declaration_builds_todo_with_quarter_bounds(db):
    ensure_default_account(db, account_id=1)
    db.add(SurchargeDeclaration(
        account_id=1, period='2026-Q3', vat_declaration_id=1,
        vat_payable_l1=Decimal('100.00'), total_l1=Decimal('10.00'),
        declared_at=datetime(2026, 10, 10, 9, 0),
    verification_status='pending',
    ))
    db.flush()

    tasks = _declared_unpaid(db, 1, date(2026, 10, 29))

    task = next(item for item in tasks if item['key'] == 'declaration:surcharge:2026-q3')
    assert task['kind'] == 'declared_unpaid'
    assert task['period_start'] == '2026-07-01'
    assert task['period_end'] == '2026-09-30'
    assert task['source']['remaining_amount'] == '10.00'
