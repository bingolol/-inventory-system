"""#212 版本固化落整条来源链：只走公开报表入口断言。

创建版本 → 版本下钻取回行级来源链 → 每条链接按类型查得回原表记录；
浏览式下钻（实时锚点与版本两种入口）不新增链接行；同一属期再存一版，
上一版的链仍在。
"""
from helpers import get_account_id
from models import (BankTransaction, CashFlowTransaction, Invoice, OpeningBalance,
                    PersonalAdvance, Product)
from models_finance import AccountMove
from models_reporting import ReportSourceLink
from tests.factories import create_version, headers
from tests.integration.test_report_drilldown_223 import (
    _create_sales_invoice, _single_item)
from factories import api_create_customer, api_create_product

# 单据族来源类型 → 原表：链接断言按这张表回查，不断言字符串非空
_SOURCE_MODELS = {
    'invoice': Invoice,
    'account_move': AccountMove,
    'bank_entry': BankTransaction,
    'cash_flow': CashFlowTransaction,
    'opening_balance': OpeningBalance,
    'personal_advance': PersonalAdvance,
    'product': Product,
}


def _row_links(db):
    return db.query(ReportSourceLink).filter(
        ReportSourceLink.account_id == get_account_id(),
        ReportSourceLink.target_type == 'report_line',
    ).all()


def _add_two_sales_invoices(client):
    product_id, _ = api_create_product(client, headers(), name='虚构链上商品',
                                       track_inventory=False)
    customer_id, _ = api_create_customer(client, headers(), name='南山公司')
    for index in range(2):
        _create_sales_invoice(
            client, customer_id=customer_id, invoice_no=f'INV-212-{index}',
            amount_with_tax=f'{101 + index}.00', tax_amount='1.00',
            items=[_single_item(product_id, unit_price=f'{100 + index}.00')],
            issue_date=f'2026-09-1{index}')


def test_saving_a_version_persists_a_resolvable_source_chain(client, db):
    _add_two_sales_invoices(client)
    version = create_version(client)

    response = client.get(f"/api/report-versions/{version['id']}/trace",
                          params={'statement': 'income_statement', 'line': 'IS-1'},
                          headers=headers())
    assert response.status_code == 200, response.text
    links = response.json()['source_links']
    assert links, '版本固化后收入行要能从下钻取回整条来源链'

    invoice_ids = set()
    for link in links:
        model = _SOURCE_MODELS.get(link['source_type'])
        assert model is not None, f'来源链写了词汇表外的类型：{link}'
        assert db.get(model, int(link['source_id'])) is not None, f'来源查不回原表：{link}'
        assert link['role'] == 'amount'
        if link['source_type'] == 'invoice':
            invoice_ids.add(int(link['source_id']))
    assert len(invoice_ids) == 2, links


def test_browsing_a_row_trace_persists_no_links(client, db):
    _add_two_sales_invoices(client)
    version = create_version(client)
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'quarterly', 'date': '2026-09-30'},
                        headers=headers()).json()
    anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"
    persisted = len(_row_links(db))
    assert persisted > 0, '固化本身应当已经写过链，否则这条断言没有内容'

    for params in ({'statement': 'income_statement', 'line': 'IS-1'},
                   {'statement': 'balance_sheet', 'line': 'BS-1'}):
        version_trace = client.get(f"/api/report-versions/{version['id']}/trace",
                                   params=params, headers=headers())
        assert version_trace.status_code == 200, version_trace.text
        live_trace = client.get('/api/report-trace',
                                params={**params, 'anchor_key': anchor}, headers=headers())
        assert live_trace.status_code == 200, live_trace.text

    assert len(_row_links(db)) == persisted


def test_each_version_keeps_its_own_chain(client, db):
    _add_two_sales_invoices(client)
    first = create_version(client)
    second = create_version(client)
    assert second['id'] != first['id']

    keys = {(row.target_type, row.target_key) for row in _row_links(db)}
    assert ('report_line', f'income_statement:IS-1@v{first["id"]}') in keys
    assert ('report_line', f'income_statement:IS-1@v{second["id"]}') in keys


def test_trace_carries_readable_document_numbers_for_invoice_sources(client, db):
    """#237 出口层补可读单号：票面已带就直取，只有主键的链接按类型回查原表。"""
    _add_two_sales_invoices(client)
    version = create_version(client)

    response = client.get(f"/api/report-versions/{version['id']}/trace",
                          params={'statement': 'income_statement', 'line': 'IS-1'},
                          headers=headers())
    assert response.status_code == 200, response.text
    trace = response.json()

    invoice_links = [link for link in trace['source_links'] if link['source_type'] == 'invoice']
    assert {link['display_ref'] for link in invoice_links} == {'INV-212-0', 'INV-212-1'}
    assert trace['components'] == [] and trace['coverage_status'] == 'unknown'
    assert all(link['source_basis'] == 'saved_version_link' for link in invoice_links)
    assert all(link['display_ref_basis'] == 'current_locator_only' for link in invoice_links)
    live = client.get('/api/report-trace', params={'anchor_key': 'quarterly:2026-07-01:2026-09-30',
        'statement': 'income_statement', 'line': 'IS-1'}, headers=headers())
    assert live.status_code == 200, live.text
    invoice_sources = [source for component in live.json()['components']
                       for source in component['sources'] if source['source_type'] == 'invoice']
    assert {source['display_ref'] for source in invoice_sources} == {'INV-212-0', 'INV-212-1'}

    # 没有单号列的来源类型不编造可读标识，由界面落显式缺口
    for link in trace['source_links']:
        if link['source_type'] != 'invoice':
            assert 'display_ref' not in link, link
