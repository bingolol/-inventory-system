"""#87 无行红字采购票 + 事先部分退货的级联凭证契约回归。

采购侧无行红冲级联（commands/orders/_cascade.py 的部分退货分支）此前传
cost_return/taxpayer_type，而凭证构建（engine_journal._build_purchase_return）
要求 inventory_cost_return/enable_vat_deduction，缺字段即 FIELD_REQUIRED 整笔回滚。

修复口径（与 _purchase.return_purchase_order / _red_cascade 同一套取数）：
- inventory_cost_return = ReturnAllocation.current_cost（实际库存流水成本真相源）
- tax_return = 行税额累计分摊（按采购段身份与票种决定是否转出）
- enable_vat_deduction = FinanceEngine.input_vat_deductible（按原采购日期身份段解析）
- total_with_tax = cost + tax 恒等式正算（utils.price.with_tax_from）

双身份口径：退货/红冲落在身份切换前后不同段时，税态跟原采购段走，
不读账本当前类型（Account.taxpayer_type_l3）。
"""
import uuid
from datetime import date
from decimal import Decimal

from factories import api_create_product
from helpers import get_account_id
from models import Account, Invoice, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _quick_purchase_single_line(client, db, product_id, *,
                                invoice_date="2026-06-15", quantity=3,
                                unit_price="100.00", tax_rate="0.13",
                                invoice_type="special"):
    net = (Decimal(unit_price) * quantity).quantize(Decimal("0.01"))
    tax = (net * Decimal(tax_rate)).quantize(Decimal("0.01"))
    invoice_no = f"P87-BLUE-{uuid.uuid4().hex[:10].upper()}"
    response = client.post('/api/invoices/quick', headers=_headers(), json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'in', 'invoice_type': invoice_type,
        'amount_with_tax': str(net + tax), 'tax_rate': None, 'tax_amount': str(tax),
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': invoice_date,
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': product_id, 'quantity': quantity,
                   'unit_price': unit_price, 'tax_rate': tax_rate,
                   'tax_amount': str(tax), 'amount_with_tax': str(net + tax)}],
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    return invoice, invoice.related_order_id


def _partial_return(client, order_id, product_id, *, return_date, quantity):
    response = client.post(f'/api/purchases/{order_id}/return', headers=_headers(), json={
        'return_date': return_date, 'reason': '部分退货（#87 前置）',
        'items': [{'product_id': product_id, 'quantity': quantity}]})
    assert response.status_code == 200, response.text


def _no_line_red_correction(client, db, original, *, net, tax, gross,
                            issue_date="2026-06-20"):
    """无行红字更正票：走 /api/invoices（quick 入口强制至少 1 行明细）。"""
    invoice_no = f"P87-RED-{uuid.uuid4().hex[:10].upper()}"
    response = client.post('/api/invoices', headers=_headers(), json={
        "certification_status": 'n_a',
        'invoice_no': invoice_no,
        'direction': original.direction, 'invoice_type': original.invoice_type,
        'amount_without_tax': str(-net), 'tax_amount': str(-tax),
        'amount_with_tax': str(-gross), 'tax_rate': None,
        'counterparty_name': original.counterparty_name,
        'issue_date': issue_date,
        'is_red_invoice': True,
        'related_original_invoice_id': original.id,
        'change_type': 'correction',
    })
    assert response.status_code == 200, response.text
    red_id = response.json()['data']['id']
    db.expire_all()
    return db.get(Invoice, red_id)


def _reverse(client, original_id, red_id):
    return client.post(
        f'/api/invoices/{original_id}/reverse',
        json={'red_invoice_id': red_id, 'reason': '剩余部分红冲'},
        headers=_headers())


def _red_purchase_return_move(db, red_id):
    return db.query(AccountMove).filter(
        AccountMove.source_type == 'purchase_return',
        AccountMove.source_id == red_id).one()


def _move_amounts(db, move):
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id).all()
    return {code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows}


def _switch_back_to_small(client, effective_date):
    account_id = get_account_id()
    response = client.put(f'/api/accounts/{account_id}', headers=_headers(), json={
        'name': '虚构切换账本', 'taxpayer_type': 'small_scale',
        'effective_date': effective_date, 'basis': '税务事项通知书'})
    assert response.status_code == 200, response.text


