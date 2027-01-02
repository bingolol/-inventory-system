"""#223 下钻展开到单据与分类级：HTTP 层端到端断言（公开入口 /api/report-trace）。

点营业收入看到本季度收入来自哪几张发票（条目数与发票台账一致），
点管理费用看到房租/水电分类分组，营业成本行明确「凭证行/结转来源」。
"""
from datetime import datetime
from decimal import Decimal

from models import Invoice
from models_finance import Ledger
from tests.helpers import headers
from factories import api_create_customer, api_create_product, create_intake
from tests.unit.test_engine_period_close import post_manual_move
from account_codes import MAIN_BUSINESS_COST


def _report_anchor(report):
    return f"{report['report_type']}:{report['period_start']}:{report['period_end']}"


def _trace(client, anchor, statement, line, column):
    response = client.get('/api/report-trace', params={
        'anchor_key': anchor, 'statement': statement, 'line': line, 'column': column,
    }, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _trace_total(trace):
    return sum((Decimal(item['amount']) for item in trace['components']), Decimal('0'))


def _quarterly_report(client, date='2026-09-30'):
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'quarterly', 'date': date},
                        headers=headers()).json()
    return report, _report_anchor(report)


def _create_sales_invoice(client, *, customer_id, invoice_no, amount_with_tax, tax_amount,
                          items, issue_date='2026-09-10', tax_rate='0.01'):
    """销项发票自动生成销售单并过账（凭证来源 sale_order）。"""
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'out', 'invoice_type': 'special',
        'amount_with_tax': amount_with_tax, 'tax_amount': tax_amount,
        'tax_rate': tax_rate,
        'counterparty_name': '南山公司', 'seller_name': '虚构我方公司',
        'buyer_name': '南山有限公司',
        'issue_date': issue_date,
        "business_date": issue_date,
        'sale_order_action': 'auto_create',
        'partner_id': customer_id,
        'items': items,
    }
    response = client.post('/api/invoices/quick', json=payload, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _single_item(product_id, *, quantity=1, unit_price, tax_rate='0.01',
                 tax_amount=None, amount_with_tax=None):
    item = {'product_id': product_id, 'quantity': quantity,
            'unit_price': unit_price, 'tax_rate': tax_rate}
    if tax_amount is not None:
        item['tax_amount'] = tax_amount
    if amount_with_tax is not None:
        item['amount_with_tax'] = amount_with_tax
    return item


def _utility_expense_with_invoice(client):
    """资料收件走费用业务：一张水电进项票挂到费用单（related_order_type=expense）。"""
    intake_id = create_intake(client, '虚构水电费发票.pdf')
    draft = client.patch(f'/api/intakes/{intake_id}', json={

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': 'UTILITY-223', 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '供电局', 'seller_name': '供电局',
        'buyer_name': '虚构我方公司',
        'issue_date': '2026-09-05', 'tax_rate': '0.13',
        'amount_with_tax': '90.40', 'tax_amount': '10.40',
    }, headers=headers())
    assert draft.status_code == 200, draft.text
    base = f'/api/intakes/{intake_id}/business'
    facts = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'expense', 'purpose': 'expense', 'actual_date': '2026-09-05',
        'delivery_completed': True, 'amount_with_tax': '90.40', 'tax_amount': '10.40',
        'has_invoice': True, 'input_tax_deducted': False,
        'expense_category': '水电',
        'functional_category': '管理费用', 'settlement': 'unpaid',
    }}, headers=headers())
    assert facts.status_code == 200, facts.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview.get('last_error')
    executed = client.post(base + '/execute',
                           json={'preview_token': preview['preview_token']},
                           headers=headers()).json()
    assert executed['status'] == 'executed', executed.get('last_error')
    return executed['result']


def test_revenue_row_drills_down_to_one_component_per_invoice(client, db):
    """3 张销项票 → 收入行下钻 3 条发票条目，条目数与发票台账一致。"""
    # 无库存追踪的商品：销售只出收入凭证，不牵扯出库成本
    product_id, _ = api_create_product(client, headers(), name='虚构销售品',
                                       track_inventory=False)
    customer_id, _ = api_create_customer(client, headers(), name='南山公司')
    for index in range(3):
        _create_sales_invoice(
            client, customer_id=customer_id, invoice_no=f'INV-223-{index}',
            amount_with_tax=f'{101 + index}.00', tax_amount='1.00',
            items=[_single_item(product_id, unit_price=f'{100 + index}.00')],
            issue_date=f'2026-09-1{index}')
    report, anchor = _quarterly_report(client)
    trace = _trace(client, anchor, 'income_statement', 'IS-1', 'period_amount')
    assert Decimal(trace['amount']) == Decimal('303.00'), trace['amount']
    invoice_items = [item for item in trace['components']
                     if item['sources'][0]['source_type'] == 'invoice']
    assert len(invoice_items) == 3, trace['components']
    assert {item['sources'][0]['invoice_no'] for item in invoice_items} == {
        'INV-223-0', 'INV-223-1', 'INV-223-2'}
    for item in invoice_items:
        ref = item['sources'][0]
        assert ref['counterparty_role'] == 'buyer'
        # 销项票对方名称取买方抬头，客户主数据名单列
        assert ref['counterparty_name'] == '南山有限公司'
        assert ref['counterparty_master_name'] == '南山公司'
        assert ref['invoice_type'] == 'special'
        assert ref['issue_date'].startswith('2026-09-')
        assert ref['business_date']
        assert ref['is_red'] is False
        assert ref['tax_amount'] == '1.00'
        assert ref['item_count'] == 1
    # 每条发票来源查得回原表
    invoice_ids = {int(item['sources'][0]['source_id']) for item in invoice_items}
    assert len(invoice_ids) == 3
    assert db.query(Invoice).filter(Invoice.id.in_(invoice_ids)).count() == 3
    assert trace['coverage_status'] == 'complete'
    assert (_trace_total(trace)
            + Decimal(trace['unexplained_balance']) == Decimal(trace['amount']))


