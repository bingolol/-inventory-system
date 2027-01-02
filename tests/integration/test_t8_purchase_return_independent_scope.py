"""Synthetic HTTP return + independent read: 2202 and 2241 never cancel each other."""
from decimal import Decimal
from uuid import uuid4

import pytest

from models import AuditLog, Inventory, OperationLog, PurchaseOrder, ReturnAllocation, StockMove

from factories import api_create_product,api_create_supplier
from helpers import make_headers,get_account_id
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount,
    LedgerAccountBalance, PurchaseReturn,
)

pytestmark=pytest.mark.integration


def _post_return(client, headers, order_id, product_id):
    returned = client.post(f'/api/purchases/{order_id}/return', headers=headers, json={
        'return_date': '2026-06-02', 'reason': 'T8 合成原单部分退货',
        'items': [{'product_id': product_id, 'quantity': 1}],
        'idempotency_key': f'T8-return-{uuid4().hex}'})
    assert returned.status_code == 200, returned.text


def _facts(client, db, method, *, extra_liability=False):
    headers = make_headers('user', account_id=get_account_id())
    supplier, _ = api_create_supplier(client, headers)
    product, _ = api_create_product(client, headers)
    order = client.post('/api/purchases/no-invoice', headers=headers, json={
        'supplier_id': supplier, 'business_date': '2026-06-01',
        'payment_method': 'company', 'payment_status': 'unpaid',
        'purpose': 'resale', 'items': [{'product_id': product, 'quantity': 4, 'unit_price': '25.00'}],
        'idempotency_key': f'T8-buy-{uuid4().hex}'})
    assert order.status_code == 200, order.text
    oid = order.json()['data']['purchase_id']
    _post_return(client, headers, oid, product)
    db.expire_all()
    ret = db.query(PurchaseReturn).filter_by(original_order_id=oid).one()
    assert ret.total_with_tax_l1 == Decimal('25.00')
    if method == 'company':
        assert not extra_liability
        return headers, supplier, ret

    # Old private-advance purchase/return histories can exist without a verified
    # person ledger. New independent private returns are NOT allowed: generate
    # both source documents and their actual inventory/GL amounts through valid
    # company HTTP operations, then load a separate historical test copy.
    assert method == 'private_advance'
    ret_id = ret.id
    inventory = db.query(Inventory).filter_by(account_id=get_account_id(), product_id=product).one()
    assert (inventory.quantity_l4, inventory.total_value_l4) == (3, Decimal('75.00'))
    inventory_after_one = {key: getattr(inventory, key) for key in (
        'quantity_l4', 'total_value_l4', 'average_cost_l4', 'last_updated')}
    old_audit_ids = {model: {row.id for row in db.query(model)} for model in (OperationLog, AuditLog)}
    extra_id = None
    if extra_liability:
        # A second valid return provides a REAL extra posted 25 voucher. In the
        # historical copy only its voucher survives, erroneously attached to the
        # first return. It is not an additional real goods return or cash refund.
        db.rollback()
        _post_return(client, headers, oid, product)
        db.expire_all()
        extra = db.query(PurchaseReturn).filter(PurchaseReturn.original_order_id == oid,
                                               PurchaseReturn.id != ret_id).one()
        assert extra.total_with_tax_l1 == Decimal('25.00')
        extra_id = extra.id
    ret = db.get(PurchaseReturn, ret_id)
    order = db.get(PurchaseOrder, oid)
    ledger_id = ret.ledger_id
    original = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type='purchase_order',
                                               source_id=oid, is_reversal=False, state='posted').one()
    ap = db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code='2202').one()
    advance = db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code='2241').one()
    original_credit = db.query(AccountMoveLine).filter_by(move_id=original.id, ledger_account_id=ap.id).one()
    original_debit = db.query(AccountMoveLine).filter_by(move_id=ret.move_id, ledger_account_id=ap.id).one()
    assert (original_credit.debit_l2, original_credit.credit_l2, original_credit.partner_id) == (
        Decimal('0'), Decimal('100'), supplier)
    assert (original_debit.debit_l2, original_debit.credit_l2, original_debit.partner_id) == (
        Decimal('25'), Decimal('0'), supplier)
    liability_lines = [original_credit, original_debit]
    # Preserve the old unpaid record and unknown person identity. Only the
    # historical payment classification and its actual two responsibility lines
    # change; price, source IDs, dates, allocations and stock facts remain real.
    changes = [(order, {'payment_method': 'private_advance', 'idempotency_key': None})]
    changes.extend((line, {'ledger_account_id': advance.id, 'partner_type': 'advancer',
                           'partner_id': None, 'amount_residual_l2': line.debit_l2 or line.credit_l2,
                           'reconciled': False}) for line in liability_lines)
    if extra_id is not None:
        extra = db.get(PurchaseReturn, extra_id)
        extra_move = db.get(AccountMove, extra.move_id)
        extra_debit = db.query(AccountMoveLine).filter_by(move_id=extra_move.id, ledger_account_id=ap.id).one()
        assert (extra_debit.debit_l2, extra_debit.credit_l2) == (Decimal('25'), Decimal('0'))
        liability_lines.append(extra_debit)
        changes.extend([
            (extra_move, {'source_id': ret_id}),
            (extra_debit, {'amount_residual_l2': extra_debit.debit_l2, 'reconciled': False}),
            (extra, None), (inventory, inventory_after_one),
        ])
        allocation = db.query(ReturnAllocation).filter_by(account_id=order.account_id,
            order_type='purchase_order', order_id=oid, return_type='purchase_return', return_id=extra_id).one()
        movement = db.query(StockMove).filter_by(account_id=order.account_id, product_id=product,
            cause_source_type='purchase_return', cause_source_id=extra_id).one()
        assert allocation.current_cost == Decimal('25') and movement.quantity_l1 == -1
        changes.extend([(allocation, None), (movement, None)])
        # These are all and only the second synthetic source's business audits;
        # do not manufacture a surviving audit claiming a second goods return.
        changes.extend((row, None) for model, ids in old_audit_ids.items()
                       for row in db.query(model) if row.id not in ids)

    # The company seed may have automatically reconciled 2202. That old pairing
    # cannot now link the two newly historical 2241 lines to 2202. Only remove
    # pairs of these exact source lines and restore their real full residuals.
    ids = {line.id for line in liability_lines}
    for partial in db.query(AccountPartialReconcile).filter_by(ledger_id=ledger_id):
        if partial.debit_move_id in ids or partial.credit_move_id in ids:
            assert {partial.debit_move_id, partial.credit_move_id} <= ids
            changes.append((partial, None))
    # Cache agrees with the historical GL lines (including deliberately wrong
    # extra 2202). The independent read must still catch the source mismatch.
    ap_balance = db.query(LedgerAccountBalance).filter_by(ledger_account_id=ap.id).one()
    advance_balance = db.query(LedgerAccountBalance).filter_by(ledger_account_id=advance.id).one()
    assert (ap_balance.debit_total_l4, ap_balance.credit_total_l4) == (
        Decimal('50') if extra_liability else Decimal('25'), Decimal('100'))
    assert (advance_balance.debit_total_l4, advance_balance.credit_total_l4) == (Decimal('0'), Decimal('0'))
    extra_debit_amount = Decimal('25') if extra_liability else Decimal('0')
    changes.extend([
        (ap_balance, {'debit_total_l4': extra_debit_amount, 'credit_total_l4': Decimal('0'),
                      'balance_l4': extra_debit_amount}),
        (advance_balance, {'debit_total_l4': Decimal('25'), 'credit_total_l4': Decimal('100'),
                           'balance_l4': Decimal('-75')}),
    ])
    db.load_history(*changes)
    ret = db.get(PurchaseReturn, ret_id)
    assert db.query(PurchaseReturn).filter_by(original_order_id=oid).count() == 1
    assert db.query(ReturnAllocation).filter_by(account_id=order.account_id, order_id=oid,
        order_type='purchase_order', return_type='purchase_return').count() == 1
    assert db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type='purchase_return',
        source_id=ret_id, state='posted').count() == (2 if extra_liability else 1)
    return headers, supplier, ret


