"""系统自己定得了的事实不向用户追问。

两类：
1. 整票税率是单税率摘要。混合税率的票没有单一的整票税率，不要求填写，也不拿
   其中一行顶替（那会把多税率票记成单税率票）；
2. 进项税能否抵扣由账本身份与票种决定。小规模纳税人、或不是专用发票时抵扣
   不可能发生，「是否已经抵扣」由系统定为否；只有一般纳税人取得专票才需要回答。
"""
from datetime import date
from decimal import Decimal

import pytest

from factories import api_create_product, api_create_supplier
from helpers import get_account_id
from models import Account, Invoice, Product, PurchaseOrder
from services.taxpayer_history import record_type_change
from tests.helpers import headers

# (行税率, 行含税金额, 行税额)：第一行固定 13%，第二行按场景给
MIXED = [(Decimal('0.13'), Decimal('113.00'), Decimal('13.00')),
         (Decimal('0.09'), Decimal('218.00'), Decimal('18.00'))]
SINGLE = [(Decimal('0.13'), Decimal('113.00'), Decimal('13.00')),
          (Decimal('0.13'), Decimal('226.00'), Decimal('26.00'))]


@pytest.fixture
def mcp(client, fresh_tables, db):
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _upload(client, name):
    response = client.post('/api/intakes/upload',
        files={'file': (name, b'%PDF-fictional-system-facts-' + name.encode(), 'application/pdf')},
        headers=headers())
    assert response.status_code == 200, response.text
    return response.json()['id']


