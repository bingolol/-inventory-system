"""往来账龄和核销预演：真实HTTP入口及隔离历史副本的归属、状态和截止日。"""
from datetime import date
import logging
from decimal import Decimal
import pytest
from factories import api_create_customer, api_create_supplier, api_create_product, api_create_bank_account
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers, field
from models import Account, Invoice, Receipt, BankTransaction, SaleOrder, PurchaseOrder, OperationLog, AuditLog
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, Ledger

logger = logging.getLogger(__name__)

@pytest.fixture
def books(client, db, fresh_tables):
    result = []
    for name in ("合成复核甲账", "合成复核乙账"):
        created = client.post('/api/accounts', headers=make_headers(account_id=get_account_id()), json={
            'name': name, 'code': name, 'type': 'company', 'taxpayer_type': 'small_scale',
            'urban_tax_rate_tier': 'county', 'initial_effective_date': '2026-01-01',
        })
        assert created.status_code == 200, created.text
        info = created.json()
        account = db.get(Account, info['id'])
        ledger = get_existing_ledger_id(db, account.id)
        assert info['ledger_uid'] == account.ledger_uid == db.get(Ledger, ledger).account_uid
        assert account.gl_ownership_verified
        result.append((account.id, ledger, name))
        db.rollback()
    assert result[0][0] != result[1][0] and result[0][1] != result[1][1]
    visible = client.get('/api/accounts', headers=make_headers(account_id=result[0][0]))
    assert {b[0] for b in result} <= {item['id'] for item in visible.json()}
    return result


def sale_or_purchase(client, db, book, kind, amount, when, suffix, *, partner=None):
    aid, ledger, book_name = book
    hdr = make_headers(account_id=aid)
    creator = api_create_customer if kind == 'customer' else api_create_supplier
    if partner is None:
        partner, _ = creator(client, hdr, name='合成往来同名' + kind)
    partner_path = 'customers' if kind == 'customer' else 'suppliers'
    own = client.get(f'/api/{partner_path}/{partner}', headers=hdr)
    assert own.status_code == 200, own.text
    partner_name = own.json()['name']
    product, _ = api_create_product(client, hdr, name='合成复核服务'+suffix, track_inventory=False)
    out = kind == 'customer'
    net = Decimal(amount); tax = net * Decimal('.01'); gross = net + tax
    request = {
        'invoice_no': f'REVIEW77-{aid}-{kind}-{suffix}', 'direction': 'out' if out else 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': str(gross), 'tax_amount': str(tax), 'tax_rate': '.01',
        'counterparty_name': partner_name, 'partner_id': partner,
        'seller_name': book_name if out else partner_name, 'buyer_name': partner_name if out else book_name,
        'issue_date': when, 'business_date': when, 'certification_status': 'n_a', 'is_red_invoice': False,
        'items': [{'product_id': product, 'quantity': 1, 'unit_price': str(net), 'tax_rate': '.01'}],
    }
    request.update({'sale_order_action': 'auto_create'} if out else {
        'purchase_order_action': 'auto_create', 'payment_method': 'company', 'purpose': 'resale'})
    accepted = client.post('/api/invoices/quick', headers=hdr, json=request)
    assert accepted.status_code == 200, accepted.text
    ident = field(accepted.json(), 'data', 'related_order_id')
    if ident is None and out:
        ident = field(accepted.json(), 'sale_order_id')
    order = db.get(SaleOrder if out else PurchaseOrder, ident)
    assert order.account_id == aid and order.total_price_l1 == gross
    assert (order.customer_id if out else order.supplier_id) == partner
    invoice = db.get(Invoice, order.source_invoice_id)
    assert invoice.account_id == aid and invoice.related_order_id == ident
    move = db.query(AccountMove).filter_by(ledger_id=ledger, source_type='sale_order' if out else 'purchase_order',
                                          source_id=ident, state='posted', is_reversal=False).one()
    line = db.query(AccountMoveLine).join(LedgerAccount).filter(AccountMoveLine.move_id == move.id,
            LedgerAccount.ledger_id == ledger, LedgerAccount.code == ('1122' if out else '2202')).one()
    assert move.date_l1 == date.fromisoformat(when)
    assert line.partner_type == kind and line.partner_id == partner
    assert (line.debit_l2 if out else line.credit_l2) == gross
    result = (partner, ident, move.id, line.id, gross)
    db.rollback()
    return result


def read(client, book, kind, partner, as_of):
    return client.get(f'/api/finance/receivable/partner/{partner}', headers=make_headers(account_id=book[0]),
                      params={'partner_type': kind, 'as_of_date': as_of})


