"""Actual synthetic bank reconciliation fee generation and independent source checks."""
from decimal import Decimal
import pytest
from factories import api_create_bank_account
from helpers import make_headers,get_account_id
from models import BankTransaction
from models_bank import ReconciliationItem

pytestmark=pytest.mark.integration


def _post(client,headers,path,body=None,params=None):
    response=client.post(path,headers=headers,json=body,params=params)
    assert response.status_code==200,response.text
    return response.json()


def _real_fee(client,db):
    aid=get_account_id();headers=make_headers('user',account_id=aid)
    bank,_=api_create_bank_account(client,headers,name='虚构T8利息银行')
    statement=_post(client,headers,'/api/bank/statement',{'bank_account_id':bank,
        'period_start':'2026-03-01','period_end':'2026-03-31','opening_balance':'0.00','closing_balance':'7.00',
        'basis_source_type':'system_query','basis_source_detail':'本地合成完整银行原件','basis_confirmed':True,
        'lines':[{'transaction_date':'2026-03-10','amount':'7.00','description':'银行利息结息'}]})
    rec=_post(client,headers,'/api/bank/reconcile',params={'period':'2026-03','bank_account_id':bank,'statement_id':statement['id']})
    read=client.get("/api/bank/reconciliation",headers=headers,params={"period":"2026-03","bank_account_id":bank,"statement_id":statement["id"]})
    assert read.status_code==200,read.text
    item,=read.json()["items"]
    assert item["fee_kind"] is None and item["fee_suggestion"]=="interest_income" and not read.json()["can_generate"]
    _post(client,headers,f"/api/bank/reconciliation/{rec['id']}/items/{item['id']}/confirm-fee",
          {"statement_line_id":item["statement_line_id"],"fee_kind":"interest_income","basis":"合成银行原件确认结息"})
    _post(client,headers,f"/api/bank/reconciliation/{rec['id']}/generate-entry")
    db.expire_all()
    item=db.query(ReconciliationItem).filter_by(reconciliation_id=rec['id'],action='generate_entry').one()
    tx=db.query(BankTransaction).filter_by(account_id=aid,source_type='bank_fee_entry',source_id=item.id).one()
    assert tx.amount_l1==Decimal('7') and tx.bank_account_id==bank and item.generated_move_id
    return headers,item,tx


def _read(client,headers,day):
    resp=client.get('/api/accounting/independent-reconciliation',headers=headers,params={'as_of':day})
    assert resp.status_code==200,resp.text
    data=resp.json()
    return data,data['sections']['funds_counterparties']['bank_book_evidence']


def test_generated_fee_raw_original_is_counted_once_for_true_flow_and_voucher(client,db,fresh_tables):
    headers,item,_tx=_real_fee(client,db)
    _,earlier=_read(client,headers,'2026-03-09')
    assert earlier['total']['expected']==earlier['total']['actual']=='0.00'
    assert earlier['fee_source_comparisons']==[]
    _,current=_read(client,headers,'2026-03-10')
    assert current['total']['expected']==current['total']['actual']=='7.00'
    assert current['total']['outcome']=='matched'
    row,=current['fee_source_comparisons']
    assert row['item_id']==item.id and row['expected']==row['transaction_actual']==row['voucher_actual']=='7.00'
    assert row['transaction_outcome']==row['voucher_outcome']=='matched'
    assert current['transaction_book']['transactions_total']=='7.00'


def test_equal_gl_raw_original_does_not_hide_wrong_legacy_actual_fee_bank_flow(client,db,fresh_tables):
    headers,item,tx=_real_fee(client,db)
    item_id=item.id
    # Provided test fixture imports an isolated historic copy before seals are
    # installed; no production update or original business database write.
    db.load_history((tx,{'amount_l1':Decimal('8.00')}))
    data,current=_read(client,headers,'2026-03-10')
    row,=current['fee_source_comparisons']
    assert row['item_id']==item_id and row['expected']==row['voucher_actual']=='7.00'
    assert row['transaction_actual']=='8.00' and row['transaction_outcome']=='difference'
    assert row['voucher_outcome']=='matched'
    assert current['total']['expected']==current['total']['actual']=='7.00'
    assert current['total']['outcome']=='uncovered'
    assert any(err['category']=='bank_fee_source' and err['key_suffix']=='transaction' and
               err['source_document']['id']==item_id and err['difference_amount']=='1.00' for err in data['items'])


def test_shared_fee_sources_prove_existing_original_without_new_writes(client, db, fresh_tables):
    from commands.bank_reconcile import ConfirmReconciliationFee, GenerateReconciliationEntry
    from database import SessionLocal
    from errors import BusinessError, ErrorCode
    from helpers import guarded_test_engine
    from test_support.command_session import signed_in
    from tests.integration.test_ledger_identity import _physical_snapshot

    headers, item, tx = _real_fee(client, db)
    aid = get_account_id()
    engine = guarded_test_engine(db)
    with SessionLocal() as session, signed_in(session, aid):
        assert session.get_bind() is engine
        before = _physical_snapshot(engine)
        actual_item = session.get(ReconciliationItem, item.id)
        request = ConfirmReconciliationFee(
            account_id=aid, operator=actual_item.fee_confirmed_by,
            reconciliation_id=item.reconciliation_id, item_id=item.id,
            statement_line_id=actual_item.source_ids[0], fee_kind=actual_item.fee_kind,
            basis=actual_item.fee_basis)
        rec, item_ref, original_line, replay = request.contract.validation[0].run(request, session)
        assert replay and rec.id == item.reconciliation_id and item_ref.id == item.id
        assert original_line.id == actual_item.source_ids[0] and original_line.amount_l1 == Decimal("7")

        generation = GenerateReconciliationEntry(
            account_id=aid, operator=actual_item.fee_confirmed_by, reconciliation_id=rec.id)
        actual_rec, pending, existing = generation.contract.validation[0].run(generation, session)
        assert actual_rec.id == rec.id and not pending
        assert existing == [{"item_id": item.id, "voucher_id": item.generated_move_id,
                             "bank_transaction_id": tx.id}]
        incorrect = ConfirmReconciliationFee(
            account_id=aid, operator=actual_item.fee_confirmed_by,
            reconciliation_id=rec.id, item_id=item.id,
            statement_line_id=original_line.id + 1, fee_kind=actual_item.fee_kind,
            basis=actual_item.fee_basis)
        with pytest.raises(BusinessError) as denied:
            incorrect.contract.validation[0].run(incorrect, session)
        assert denied.value.code is ErrorCode.VALIDATION_ERROR
        assert _physical_snapshot(engine) == before

    # The real registered HTTP path consumes the same exact original receipt.
    result = _post(client, headers, f"/api/bank/reconciliation/{item.reconciliation_id}/generate-entry")
    assert result["generated"] == 0 and result["entries"] == existing