def _face(client, intake_id, name, supplier_name, **overrides):
    """补票面草稿；默认不填整票税率。"""
    payload = {'invoice_no': name, 'direction': 'in', 'invoice_type': 'special',
               'counterparty_name': supplier_name, 'issue_date': '2026-09-20', **overrides}
    response = client.patch(f'/api/intakes/{intake_id}', json=payload, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _save(client, intake_id, changes, revision=0):
    response = client.patch(f'/api/intakes/{intake_id}/business/facts',
        json={'expected_revision': revision, 'changes': changes}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _business(client, intake_id):
    response = client.get(f'/api/intakes/{intake_id}/business', headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _preview(client, intake_id):
    response = client.post(f'/api/intakes/{intake_id}/business/preview', headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _execute(client, intake_id, token):
    response = client.post(f'/api/intakes/{intake_id}/business/execute',
        json={'preview_token': token}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _purchase(client, name, lines, invoice_type='special', face=None, **fact_changes):
    """两行采购票，票号即文件名；票面默认不填整票税率。"""
    intake_id = _upload(client, name)
    supplier_name = f'虚构供应商-{name}'
    supplier_id, _ = api_create_supplier(client, headers(), name=supplier_name)
    products = [api_create_product(client, headers(), name=f'虚构备件-{name}-{index}')[0]
                for index in range(len(lines))]
    total = sum(gross for _, gross, _ in lines)
    tax = sum(line_tax for _, _, line_tax in lines)
    _face(client, intake_id, name, supplier_name, invoice_type=invoice_type,
          amount_with_tax=str(total), tax_amount=str(tax), **(face or {}))
    _save(client, intake_id, {
        'business_kind': 'purchase', 'purpose': 'resale', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id,
        'amount_with_tax': str(total), 'tax_amount': str(tax),
        'items': [{'product_id': product, 'quantity': 1, 'unit_price': str(gross),
                   'tax_rate': str(rate), 'tax_amount': str(line_tax)}
                  for product, (rate, gross, line_tax) in zip(products, lines)],
        'settlement': 'unpaid', **fact_changes})
    return intake_id, name


def _expense_with_invoice(client, name, invoice_type='special', **face):
    intake_id = _upload(client, name)
    _face(client, intake_id, name, '供电局', invoice_type=invoice_type,
          amount_with_tax='90.40', tax_amount='10.40', **face)
    _save(client, intake_id, {
        'business_kind': 'expense', 'purpose': 'expense', 'actual_date': '2026-09-05',
        'delivery_completed': True, 'amount_with_tax': '90.40', 'tax_amount': '10.40',
        'has_invoice': True, 'expense_category': '水电',
        'functional_category': '管理费用', 'settlement': 'unpaid'})
    return intake_id


def _invoice(client, db, intake_id):
    """收件入账后生成的发票。"""
    invoice_id = client.get(f'/api/intakes/{intake_id}', headers=headers()).json()['invoice_id']
    assert invoice_id, '收件还没有生成发票'
    db.expire_all()
    return db.get(Invoice, invoice_id)


def _as_general_taxpayer(db):
    account = db.get(Account, get_account_id())
    record_type_change(db, account, 'general', effective_date=date(2026, 1, 1), basis='测试身份切换')
    db.commit()


class Test混合税率不要求整票税率:
    def test_收件草稿不把整票税率列为缺失(self, client):
        intake_id = _upload(client, '草稿不追问税率.pdf')

        draft = _face(client, intake_id, '草稿不追问税率.pdf', '虚构供应商',
                      amount_with_tax='113.00', tax_amount='13.00')

        assert draft['missing_fields'] == []
        assert draft['tax_rate'] is None

    def test_混合税率采购票不填整票税率也能预演并入账(self, client, db):
        intake_id = _purchase(client, '混合税率采购.pdf', MIXED)[0]

        assert _business(client, intake_id)['missing_fields'] == []
        ready = _preview(client, intake_id)
        assert ready['status'] == 'previewed', ready.get('last_error')
        done = _execute(client, intake_id, ready['preview_token'])
        assert done['status'] == 'executed', done.get('last_error')

        invoice = _invoice(client, db, intake_id)
        assert invoice.tax_rate_l1 is None
        assert sorted(item.tax_rate_l1 for item in invoice.items) == [Decimal('0.09'), Decimal('0.13')]

    def test_各行税率相同时整票税率取该税率(self, client, db):
        intake_id = _purchase(client, '单一税率采购.pdf', SINGLE)[0]

        ready = _preview(client, intake_id)
        _execute(client, intake_id, ready['preview_token'])

        assert _invoice(client, db, intake_id).tax_rate_l1 == Decimal('0.13')

    def test_票面给了整票税率时沿用票面(self, client, db):
        intake_id = _purchase(client, '票面带税率.pdf', SINGLE, face={'tax_rate': '0.13'})[0]

        ready = _preview(client, intake_id)
        _execute(client, intake_id, ready['preview_token'])

        assert _invoice(client, db, intake_id).tax_rate_l1 == Decimal('0.13')

    def test_没有行税率的费用票仍要求整票税率(self, client):
        intake_id = _expense_with_invoice(client, '费用票缺税率.pdf', invoice_type='ordinary')

        blocked = _preview(client, intake_id)

        assert blocked['status'] == 'failed'
        assert blocked['last_error']['code'] == 'INTAKE_FACE_INCOMPLETE'
        assert blocked['last_error']['data']['missing_fields'] == ['tax_rate']
        client.patch(f'/api/intakes/{intake_id}', json={'tax_rate': '0.13'}, headers=headers())
        assert _preview(client, intake_id)['status'] == 'previewed'

    def test_直接录混合税率发票不把其中一行记成整票税率(self, mcp):
        tools, db = mcp
        tools.add_supplier({'name': '虚构直录供应商'})
        tools.add_product({'name': '虚构直录备件甲', 'sku': 'DIRECT-A', 'category': '商品', 'unit': '个',
                           'track_inventory': True})
        tools.add_product({'name': '虚构直录备件乙', 'sku': 'DIRECT-B', 'category': '商品', 'unit': '个',
                           'track_inventory': True})
        db.expire_all()
        products = {product.sku: product.id for product in db.query(Product).all()}

        def enter(invoice_no, second):
            rate, net, line_tax = second
            return tools.create_purchase_order_with_invoice({
                'supplier_name': '虚构直录供应商', 'purchase_date': '2026-09-28',
                'issue_date': '2026-09-20', 'invoice_no': invoice_no, 'invoice_type': 'special',
                'amount_with_tax': 113 + net + line_tax, 'tax_amount': 13 + line_tax,
                'payment_method': 'company', 'purpose': 'resale',
                'items': [{'product_id': products['DIRECT-A'], 'quantity': 1, 'unit_price': 100,
                           'tax_rate': 0.13, 'tax_amount': 13},
                          {'product_id': products['DIRECT-B'], 'quantity': 1, 'unit_price': net,
                           'tax_rate': float(rate), 'tax_amount': line_tax}],
            })

        # 不含税单价：第二行 9% 票 200.00 + 18.00，13% 票 200.00 + 26.00
        mixed = enter('DIRECT-MIX', (Decimal('0.09'), 200, 18))['invoice_id']
        single = enter('DIRECT-SINGLE', (Decimal('0.13'), 200, 26))['invoice_id']

        db.expire_all()
        assert db.get(Invoice, mixed).tax_rate_l1 is None
        assert db.get(Invoice, single).tax_rate_l1 == Decimal('0.13')


class Test进项税抵扣由身份与票种决定:
    def test_小规模纳税人采购不追问是否已抵扣(self, client, db):
        intake_id = _purchase(client, '小规模不追问抵扣.pdf', SINGLE)[0]

        assert _business(client, intake_id)['missing_fields'] == []
        ready = _preview(client, intake_id)
        assert ready['status'] == 'previewed', ready.get('last_error')
        done = _execute(client, intake_id, ready['preview_token'])
        assert done['status'] == 'executed', done.get('last_error')

        # 专票照旧登记为待认证；小规模纳税人不能抵扣，不会被记成已认证。
        # 「未抵扣」是入账时按身份定的，不写进用户确认的事实里。
        assert _invoice(client, db, intake_id).certification_status_l3 == 'pending'
        # 采购单上的抵扣状态是明确的「未抵扣」，不是留空的未知
        assert db.get(PurchaseOrder, done['result']['business_id']).input_tax_deducted_l1 is False
        assert 'input_tax_deducted' not in done['facts']

    def test_小规模纳税人固定资产票同样不追问(self, client):
        intake_id = _upload(client, '小规模固资不追问.pdf')
        supplier_name = '虚构供应商-小规模固资不追问.pdf'
        supplier_id, _ = api_create_supplier(client, headers(), name=supplier_name)
        # 固定资产票没有明细行带税率，整票税率仍要由票面给出
        _face(client, intake_id, '小规模固资不追问.pdf', supplier_name,
              tax_rate='0.13', amount_with_tax='113.00', tax_amount='13.00')
        _save(client, intake_id, {
            'business_kind': 'fixed_asset', 'purpose': 'self_use', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'partner_id': supplier_id,
            'amount_with_tax': '113.00', 'tax_amount': '13.00',
            'asset_code': 'FICTIONAL-SS-01', 'asset_name': '虚构自用设备',
            'asset_start_date': '2026-10-01', 'useful_life': 36, 'salvage_rate': '0.05',
            'settlement': 'unpaid'})

        assert _business(client, intake_id)['missing_fields'] == []
        ready = _preview(client, intake_id)
        assert ready['status'] == 'previewed', ready.get('last_error')

    def test_费用票不追问是否已抵扣(self, client):
        intake_id = _expense_with_invoice(client, '费用票不追问抵扣.pdf', tax_rate='0.13')

        assert _business(client, intake_id)['missing_fields'] == []
        assert _preview(client, intake_id)['status'] == 'previewed'

    def test_小规模纳税人声称已抵扣仍被拒(self, client):
        intake_id, _ = _purchase(client, '小规模声称抵扣.pdf', SINGLE,
                                 input_tax_deducted=True, input_tax_deduction_date='2026-09-21')

        blocked = _preview(client, intake_id)

        assert blocked['status'] == 'failed'
        assert blocked['last_error']['code'] == 'INTAKE_VAT_INVALID'

    def test_待办清单不把抵扣事实列为缺失(self, client):
        intake_id, _ = _purchase(client, '待办不列抵扣.pdf', MIXED)

        response = client.get('/api/business-todos', params={'as_of': '2026-10-24'}, headers=headers())
        assert response.status_code == 200, response.text
        task = next(row for row in response.json()['items'] if row['key'] == f'intake:{intake_id}')

        assert task['kind'] == 'unposted'
        assert task['source']['missing_fields'] == []
        assert task['source']['missing_face'] == []

    def test_一般纳税人取得专票仍要回答是否已抵扣(self, client, db):
        _as_general_taxpayer(db)
        intake_id, _ = _purchase(client, '一般纳税人专票要回答.pdf', SINGLE)

        business = _business(client, intake_id)
        assert business['missing_fields'] == ['input_tax_deducted']
        blocked = _preview(client, intake_id)
        assert blocked['status'] == 'failed'
        assert blocked['last_error']['code'] == 'INTAKE_FACTS_INCOMPLETE'
        assert blocked['last_error']['data']['missing_fields'] == ['input_tax_deducted']

        claimed = _save(client, intake_id, {'input_tax_deducted': True}, revision=business['revision'])
        assert claimed['missing_fields'] == ['input_tax_deduction_date']
        _save(client, intake_id, {'input_tax_deduction_date': '2026-09-21'}, revision=claimed['revision'])
        assert _preview(client, intake_id)['status'] == 'previewed'

    def test_一般纳税人取得普票不追问是否已抵扣(self, client, db):
        _as_general_taxpayer(db)
        intake_id, _ = _purchase(client, '一般纳税人普票不追问.pdf', SINGLE, invoice_type='ordinary')

        assert _business(client, intake_id)['missing_fields'] == []
        assert _preview(client, intake_id)['status'] == 'previewed'

    def test_业务日期未定时先不问_定了再判(self, client, db):
        """身份按业务日期解析：日期没给之前判不出能不能抵扣，不追问；给了再判。"""
        _as_general_taxpayer(db)
        intake_id, _ = _purchase(client, '日期未定不追问.pdf', SINGLE)
        _save(client, intake_id, {'actual_date': None}, revision=1)

        undated = _business(client, intake_id)
        assert undated['missing_fields'] == ['actual_date']
        _save(client, intake_id, {'actual_date': '2026-09-28'}, revision=undated['revision'])
        assert _business(client, intake_id)['missing_fields'] == ['input_tax_deducted']