def test_no_line_red_after_partial_purchase_return_posts_contract_journal(client, db):
    """#87 复现主用例：部分退货后无行红字票冲红剩余，凭证必须按构建侧契约落账。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _quick_purchase_single_line(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date='2026-06-18', quantity=1)
    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('200.00'), tax=Decimal('26.00'), gross=Decimal('226.00'))
    assert red.review_status_l1 == 'confirmed'

    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    move = _red_purchase_return_move(db, red.id)
    amounts = _move_amounts(db, move)
    # 冲减应付按含税剩余 226；库存贷实际成本 200；进项税转出 26（一般纳税人专票段）
    assert amounts['2202'] == (Decimal('226.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('200.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('26.00'))
    assert move.amount_total_l2 == Decimal('226.00')
    # 凭证日期跟 booked_date_l1（记账日=原票日期 6-15），不跟红票开票日 6-20（M6 口径）
    assert move.date_l1 == date(2026, 6, 15)

    reversal = db.query(StockMove).filter(
        StockMove.source_type == 'purchase_order_reversal',
        StockMove.source_id == red.id,
        StockMove.product_id == product_id).one()
    assert Decimal(str(reversal.quantity_l1)) == Decimal('-2')
    assert Decimal(str(reversal.total_cost_l2)) == Decimal('200.00')
    db.expire_all()
    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 6, 15)
    assert db.get(Invoice, blue.id).is_reversed is False


def test_no_line_red_voucher_date_follows_booked_period_across_months(client, db):
    """M6 回归：开票日与记账日跨月时，采购无行红票部分退货分支的凭证
    按记账期间（booked_date_l1）落账，不落开票期间——与销售分支（#181）
    及 _red_cascade 有行采购分支同一口径。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _quick_purchase_single_line(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date='2026-06-18', quantity=1)
    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('200.00'), tax=Decimal('26.00'), gross=Decimal('226.00'),
        issue_date='2026-07-02')

    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 6, 15)
    move = _red_purchase_return_move(db, red.id)
    assert move.date_l1 == date(2026, 6, 15), (
        f"凭证必须落记账期间 2026-06-15，而不是开票日 {move.date_l1}")


def test_identity_switch_general_to_small_red_transfer_follows_purchase_segment(client, db):
    """双身份：采购在一般段、退货与红冲在小规模段——进项转出仍按原采购段计算。"""
    _switch_to_general(client)
    _switch_back_to_small(client, '2026-06-16')
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _quick_purchase_single_line(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date='2026-06-18', quantity=1)
    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('200.00'), tax=Decimal('26.00'), gross=Decimal('226.00'))

    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    account = db.get(Account, get_account_id())
    assert account.taxpayer_type_l3 == 'small_scale', \
        "前置条件：冲红时账本当前身份已是小规模（凭证却必须按原一般段转出）"
    amounts = _move_amounts(db, _red_purchase_return_move(db, red.id))
    assert amounts['2202'] == (Decimal('226.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('200.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('26.00'))


def test_identity_switch_small_to_general_red_has_no_input_tax_transfer(client, db):
    """双身份：采购在小规模段（税已进成本）、红冲在一般段——不得虚开进项转出。"""
    account_id = get_account_id()
    switched = client.put(f'/api/accounts/{account_id}', headers=_headers(), json={
        'name': '虚构切换账本', 'taxpayer_type': 'general',
        'effective_date': '2026-06-16', 'basis': '税务事项通知书'})
    assert switched.status_code == 200, switched.text
    product_id, _ = api_create_product(client, _headers())
    # 6/15 小规模段采购：价税合计 339 全额进 1405，无 222102 借方
    blue, order_id = _quick_purchase_single_line(
        client, db, product_id, tax_rate='0.00', unit_price='113.00', quantity=3)
    _partial_return(client, order_id, product_id, return_date='2026-06-18', quantity=1)
    red = _no_line_red_correction(
        client, db, blue, net=Decimal('226.00'), tax=Decimal('0.00'),
        gross=Decimal('226.00'))

    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    amounts = _move_amounts(db, _red_purchase_return_move(db, red.id))
    assert amounts['2202'] == (Decimal('226.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('226.00'))
    assert '222102' not in amounts, "原段不可抵扣，红冲不得转出进项税额"