def amount(response, kind, expected):
    assert response.status_code == 200, response.text
    b = response.json()
    assert Decimal(str(b['balance'])) == (expected if kind == 'customer' else -expected), b
    assert sum(Decimal(str(x)) for x in b['aging'].values()) == expected, b


def rows(db):
    db.expire_all()
    result = {t.__tablename__: db.execute(t.__table__.select().order_by(t.id)).all()
              for t in (Invoice, SaleOrder, PurchaseOrder, Receipt, BankTransaction, AccountMove,
                        AccountMoveLine, AccountPartialReconcile, OperationLog, AuditLog)}
    db.rollback()
    return result


def actual_receipt(client, db, book, sale, amount_value, day, key):
    hdr = make_headers(account_id=book[0]); bank, _ = api_create_bank_account(client, hdr)
    made = client.post('/api/receipts', headers=hdr, json={
        'sale_order_id': sale, 'receipt_method': 'company', 'bank_account_id': bank,
        'receipt_date': day, 'amount': amount_value, 'idempotency_key': key,
    })
    assert made.status_code == 200, made.text
    ident = field(made.json(), 'entity_id'); receipt = db.get(Receipt, ident)
    flow = db.get(BankTransaction, receipt.bank_transaction_id)
    assert receipt.account_id == flow.account_id == book[0] and receipt.settled_entity_id == sale
    assert receipt.amount_l1 == flow.amount_l1 == Decimal(amount_value)
    assert receipt.receipt_date_l1.date() == flow.transaction_date_l1.date() == date.fromisoformat(day)
    move = db.query(AccountMove).filter_by(ledger_id=book[1], source_type='receipt', source_id=ident,
        is_reversal=False, state='posted').one()
    line = db.query(AccountMoveLine).join(LedgerAccount).filter(AccountMoveLine.move_id == move.id,
                                                             LedgerAccount.code == '1122').one()
    pair = db.query(AccountPartialReconcile).filter_by(ledger_id=book[1], credit_move_id=line.id).one()
    assert pair.amount_l2 == Decimal(amount_value) and move.date_l1 == date.fromisoformat(day)
    result = ident, move.id, line.id, pair.id
    db.rollback(); return result


@pytest.mark.parametrize('kind', ['customer','supplier'])
def test_selected_book_not_read_foreign_partner(client, db, books, kind):
    a,b=books
    ap,*_,av=sale_or_purchase(client,db,a,kind,'100','2026-06-15','a')
    bp,*_,bv=sale_or_purchase(client,db,b,kind,'300','2026-06-20','b')
    before=rows(db); assert ap!=bp
    amount(read(client,a,kind,ap,'2026-06-30'),kind,av)
    amount(read(client,b,kind,bp,'2026-06-30'),kind,bv)
    wrong=read(client,a,kind,bp,'2026-06-30')
    missing=read(client,a,kind,max(ap,bp)+1000,'2026-06-30')
    logger.info('OWN %s %s WRONG %s %s MISSING %s %s', av, bv, wrong.status_code, wrong.text, missing.status_code, missing.text)
    assert rows(db)==before
    assert wrong.status_code==missing.status_code==404,(wrong.text,missing.text)
    assert wrong.json()['error']['code']==missing.json()['error']['code']


@pytest.mark.parametrize('kind',['customer','supplier'])
def test_aging_posted_only_not_draft(client,db,books,kind):
    a,_=books
    partner,_,posted_move,_,av=sale_or_purchase(client,db,a,kind,'100','2026-06-15','p')
    _,_,draft_move,_,bv=sale_or_purchase(client,db,a,kind,'200','2026-06-20','d',partner=partner)
    amount(read(client,a,kind,partner,'2026-06-30'),kind,av+bv)
    db.load_history((db.get(AccountMove,draft_move),{'state':'draft','posted_at':None}))
    assert db.get(AccountMove,posted_move).state=='posted' and db.get(AccountMove,draft_move).state=='draft'
    before=rows(db); amount(read(client,a,kind,partner,'2026-06-19'),kind,av)
    after=read(client,a,kind,partner,'2026-06-30')
    logger.info('POSTED %s DRAFT %s RESULT %s %s', av, bv, after.status_code, after.text)
    assert rows(db)==before
    amount(after,kind,av)


