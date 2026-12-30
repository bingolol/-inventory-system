"""Synthetic actual HTTP; return accounting must invert the evidenced source accounts."""
import json
from decimal import Decimal
import pytest
from factories import api_create_product, api_create_supplier
from helpers import make_headers, get_account_id
from models import PurchaseOrder, Inventory, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn

H = make_headers("user", account_id=1)

def amounts(db, move):
    return {code:(debit-credit) for code,debit,credit in db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id==LedgerAccount.id
    ).filter(AccountMoveLine.move_id==move.id).all()}

@pytest.mark.parametrize("purpose,payment_method,stock_code,debt_code",[
    ("materials","company","1403","2202"),
    ("resale","private_advance","1405","2241"),
    ("resale","company","1405","2202"),
])
def test_return_uses_actual_original_purchase_accounts(client,db,purpose,payment_method,stock_code,debt_code):
    supplier,_=api_create_supplier(client,H)
    product,_=api_create_product(client,H)
    original=client.post("/api/purchases/no-invoice",headers=H,json={
        "supplier_id":supplier,"business_date":"2026-06-01","payment_method":payment_method,
        "payment_status":"unpaid","purpose":purpose,"items":[{"product_id":product,"quantity":4,"unit_price":"25.00"}],
        "idempotency_key":"T6-RETURN-SOURCE-"+purpose+"-"+payment_method,
    })
    assert original.status_code==200, original.text
    oid=original.json()["data"]["purchase_id"]
    db.expire_all()
    move=db.query(AccountMove).filter_by(source_type="purchase_order",source_id=oid,state="posted",is_reversal=False).one()
    source_codes=amounts(db,move)
    assert source_codes=={stock_code:Decimal("100.00"),debt_code:Decimal("-100.00")}
    returned=client.post(f"/api/purchases/{oid}/return",headers=H,json={
        "return_date":"2026-06-02","reason":"合成原件部分退货","items":[{"product_id":product,"quantity":1}],
    })
    db.expire_all()
    docs=db.query(PurchaseReturn).filter_by(original_order_id=oid).all()
    inv=db.query(Inventory).filter_by(account_id=get_account_id(),product_id=product).one()
    actual=None
    if len(docs)==1:
        actual=amounts(db,db.get(AccountMove,docs[0].move_id))
    row={"purpose":purpose,"method":payment_method,"original_id":oid,"original":source_codes,"return_status":returned.status_code,
         "return_response":returned.json(),"return_accounts":actual,"stock_quantity":inv.quantity_l4,"stock_value":inv.total_value_l4,
         "return_ids":[x.id for x in docs], "order_status":db.get(PurchaseOrder,oid).status,
         "stock_moves":[{"source_type":x.source_type,"source_id":x.source_id,"quantity":x.quantity_l1,"cost":x.total_cost_l2}
                        for x in db.query(StockMove).filter_by(product_id=product)]}
    print("T6_RETURN_SOURCE_JSON="+json.dumps(row,default=str,ensure_ascii=False))
    assert returned.status_code==200, returned.text
    assert len(docs)==1 and inv.quantity_l4==3 and inv.total_value_l4==Decimal("75.00")
    assert actual=={stock_code:Decimal("-25.00"),debt_code:Decimal("25.00")}
