"""#104 多数量行部分退货累计分摊尾差。"""
import uuid
from decimal import Decimal

from factories import api_create_product
from models import ReturnAllocation
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_invoice_line_tax import _post_quick, _seed_stock
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _all_purchase_return_amounts(db):
    """把该库全部 purchase_return 凭证按科目累计（三段分次退货要逐分闭合到整票）。"""
    move_ids = [move.id for move in db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return').all()]
    assert move_ids, '采购退货未生成任何凭证'
    totals = {}
    rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id.in_(move_ids))
        .all()
    )
    for code, debit, credit in rows:
        debit, credit = Decimal(str(debit or 0)), Decimal(str(credit or 0))
        prev_debit, prev_credit = totals.get(code, (Decimal('0.00'), Decimal('0.00')))
        totals[code] = (prev_debit + debit, prev_credit + credit)
    return totals


def test_purchase_return_cumulative_tail_closes_exactly(client, db):
    _switch_to_general(client)
    product = api_create_product(client, _headers())[0]
    created = _post_quick(client, {

        # GT-D06：专票按已认证录入，采购成本取不含税口径
        "certification_status": 'certified', "certification_date": '2026-06-15',
        "is_red_invoice": False,
        'invoice_no': f'TAIL-{uuid.uuid4().hex[:10]}', 'direction': 'in',
        'invoice_type': 'special', 'amount_with_tax': '113.00',
        'tax_rate': None, 'tax_amount': '13.00',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': product, 'quantity': 3,
                   'unit_price': '33.333333', 'tax_rate': '0.13',
                   'tax_amount': '13.00', 'amount_with_tax': '113.00'}],
    })
    assert created.status_code == 200, created.text
    order_id = created.json()['data']['related_order_id']

    for step in range(3):
        response = client.post(
            f'/api/purchases/{order_id}/return', headers=_headers(),
            json={'return_date': '2026-06-20', 'reason': '分次退货',
                  'idempotency_key': f'purchase-tail-{order_id}-{step}',
                  'items': [{'product_id': product, 'quantity': 1}]})
        assert response.status_code == 200, response.text

    db.expire_all()
    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'purchase_order',
        ReturnAllocation.order_id == order_id,
        ReturnAllocation.product_id == product,
    ).order_by(ReturnAllocation.id).all()
    assert [row.current_cost for row in allocations] == [
        Decimal('33.33'), Decimal('33.34'), Decimal('33.33')]
    assert sum(row.current_cost for row in allocations) == Decimal('100.00')
    assert [row.current_tax for row in allocations] == [
        Decimal('4.33'), Decimal('4.34'), Decimal('4.33')]
    assert sum(row.current_tax for row in allocations) == Decimal('13.00')
    # 含税额闭合：逐次成本+税额合计等于整票价税合计，不留 1 分尾差
    assert sum(row.current_cost + row.current_tax for row in allocations) == Decimal('113.00')
    # 应付/库存/进项税三条余额同样逐分退干净（#104 验收第 2 条的「应付」侧）
    amounts = _all_purchase_return_amounts(db)
    assert amounts['2202'] == (Decimal('113.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('100.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('13.00'))


def test_sale_return_cost_traces_locked_cost_and_closes(client, db):
    _switch_to_general(client)
    product = api_create_product(client, _headers())[0]
    _seed_stock(client, product, quantity=100, unit_cost='50.00')
    created = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'SALE-TAIL-{uuid.uuid4().hex[:10]}', 'direction': 'out',
        'invoice_type': 'ordinary', 'amount_with_tax': '113.00',
        'tax_rate': '0.13', 'tax_amount': '13.00',
        'counterparty_name': '虚构客户', 'seller_name': '本账本',
        'buyer_name': '虚构客户', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'sale_order_action': 'auto_create',
        'items': [{'product_id': product, 'quantity': 3,
                   'unit_price': '33.333333', 'tax_rate': '0.13',
                   'tax_amount': '13.00', 'amount_with_tax': '113.00'}],
    })
    assert created.status_code == 200, created.text
    order_id = created.json()['data']['related_order_id']

    for step in range(3):
        response = client.post(
            f'/api/sales/{order_id}/return', headers=_headers(),
            json={'return_date': '2026-06-20', 'reason': '分次退货',
                  'idempotency_key': f'sale-tail-{order_id}-{step}',
                  'items': [{'product_id': product, 'quantity': 1}]})
        assert response.status_code == 200, response.text

    db.expire_all()
    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'sale_order',
        ReturnAllocation.order_id == order_id,
        ReturnAllocation.product_id == product,
    ).order_by(ReturnAllocation.id).all()
    assert [row.current_cost for row in allocations] == [
        Decimal('50.00'), Decimal('50.00'), Decimal('50.00')]
    assert sum(row.current_cost for row in allocations) == Decimal('150.00')
    assert all(row.basis_json['cost_source'] == 'locked_sale_cost'
               for row in allocations)
