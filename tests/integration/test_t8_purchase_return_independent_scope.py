"""Synthetic HTTP return + independent read: 2202 and 2241 never cancel each other."""
from decimal import Decimal
from uuid import uuid4

import pytest

from factories import api_create_product,api_create_supplier
from helpers import make_headers,get_account_id
from models_finance import AccountMove,AccountMoveLine,LedgerAccount,PurchaseReturn

pytestmark=pytest.mark.integration


def _facts(client,db,method):
    headers=make_headers('user',account_id=get_account_id())
    supplier,_=api_create_supplier(client,headers)
    product,_=api_create_product(client,headers)
    key=uuid4().hex
    order=client.post('/api/purchases/no-invoice',headers=headers,json={
        'supplier_id':supplier,'business_date':'2026-06-01','payment_method':method,'payment_status':'unpaid',
        'purpose':'resale','items':[{'product_id':product,'quantity':4,'unit_price':'25.00'}],
        'idempotency_key':f'T8-buy-{key}'})
    assert order.status_code==200,order.text
    oid=order.json()['data']['purchase_id']
    returned=client.post(f'/api/purchases/{oid}/return',headers=headers,json={'return_date':'2026-06-02',
        'reason':'T8 合成原单部分退货','items':[{'product_id':product,'quantity':1}],
        'idempotency_key':f'T8-return-{key}'})
    assert returned.status_code==200,returned.text
    db.expire_all()
    ret=db.query(PurchaseReturn).filter_by(original_order_id=oid).one()
    assert ret.total_with_tax_l1==Decimal('25.00')
    return headers,supplier,ret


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
    headers,supplier,ret=_facts(client,db,'private_advance')
    original=db.get(AccountMove,ret.move_id)
    # A deliberate, wholly synthetic legacy journal defect. The actual original
    # voucher remains intact; this persisted draft->posted fixture is never
    # available via a new application route or written to an existing workspace.
    extra=AccountMove(ledger_id=original.ledger_id,journal_id=original.journal_id,
        date_l1=original.date_l1,state='draft',name='SYNTHETIC-HISTORICAL-RETURN-'+uuid4().hex[:8],
        move_type='purchase_return',source_type='purchase_return',source_id=ret.id,
        amount_total_l2=Decimal('25'),amount_untaxed_l2=Decimal('25'),amount_tax_l2=Decimal('0'))
    db.add(extra);db.flush()
    for code,debit,credit in [('2202',25,0),('1405',0,25)]:
        account=db.query(LedgerAccount).filter_by(ledger_id=original.ledger_id,code=code).one()
        db.add(AccountMoveLine(move_id=extra.id,ledger_account_id=account.id,debit_l2=Decimal(debit),
            credit_l2=Decimal(credit),partner_type='supplier' if debit else None,partner_id=supplier if debit else None))
    db.flush();extra.state='posted';db.commit()
    data=_read(client,headers,'2026-06-02')
    errors=data['sections']['orders']['items']
    assert any(item['category']=='return_voucher_amount' and item['key_suffix']=='unexpected_liability'
               and item['source_document']['id']==ret.id and item['difference_amount']=='25.00' for item in errors)
    assert _amount_result(data,ret)['outcome']=='difference'
    ap=_ap(data)
    assert ap['outcome']=='difference' and ap['expected']=='0.00' and ap['actual']=='-25.00'