def _read(client,headers,day):
    response=client.get('/api/accounting/independent-reconciliation',params={'as_of':day},headers=headers)
    assert response.status_code==200,response.text
    return response.json()


def _amount_result(data,ret):
    return next(row for row in data['object_results'] if row['category']=='return_voucher_amount'
                and row['source_id']==ret.id and row['source_kind']=='purchase_return' and not row['key_suffix'])


def _ap(data):
    return next(row for row in data['object_results'] if row['category']=='gl_payable_balance')


@pytest.mark.parametrize('method,liability,before,after',[
    ('company','2202','100.00','75.00'),
    ('private_advance','2241','0.00','0.00'),
])
def test_correct_return_uses_actual_liability_without_subtracting_private_advance_from_purchase_ap(
        client,db,fresh_tables,method,liability,before,after):
    headers,_,ret=_facts(client,db,method)
    actual=db.query(AccountMoveLine.debit_l2,LedgerAccount.code).join(
        LedgerAccount,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id==ret.move_id,AccountMoveLine.debit_l2>0).all()
    assert actual==[(Decimal('25.00'),liability)]
    before_return=_read(client,headers,'2026-06-01')
    after_return=_read(client,headers,'2026-06-02')
    assert _ap(before_return)['expected']==_ap(before_return)['actual']==before
    assert _ap(after_return)['expected']==_ap(after_return)['actual']==after
    row=_amount_result(after_return,ret)
    assert row['outcome']=='matched' and row['expected']==row['actual']=='25.00'
    assert not any(item['category']=='return_voucher_amount' and item['source_document']['id']==ret.id
                   for item in after_return['sections']['orders']['items'])


def test_wrong_extra_2202_cannot_pass_same_amount_private_return_or_erase_difference(client,db,fresh_tables):
    headers,_,ret=_facts(client,db,'private_advance',extra_liability=True)
    data=_read(client,headers,'2026-06-02')
    errors=data['sections']['orders']['items']
    assert any(item['category']=='return_voucher_amount' and item['key_suffix']=='unexpected_liability'
               and item['source_document']['id']==ret.id and item['difference_amount']=='25.00' for item in errors)
    assert _amount_result(data,ret)['outcome']=='difference'
    ap=_ap(data)
    assert ap['outcome']=='difference' and ap['expected']=='0.00' and ap['actual']=='-25.00'
