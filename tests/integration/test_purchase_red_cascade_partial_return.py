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

from factories import api_create_product, api_create_supplier
from helpers import get_account_id
from models import Account, Invoice, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_voucher_taxpayer_identity import (
    _create_intake, _run_intake_business)


def _purchase_with_certified_special(client, db, product_id, *,
                                     invoice_date="2026-06-15", quantity=3,
                                     unit_price="100.00", tax_rate="0.13",
                                     deductible=True):
    """经收件确认建立专票采购：专票进项抵扣以认证为前提（GT-D06）。

    unit_price 为不含税单价；收件事实的明细单价是含税口径，这里换算后提交。
    """
    net_unit = Decimal(unit_price)
    rate = Decimal(tax_rate)
    gross_unit = (net_unit * (1 + rate)).quantize(Decimal("0.01"))
    line_tax = (gross_unit - net_unit).quantize(Decimal("0.01"))
    supplier_name = f"虚构供应商-{uuid.uuid4().hex[:6]}"
    supplier_id, _ = api_create_supplier(client, _headers(), name=supplier_name)
    intake_id = _create_intake(
        client, direction="in", invoice_type="special", counterparty=supplier_name,
        issue_date=invoice_date,
        amount_with_tax=str((gross_unit * quantity).quantize(Decimal("0.01"))),
        tax_amount=str((line_tax * quantity).quantize(Decimal("0.01"))),
        tax_rate=tax_rate)
    facts = {
        "business_kind": "purchase", "purpose": "resale",
        "actual_date": invoice_date, "delivery_completed": True,
        "partner_id": supplier_id,
        "amount_with_tax": str((gross_unit * quantity).quantize(Decimal("0.01"))),
        "tax_amount": str((line_tax * quantity).quantize(Decimal("0.01"))),
        "input_tax_deducted": deductible,
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": str(gross_unit), "tax_rate": tax_rate}],
        "settlement": "unpaid",
    }
    if deductible:
        facts["input_tax_deduction_date"] = invoice_date
    result = _run_intake_business(client, intake_id, facts)
    db.expire_all()
    return db.get(Invoice, result["invoice_id"]), result["business_id"]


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
    red = db.get(Invoice, red_id)
    # 原进项专票已认证（GT-D06 后专票须认证才抵扣），红票进入人工核对状态；
    # 本用例验证的是核对通过后的级联凭证，这里模拟人工复核结论。
    red.review_status_l1 = 'confirmed'
    red.review_reason_l1 = ''
    db.commit()
    db.expire_all()
    return db.get(Invoice, red_id)


def _reverse(client, original_id, red_id):
    return client.post(
        f'/api/invoices/{original_id}/reverse',
        json={'red_invoice_id': red_id, 'reason': '剩余部分红冲'},
        headers=_headers())


def _red_purchase_return_move(db, red_id):
    return db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice',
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
    blue, order_id = _purchase_with_certified_special(client, db, product_id)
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
    # 凭证日期跟 booked_date_l1（记账日=红票自身开票日 6-20），不跟原票开票日 6-15
    assert move.date_l1 == date(2026, 6, 20)

    reversal = db.query(StockMove).filter(
        StockMove.source_type == 'purchase_order_reversal',
        StockMove.source_id == red.id,
        StockMove.product_id == product_id).one()
    assert Decimal(str(reversal.quantity_l1)) == Decimal('-2')
    assert Decimal(str(reversal.total_cost_l2)) == Decimal('200.00')
    db.expire_all()
    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 6, 20)
    assert db.get(Invoice, blue.id).is_reversed is False


def test_no_line_red_voucher_date_follows_booked_period_across_months(client, db):
    """跨月回归：红票开票日与原票开票日不同月时，采购无行红票部分退货分支的凭证
    按记账期间（booked_date_l1=红票开票日）落账，不落原票期间——与销售分支
    及 _red_cascade 有行采购分支同一口径。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _purchase_with_certified_special(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date='2026-06-18', quantity=1)
    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('200.00'), tax=Decimal('26.00'), gross=Decimal('226.00'),
        issue_date='2026-07-02')

    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 7, 2)
    move = _red_purchase_return_move(db, red.id)
    assert move.date_l1 == date(2026, 7, 2), (
        f"凭证必须落记账期间 2026-07-02，而不是原票开票日 {move.date_l1}")


def test_identity_switch_general_to_small_red_transfer_follows_purchase_segment(client, db):
    """双身份：采购在一般段、退货与红冲在小规模段——进项转出仍按原采购段计算。"""
    _switch_to_general(client)
    _switch_back_to_small(client, '2026-06-16')
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _purchase_with_certified_special(client, db, product_id)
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
    blue, order_id = _purchase_with_certified_special(
        client, db, product_id, tax_rate='0.00', unit_price='113.00', quantity=3,
        deductible=False)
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


def test_purchase_return_and_red_same_id_are_independent(client, db):
    from types import SimpleNamespace
    from models import PurchaseReturn, ReturnAllocation
    from reports.engine import _biz_facts_index

    _switch_to_general(client)
    pid, _ = api_create_product(client, _headers())
    blue, order_id = _purchase_with_certified_special(client, db, pid, quantity=4)
    for day in ("2026-06-17", "2026-06-18"):
        _partial_return(client, order_id, pid, return_date=day, quantity=1)
    red = _no_line_red_correction(
        client, db, blue, net=Decimal("200"), tax=Decimal("26"), gross=Decimal("226"))
    doc = db.query(PurchaseReturn).filter_by(original_order_id=order_id).order_by(
        PurchaseReturn.id.desc()).first()
    assert doc.id == red.id
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert doc.total_with_tax_l1 == Decimal("113")
    assert doc.status == "posted"
    assert doc.supplier_id and doc.reason
    physical = db.get(AccountMove, doc.move_id)
    correction = _red_purchase_return_move(db, red.id)
    assert physical.source_type == "purchase_return" and physical.source_id == doc.id
    assert physical.amount_total_l2 == Decimal("113")
    assert correction.amount_total_l2 == Decimal("226")
    allocations = db.query(ReturnAllocation).filter_by(order_id=order_id, return_id=doc.id).all()
    assert sorted((a.return_type, a.current_cost) for a in allocations) == [
        ("invoice", Decimal("200")), ("purchase_return", Decimal("100"))]
    reversals = db.query(StockMove).filter_by(source_type="purchase_order_reversal",
                                             source_id=doc.id).all()
    assert sorted((m.cause_source_type, m.cause_source_id, m.quantity_l1) for m in reversals) == [
        ("invoice", red.id, -2), ("purchase_return", doc.id, -1)]
    facts = _biz_facts_index(SimpleNamespace(session=db, account_id=get_account_id()), {
        m.id: {"source_model": m.source_type, "source_id": m.source_id, "move_id": m.id}
        for m in (physical, correction)})
    assert facts[("purchase_return", doc.id)]["biz_doc_no"] == doc.return_no
    assert facts[("invoice", red.id)]["biz_doc_no"] == red.invoice_no
    from services.report_trace import attach_display_refs
    refs = [{"source_type": "purchase_return", "source_id": doc.id}]
    attach_display_refs(db, get_account_id(), refs)
    assert refs[0]["display_ref"] == doc.return_no
    other = _biz_facts_index(SimpleNamespace(session=db, account_id=get_account_id()), {
        correction.id: {"source_model": "purchase_return", "source_id": doc.id,
                        "move_id": correction.id}})
    assert ("purchase_return", doc.id) not in other