def test_foreign_relation_does_not_distort_selected_book_at_cutoff(client,db,books):
    a,b=books
    partner,_,_,a_line,av=sale_or_purchase(client,db,a,'customer','100','2026-06-15','a')
    _,b_order,_,b_line,_=sale_or_purchase(client,db,b,'customer','300','2026-06-20','b')
    *_,pair_id=actual_receipt(client,db,b,b_order,'100.00','2026-06-25','review-cross-pair')
    pair=db.get(AccountPartialReconcile,pair_id)
    assert pair.debit_move_id==b_line and pair.ledger_id==b[1]
    db.load_history((pair,{'debit_move_id':a_line}))
    before=rows(db)
    amount(read(client,a,'customer',partner,'2026-06-24'),'customer',av)
    after=read(client,a,'customer',partner,'2026-06-30')
    logger.info('OLD RELATION %s %s', after.status_code, after.text)
    assert rows(db)==before; amount(after,'customer',av)


def _unreconciled(client,db,book):
    partner,order,_,debit_id,gross=sale_or_purchase(client,db,book,'customer','100','2026-06-15','p')
    receipt,receipt_move,credit_id,pair_id=actual_receipt(client,db,book,order,'101.00','2026-06-20','review-historical')
    pair=db.get(AccountPartialReconcile,pair_id); debit=db.get(AccountMoveLine,debit_id); credit=db.get(AccountMoveLine,credit_id)
    assert pair.debit_move_id==debit_id and pair.credit_move_id==credit_id
    assert debit.debit_l2==credit.credit_l2==pair.amount_l2==gross
    db.load_history((pair,None),(debit,{'amount_residual_l2':gross,'reconciled':False}),
                     (credit,{'amount_residual_l2':gross,'reconciled':False}))
    return receipt,receipt_move,order,gross


def _plan(client,book,day):
    resp=client.get('/api/finance/receivable-reconciliation/plan',headers=make_headers(account_id=book[0]),params={'as_of':day})
    assert resp.status_code==200,resp.text
    return resp.json()


def test_draft_receipt_does_not_become_proposed_reconciliation(client,db,books):
    a,_=books; rec,move,order,gross=_unreconciled(client,db,a)
    first=_plan(client,a,'2026-06-30'); wanted=next(r for r in first['receipts'] if r['receipt_id']==rec)
    assert Decimal(str(wanted['allocations'][0]['amount']))==gross
    assert not any(r['receipt_id']==rec for r in _plan(client,a,'2026-06-19')['receipts'])
    db.load_history((db.get(AccountMove,move),{'state':'draft','posted_at':None}))
    before=rows(db); actual=_plan(client,a,'2026-06-30'); found=[r for r in actual['receipts'] if r['receipt_id']==rec]
    logger.info('DRAFT PLAN %s', found)
    assert rows(db)==before
    assert not found, found

@pytest.mark.parametrize("kind", ["customer", "supplier"])
def test_existing_empty_partner_has_legitimate_zero(client, db, books, kind):
    a, b = books
    creator = api_create_customer if kind == "customer" else api_create_supplier
    ident, _ = creator(client, make_headers(account_id=a[0]), name="合成零余额往来")
    sale_or_purchase(client, db, b, kind, "300", "2026-06-20", "elsewhere")
    before = rows(db)
    amount(read(client, a, kind, ident, "2026-06-30"), kind, Decimal("0"))
    assert rows(db) == before


def test_current_book_bad_relation_requires_review_at_effective_date(client, db, books):
    a, _ = books
    partner, _, _, a_line, av = sale_or_purchase(client, db, a, "customer", "100", "2026-06-15", "a")
    other, _ = api_create_customer(client, make_headers(account_id=a[0]), name="合成另一个往来方")
    _, order, _, b_line, _ = sale_or_purchase(client, db, a, "customer", "300", "2026-06-20", "b", partner=other)
    assert partner != other
    *_, pair_id = actual_receipt(client, db, a, order, "100.00", "2026-06-25", "review-current-bad")
    pair = db.get(AccountPartialReconcile, pair_id)
    assert pair.ledger_id == a[1] and pair.debit_move_id == b_line
    db.load_history((pair, {"debit_move_id": a_line}))
    before = rows(db)
    # 同账真实但现时尚未生效的坏关联，并不改变更早截止日。
    amount(read(client, a, "customer", partner, "2026-06-24"), "customer", av)
    broken = read(client, a, "customer", partner, "2026-06-30")
    assert broken.status_code == 409, broken.text
    assert broken.json()["error"]["code"] == "DATA_INTEGRITY_ERROR", broken.text
    assert rows(db) == before