def test_multi_line_invoice_item_count_and_note_come_from_invoice_items(client):
    """多行票「等 N 项」来源是票面行数，首行明细独立字段。"""
    product_a, _ = api_create_product(client, headers(), name='虚构商品甲',
                                      track_inventory=False)
    product_b, _ = api_create_product(client, headers(), name='虚构商品乙',
                                      track_inventory=False)
    customer_id, _ = api_create_customer(client, headers(), name='南山公司')
    _create_sales_invoice(
        client, customer_id=customer_id, invoice_no='INV-MULTI', amount_with_tax='101.00', tax_amount='1.00',
        items=[
            _single_item(product_a, unit_price='60.00', tax_amount='0.60',
                         amount_with_tax='60.60'),
            _single_item(product_b, quantity=2, unit_price='20.00', tax_amount='0.40',
                         amount_with_tax='40.40'),
        ])
    report, anchor = _quarterly_report(client)
    trace = _trace(client, anchor, 'income_statement', 'IS-1', 'period_amount')
    invoice_items = [item for item in trace['components']
                     if item['sources'][0]['source_type'] == 'invoice']
    assert len(invoice_items) == 1
    ref = invoice_items[0]['sources'][0]
    assert ref['item_count'] == 2
    assert ref['first_item_name'] == '虚构商品甲'
    assert ref['first_item_quantity'] == '1'
    assert '等 2 项' in invoice_items[0]['note']
    assert invoice_items[0]['amount'] == '100.00'


def test_expense_row_groups_by_category_and_invoice_shows_seller(client):
    """管理费用行按分类分组：房租/水电各一组，进项票对方名称取卖方。"""
    rent = client.post('/api/expenses', json={
        "functional_category": '管理费用',
        'category': '房租', 'amount': '100.00', 'expense_date': '2026-09-01',
        'payment_method': 'private_advance', 'payment_status': 'unpaid',
        'advancer_name': '虚构垫付人', 'advance_date': '2026-09-01',
    }, headers=headers())
    assert rent.status_code == 200, rent.text
    result = _utility_expense_with_invoice(client)
    assert result['invoice_id'] and result['business_id']
    report, anchor = _quarterly_report(client)
    trace = _trace(client, anchor, 'income_statement', 'IS-14', 'period_amount')
    by_label = {item['label']: item for item in trace['components']}
    assert set(by_label) == {'房租', '水电'}, trace['components']
    assert Decimal(by_label['房租']['amount']) == Decimal('100.00')
    assert Decimal(by_label['水电']['amount']) == Decimal('90.40')
    refs = by_label['水电']['sources']
    invoice_ref = next(ref for ref in refs if ref['source_type'] == 'invoice')
    assert invoice_ref['counterparty_role'] == 'seller'
    # 进项票对方名称取卖方，不是买方（买方是我方）
    assert invoice_ref['counterparty_name'] == '供电局'
    assert invoice_ref['invoice_no'] == 'UTILITY-223'
    assert invoice_ref['issue_date'] == '2026-09-05'
    assert invoice_ref['amount_without_tax'] == '80.00'
    assert invoice_ref['tax_amount'] == '10.40'
    # 组间不得重复计入：组成项合计 + 未解释差额 = 行金额
    assert (_trace_total(trace)
            + Decimal(trace['unexplained_balance']) == Decimal(trace['amount']))


def test_cost_row_note_keeps_voucher_carried_forward_source(client, db):
    """营业成本行明确「凭证行/结转来源」，不假装已拆出材料与人工构成。"""
    ledger = db.query(Ledger).first()
    post_manual_move(db, ledger.id, [(MAIN_BUSINESS_COST, Decimal('3000.00'), Decimal('0'))],
                     datetime(2026, 9, 15))
    report, anchor = _quarterly_report(client)
    trace = _trace(client, anchor, 'income_statement', 'IS-2', 'period_amount')
    assert trace['components'], trace
    assert {item['account_code'] for item in trace['components']} == {MAIN_BUSINESS_COST}
    for item in trace['components']:
        assert '凭证行/结转来源' in item['note'], item
        assert '材料与人工' in item['note'], item
    assert (_trace_total(trace)
            + Decimal(trace['unexplained_balance']) == Decimal(trace['amount']))
