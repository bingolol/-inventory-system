"""从网页业务入口验证共享事实与实际执行，不操作真实工作区。"""
from decimal import Decimal

from test_support.ledger_binding import discovered_test_selection
import pytest

from helpers import make_headers, get_account_id, get_entity_id
from tests.factories import create_intake, complete_purchase, headers
from factories import api_create_product, api_create_supplier, api_create_customer


def _assistant_status(intake_id):
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account(discovered_test_selection(tools, {"account_id": get_account_id(), "instance_id": identity["instance_id"]}))
    return tools.get_recording_status({"intake_id": intake_id})


class TestSharedBusinessFacts:
    def test_save_partial_facts_survives_reload_without_posting_or_overwriting(self, client):
        intake_id = create_intake(client)
        endpoint = f'/api/intakes/{intake_id}/business'
        initial = client.get(endpoint, headers=headers())
        assert initial.status_code == 200, initial.text
        assert initial.json()['revision'] == 0
        first = client.patch(endpoint + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人',
        }}, headers=headers())
        assert first.status_code == 200, first.text
        saved = first.json()
        assert saved['revision'] == 1
        assert saved['status'] == 'draft'
        assert saved['facts']['actual_date'] == '2026-09-28'
        assert 'advancer_name' not in saved['missing_fields']
        assert 'items' in saved['missing_fields']
        reloaded = client.get(endpoint, headers=headers()).json()
        assert reloaded['facts'] == saved['facts']
        second = client.patch(endpoint + '/facts', json={'expected_revision': 1, 'changes': {
            'settlement_date': '2026-09-28',
        }}, headers=headers())
        assert second.status_code == 200, second.text
        assert second.json()['facts']['advancer_name'] == '虚构垫付人'
        stale = client.patch(endpoint + '/facts', json={'expected_revision': 1, 'changes': { 'advancer_name': '过期覆盖'}}, headers=headers())
        assert stale.status_code == 409, stale.text
        assert client.get(endpoint, headers=headers()).json()['facts']['advancer_name'] == '虚构垫付人'
        assert client.get(f'/api/intakes/{intake_id}', headers=headers()).json()['invoice_id'] is None
        invoices = client.get('/api/invoices', headers=headers()).json()
        assert not invoices['items']


class TestBusinessPreview:
    def test_preview_materials_personal_advance_leaves_no_business_records(self, client):
        intake_id, product_id = complete_purchase(client)
        response = client.post(f'/api/intakes/{intake_id}/business/preview', headers=headers())
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['status'] == 'previewed', data
        assert data['preview_token']
        preview = data['preview']
        assert preview['is_preview'] is True
        assert preview['business_date'] == '2026-09-28'
        assert preview['invoice_date'] == '2026-10-02'
        entries = [(v['date'], l['account_code'], l['debit'], l['credit'])
                   for v in preview['vouchers'] for l in v['lines']]
        assert ('2026-09-28', '1403', '113.00', '0.00') in entries
        assert ('2026-09-29', '2241', '0.00', '113.00') in entries
        assert all(code != '222102' for _, code, _, _ in entries)
        assert preview['inventory_changes'] == [{'product_id': product_id, 'quantity': 2, 'value': '113.00'}]
        assert not client.get('/api/invoices', headers=headers()).json()['items']
        assert not client.get('/api/purchases', headers=headers()).json()['items']
        assert client.get(f'/api/intakes/{intake_id}', headers=headers()).json()['invoice_id'] is None


class TestBusinessExecution:
    def test_explicit_execute_returns_real_links_and_retry_does_not_duplicate(self, client):
        intake_id, product_id = complete_purchase(client, '采购执行.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        response = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['status'] == 'executed', data
        result = data['result']
        assert result['is_preview'] is False
        assert result['invoice_id'] > 0
        assert result['business_id'] > 0
        assert result['personal_advance_id'] > 0
        assert len(result['vouchers']) == 2
        assert all(v['id'] > 0 for v in result['vouchers'])
        retried = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert retried.status_code == 200, retried.text
        assert retried.json()['result'] == result
        assert len(client.get('/api/purchases', headers=headers()).json()['items']) == 1
        assert len(client.get('/api/invoices', headers=headers()).json()['items']) == 1
        invoice = client.get(f"/api/intakes/{intake_id}", headers=headers()).json()
        assert invoice['status'] == 'posted'
        assert invoice['invoice_id'] == result['invoice_id']
        locked = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {'purpose': 'resale'}}, headers=headers())
        assert locked.status_code == 422


class TestFailedBusiness:
    def test_execution_failure_is_retained_and_no_partial_order_or_duplicate_invoice(self, client):
        intake_id, _ = complete_purchase(client, '失败保留.pdf')
        base = f'/api/intakes/{intake_id}/business'
        # 先用一张费用单据作为「另一张票」的落点，并在拍预演快照前建好：
        # 费用入账会出一张凭证，放进快照里，后面占票号的发票就不再动凭证与库存。
        expense = client.post('/api/expenses', json={
            'category': '办公用品', 'functional_category': '管理费用',
            'amount': '100.00', 'expense_date': '2026-10-02T00:00:00',
            'payment_method': 'company', 'description': '虚构占票号费用',
        }, headers=headers())
        assert expense.status_code == 200, expense.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview.get('last_error')
        other = client.post('/api/invoices', json={
            "certification_status": 'n_a', "is_red_invoice": False,
            'invoice_no': '失败保留.pdf', 'direction': 'in', 'invoice_type': 'special',
            'counterparty_name': '虚构维修材料供应商', 'issue_date': '2026-10-02',
            'tax_rate': '0.13', 'amount_with_tax': '113.00', 'tax_amount': '13.00',
            'amount_without_tax': '100.00',
            'related_order_type': 'expense',
            'related_order_id': get_entity_id(expense.json()),
        }, headers=headers())
        assert other.status_code == 200, other.text
        response = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert response.status_code == 200, response.text
        failed = response.json()
        assert failed['status'] == 'failed'
        assert failed['result'] is None
        assert failed['last_error']['code'] == 'INVOICE_DUPLICATE_NUMBER'
        status = _assistant_status(intake_id)
        assert status['status'] == 'failed' and status['last_error']['code'] == 'INVOICE_DUPLICATE_NUMBER'
        assert client.get(base, headers=headers()).json()['last_error'] == failed['last_error']
        assert not client.get('/api/purchases', headers=headers()).json()['items']
        assert len(client.get('/api/invoices', headers=headers()).json()['items']) == 1
        retried = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert retried.status_code == 409
        assert not client.get('/api/purchases', headers=headers()).json()['items']


class TestCompanySale:
    def test_service_delivered_in_october_uses_confirmed_date_and_company_receipt(self, client):
        intake_id, product_id = complete_purchase(client, '跨期服务.pdf')
        # 13% 专票销项只可能来自一般纳税人段（SS-D02 小规模仅 1%/3%）：
        # 采购记账后、销售业务日期前切换到一般纳税人，保持本用例验证跨期与收款的口径
        configured = client.put(f'/api/accounts/{get_account_id()}', json={
            'name': '虚构一般纳税人', 'taxpayer_type': 'general',
            'effective_date': '2026-10-01', 'basis': '测试跨期服务一般纳税人段'},
            headers=headers())
        assert configured.status_code == 200, configured.text
        api_create_customer(client, headers(), name='虚构无关客户')
        customer_id, customer = api_create_customer(client, headers(), name='虚构维修客户')
        bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'fictional-01'}, headers=headers())
        assert bank.status_code == 200, bank.text
        bank_id = bank.json().get('entity_id') or bank.json().get('id')
        changed_product = client.put(f'/api/products/{product_id}', json={'track_inventory': False}, headers=headers())
        assert changed_product.status_code == 200, changed_product.text
        changed = client.patch(f'/api/intakes/{intake_id}', json={
            'direction': 'out', 'counterparty_name': '虚构维修客户', 'issue_date': '2026-09-30',
        }, headers=headers())
        assert changed.status_code == 200, changed.text
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
            'business_kind': 'sale', 'purpose': 'service', 'partner_id': customer_id,
            'actual_date': '2026-10-03', 'settlement': 'company', 'settlement_date': '2026-10-05',
            'settlement_amount': '113.00', 'bank_account_id': bank_id,
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview
        assert preview['preview']['business_date'] == '2026-10-03'
        executed = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert executed.status_code == 200, executed.text
        data = executed.json()
        assert data['status'] == 'executed', data
        assert data['result']['business_type'] == 'sale_order'
        assert data['result']['receipt_id'] > 0
        assert data['result']['inventory_changes'] == []
        entries = [(v['date'], l['account_code'], l['debit'], l['credit'])
                   for v in data['result']['vouchers'] for l in v['lines']]
        assert ('2026-10-03', '6001', '0.00', '100.00') in entries
        assert ('2026-10-05', '1002', '113.00', '0.00') in entries
        detail = client.get(f'/api/finance/receivable/partner/{customer_id}?partner_type=customer&as_of_date=2026-10-31', headers=headers())
        assert detail.status_code == 200, detail.text
        assert Decimal(str(detail.json()['balance'])) == Decimal("0")


class TestConfirmedFixedAsset:
    def test_asset_uses_confirmed_acquisition_and_start_date_with_unclaimed_tax(self, client):
        intake_id, _ = complete_purchase(client, '自用设备.pdf')
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
            'business_kind': 'fixed_asset', 'purpose': 'self_use', 'asset_code': 'FICTIONAL-01',
            'asset_name': '虚构自用设备', 'asset_start_date': '2026-10-01',
            'useful_life': 36, 'salvage_rate': '0.05',
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview
        assert preview['preview']['inventory_changes'] == []
        entries = [(v['date'], l['account_code'], l['debit'])
                   for v in preview['preview']['vouchers'] for l in v['lines']]
        assert ('2026-09-28', '1601', '113.00') in entries
        result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
        assert result['status'] == 'executed', result
        assert result['result']['business_type'] == 'fixed_asset'
        assert result['result']['business_id'] > 0
        assert not client.get('/api/purchases', headers=headers()).json()['items']


class TestExpenseEvidence:
    def test_personal_rent_without_invoice_posts_only_confirmed_expense_and_advance(self, client):
        intake_id = create_intake(client, '虚构房租收据.pdf')
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'expense', 'purpose': 'expense', 'actual_date': '2026-09-01',
            'delivery_completed': True, 'amount_with_tax': '1300.00', 'tax_amount': '0.00',
            'has_invoice': False, 'expense_category': '房租', 'functional_category': '管理费用',
            'settlement': 'personal', 'settlement_date': '2026-09-01',
            'settlement_amount': '1300.00', 'advancer_name': '虚构垫付人',
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview
        executed = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
        assert executed['status'] == 'executed', executed
        assert executed['result']['business_type'] == 'expense'
        assert executed['result']['invoice_id'] is None
        status = _assistant_status(intake_id)
        assert status['status'] == 'recorded' and status['expense_id'] == executed['result']['business_id']
        assert status['amount'] == 1300
        entries = [(l['account_code'], l['debit'], l['credit'])
                   for v in executed['result']['vouchers'] for l in v['lines']]
        assert ('6601', '1300.00', '0.00') in entries
        assert ('2241', '0.00', '1300.00') in entries
        assert not client.get('/api/invoices', headers=headers()).json()['items']


class TestConfirmationGuards:
    def test_fact_change_invalidates_preview_and_legacy_post_cannot_bypass_confirmation(self, client):
        intake_id, _ = complete_purchase(client, '防止绕过.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        changed = client.patch(base + '/facts', json={'expected_revision': 1,
            'changes': {'delivery_completed': False}}, headers=headers())
        assert changed.status_code == 200, changed.text
        assert changed.json()['preview_token'] is None
        stale = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert stale.status_code == 409, stale.text
        old_post = client.post(f'/api/intakes/{intake_id}/post', headers=headers())
        assert old_post.status_code == 422, old_post.text
        blocked = client.post(base + '/preview', headers=headers()).json()
        assert blocked['status'] == 'failed'
        assert '尚未完成' in blocked['last_error']['message']
        assert not client.get('/api/invoices', headers=headers()).json()['items']


class TestAssistantBusinessFacts:
    def test_assistant_and_software_share_revision_preview_and_execution(self, client):
        from mcp_server import tools
        intake_id, _ = complete_purchase(client, '助手共同确认.pdf')
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
        shared = tools.TOOL_HANDLERS['get_intake_business']({'intake_id': intake_id})
        assert shared['facts']['advancer_name'] == '虚构垫付人'
        assert not shared['missing_fields']
        saved = tools.TOOL_HANDLERS['save_intake_business_facts']({'intake_id': intake_id,
            'expected_revision': shared['revision'], 'changes': {'description': '已向用户确认用于以后维修'}})
        assert saved['status'] == 'draft'
        web = client.get(f'/api/intakes/{intake_id}/business', headers=headers()).json()
        assert web['facts'] == saved['facts']
        preview = tools.TOOL_HANDLERS['preview_intake_business']({'intake_id': intake_id})
        assert preview['status'] == 'previewed', preview
        assert not client.get('/api/invoices', headers=headers()).json()['items']
        status = tools.get_recording_status({'intake_id': intake_id})
        assert status['status'] == 'previewed' and 'preview_token' not in status
        assert status['revision'] == saved['revision']
        result = tools.TOOL_HANDLERS['execute_intake_business']({'intake_id': intake_id, 'preview_token': preview['preview_token']})
        assert result['status'] == 'executed', result
        assert client.get(f'/api/intakes/{intake_id}/business', headers=headers()).json()['result'] == result['result']
        status = tools.get_recording_status({'intake_id': intake_id})
        assert status['status'] == 'recorded' and status['invoice_id'] == result['result']['invoice_id']
        names = {tool['name'] for tool in tools.TOOL_TEMPLATES}
        assert {'get_intake_business', 'save_intake_business_facts', 'preview_intake_business', 'execute_intake_business'} <= names

    def test_assistant_preview_cannot_override_account_or_audit_operator(self, client):
        import pytest
        from mcp_server import tools
        from errors import BusinessError
        intake_id, _ = complete_purchase(client, '助手参数约束.pdf')
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
        with pytest.raises(BusinessError) as failure:
            tools.TOOL_HANDLERS['preview_intake_business']({'intake_id': intake_id, 'operator': 'user'})
        assert failure.value.code.value == 'INTAKE_PARAMETERS_INVALID'


class TestCompanyPurchase:
    def test_company_partial_payment_does_not_create_personal_advance_or_repeat_cost(self, client):
        api_create_supplier(client, headers(), name='虚构无关供应商')
        intake_id, _ = complete_purchase(client, '公司采购.pdf')
        bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'fictional-buy'}, headers=headers())
        assert bank.status_code == 200, bank.text
        bank_id = bank.json().get('entity_id') or bank.json().get('id')
        opening = client.post('/api/opening-balances', json={"cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'bank_balance': '500.00', 'paid_in_capital': '500.00'}, headers=headers())
        assert opening.status_code == 200, opening.text
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
            'purpose': 'resale', 'settlement': 'company', 'settlement_amount': '30.00', 'bank_account_id': bank_id,
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview.get('last_error')
        result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
        assert result['status'] == 'executed', result.get('last_error')
        assert result['result']['payment_id'] > 0
        assert 'personal_advance_id' not in result['result']
        lines = [line for v in result['result']['vouchers'] for line in v['lines']]
        assert sum(Decimal(str(line['debit'])) for line in lines
                   if line['account_code'] == '1405') == Decimal('113'), (
        '库存商品借方合计应为 113')
        bank_data = client.get('/api/bank-accounts', headers=headers()).json()
        bank_rows = bank_data.get('items', []) if isinstance(bank_data, dict) else bank_data
        assert Decimal(str(next(row for row in bank_rows
                            if row['id'] == bank_id)['balance'])) == Decimal('470')
        purchases = client.get('/api/purchases', headers=headers()).json()['items']
        assert purchases[0]['payment_status'] == 'partial'
        detail = client.get('/api/finance/receivable/partner/2?partner_type=supplier&as_of_date=2026-10-31', headers=headers())
        assert detail.status_code == 200, detail.text
        assert Decimal(str(detail.json()['balance'])) == Decimal("-83")


class TestSupplierClearing:
    def test_personal_advance_clears_the_original_supplier_detail_not_only_total(self, client):
        intake_id, _ = complete_purchase(client, '供应商往来.pdf')
        base = f'/api/intakes/{intake_id}/business'
        facts = client.get(base, headers=headers()).json()['facts']
        preview = client.post(base + '/preview', headers=headers()).json()
        result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
        assert result['status'] == 'executed', result
        balance = client.get(f"/api/finance/receivable/partner/{facts['partner_id']}?partner_type=supplier&as_of_date=2026-10-31", headers=headers())
        assert balance.status_code == 200, balance.text
        assert Decimal(str(balance.json()['balance'])) == Decimal("0")
        advance = client.get(f"/api/personal-advances/{result['result']['personal_advance_id']}", headers=headers())
        assert advance.status_code == 200, advance.text
        assert advance.json()['settled_entity_type'] == 'purchase_order'
        assert advance.json()['settled_entity_id'] == result['result']['business_id']


class TestConcurrentConfirmation:
    def test_two_executions_of_same_preview_create_one_business(self, client):
        from concurrent.futures import ThreadPoolExecutor
        intake_id, _ = complete_purchase(client, '重复点击.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        request_headers = headers()
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: client.post(base + '/execute',
                json={'preview_token': preview['preview_token']}, headers=request_headers), range(2)))
        assert any(response.status_code == 200 and response.json()['status'] == 'executed' for response in responses)
        # 钉住「确实发生过一次 409」：只写 `all(... in (200, 409))` 时，
        # 两次都 200 也能过——那说明并发保护根本没起作用
        codes = sorted(response.status_code for response in responses)
        assert codes == [200, 409], [r.text for r in responses]
        assert len(client.get('/api/invoices', headers=headers()).json()['items']) == 1
        assert len(client.get('/api/purchases', headers=headers()).json()['items']) == 1

    def test_first_confirmation_from_two_clients_does_not_overwrite_or_crash(self, client):
        from concurrent.futures import ThreadPoolExecutor
        intake_id = create_intake(client, '首次共同确认.pdf')
        base = f'/api/intakes/{intake_id}/business'
        request_headers = headers()
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda name: client.patch(base + '/facts',
                json={'expected_revision': 0, 'changes': { 'advancer_name': name}}, headers=request_headers), ['虚构甲', '虚构乙']))
        assert sorted(response.status_code for response in responses) == [200, 409], [r.text for r in responses]
        shared = client.get(base, headers=headers()).json()
        assert shared['revision'] == 1
        assert len(shared['history']) == 1


    def test_concurrent_first_confirmation_under_wal_read_overlap(self, client, db, monkeypatch):
        """让未先取写锁的两次确认读到同一空版本；真实 SQLite WAL，不注入异常。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from commands import intake_business_commands as intake_commands
        from models import IntakeBusiness, OperationLog

        intake_id = create_intake(client, '首次并发确认.pdf')
        base = f'/api/intakes/{intake_id}/business'
        h = headers()
        both_read = Barrier(2, timeout=5)
        get_business = intake_commands.get_business

        def overlap_read(session, account_id, target):
            connection = session.connection()
            if not connection.connection.dbapi_connection.in_transaction:
                # 强制普通读取建立 WAL 快照，等待另外一次也读完旧版本。
                connection.exec_driver_sql('BEGIN DEFERRED')
                row = get_business(session, account_id, target)
                both_read.wait()
                return row
            # 已先取得写事务的后到者不能在旧状态上开始读取。
            return get_business(session, account_id, target)

        monkeypatch.setattr(intake_commands, 'get_business', overlap_read)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda name: client.patch(base + '/facts',
                json={'expected_revision': 0, 'changes': {'advancer_name': name}},
                headers=h), ['虚构甲', '虚构乙']))
        # 即使修复前返回了 500，也保留单一赢家、原事实与审计的证据。
        saved, = db.query(IntakeBusiness).filter_by(intake_id=intake_id).all()
        assert saved.revision == 1 and len(saved.history) == 1
        success, = [r for r in results if r.status_code == 200]
        assert saved.facts == success.json()['facts']
        assert db.query(OperationLog).filter_by(
            entity_type='invoice_intake', entity_id=intake_id, operation='confirm_facts'
        ).count() == 1
        assert sorted(r.status_code for r in results) == [200, 409]
        losing, = [r for r in results if r.status_code == 409]
        assert losing.json()['error']['code'] == 'INTAKE_FACTS_STALE'

    @pytest.mark.parametrize('configured_ms', [30000, 40])
    def test_first_confirmation_when_writer_stays_unavailable(self, client, db, configured_ms):
        """长锁返回 503；既不等到网页超时，也不污染连接池配置。"""
        import sqlite3
        from contextlib import closing
        from time import monotonic

        from sqlalchemy import event

        from models import IntakeBusiness, OperationLog

        intake_id = create_intake(client, f'首次确认写锁-{configured_ms}.pdf')
        base = f'/api/intakes/{intake_id}/business'
        h = headers()
        engine = db.get_bind()
        old_timeouts = {}
        checked_out_begins = set()
        wait_at_begin, wait_at_return = [], []
        payload = {'expected_revision': 0, 'changes': {'advancer_name': '虚构甲'}}

        def get_timeout(raw):
            return raw.execute('PRAGMA busy_timeout').fetchone()[0]

        def on_checkout(raw, _record, _proxy):
            old_timeouts[raw] = get_timeout(raw)
            raw.execute(f'PRAGMA busy_timeout={configured_ms}')

        def on_begin(conn, cursor, statement, *unused):
            if statement == 'BEGIN IMMEDIATE':
                raw = conn.connection.dbapi_connection
                checked_out_begins.add(raw)
                wait_at_begin.append(get_timeout(raw))

        def on_checkin(raw, _record):
            if raw in checked_out_begins:
                checked_out_begins.remove(raw)
                wait_at_return.append(get_timeout(raw))
            if raw in old_timeouts:
                raw.execute(f'PRAGMA busy_timeout={old_timeouts.pop(raw)}')

        listeners = [('checkout', on_checkout), ('before_cursor_execute', on_begin), ('checkin', on_checkin)]
        for kind, listener in listeners:
            event.listen(engine, kind, listener)
        try:
            with closing(sqlite3.connect(engine.url.database)) as holder:
                holder.execute('BEGIN IMMEDIATE')
                start = monotonic()
                busy = client.patch(base + '/facts', json=payload, headers=h)
                waited = monotonic() - start
                # API 必须先返回，随后才释放对方的锁。
                holder.rollback()
            assert busy.status_code == 503, busy.text
            assert busy.json()['error']['code'] == 'INTAKE_FACTS_BUSY'
            if configured_ms == 30000:
                assert 1.8 <= waited < 6, waited
            # 松锁后确认仍是零写；后续是用户明确发起的新请求，不是后台重放。
            assert client.get(base, headers=h).json()['revision'] == 0
            assert db.query(IntakeBusiness).filter_by(intake_id=intake_id).count() == 0
            assert db.query(OperationLog).filter_by(
                entity_type='invoice_intake', entity_id=intake_id, operation='confirm_facts'
            ).count() == 0
            db.rollback()  # 在注销监听器前归还测试读连接。
            saved = client.patch(base + '/facts', json=payload, headers=h)
            assert saved.status_code == 200 and saved.json()['revision'] == 1, saved.text
            stale = client.patch(base + '/facts', json=payload, headers=h)
            assert stale.status_code == 409 and stale.json()['error']['code'] == 'INTAKE_FACTS_STALE'
            assert wait_at_begin == [min(configured_ms, 2000)] * 3
            assert wait_at_return == [configured_ms] * 3
        finally:
            db.rollback()
            for kind, listener in listeners:
                event.remove(engine, kind, listener)

    def test_stale_outer_snapshot_aborts_entire_transaction_without_replay(self, client, db):
        from concurrent.futures import ThreadPoolExecutor

        from commands.base import dispatch
        from commands.intake_business_commands import SaveIntakeBusinessFacts
        from errors import BusinessError, ErrorCode
        from models import IntakeBusiness, OperationLog
        from uow import unit_of_work

        intake_id = create_intake(client, '外层旧快照.pdf')
        account_id = get_account_id()
        h = headers()
        base = f'/api/intakes/{intake_id}/business'
        saved_op = OperationLog(account_id=account_id, operator='user', entity_type='invoice_intake',
                                entity_id=intake_id, operation='fixture_committed')
        db.add(saved_op)
        db.commit()

        with pytest.raises(BusinessError) as aborted:
            with unit_of_work(db):
                db.connection().exec_driver_sql('BEGIN DEFERRED')
                assert db.query(IntakeBusiness).filter_by(intake_id=intake_id).first() is None
                # 独立线程不继承此 pytest 线程的 UoW 上下文。
                with ThreadPoolExecutor(max_workers=1) as pool:
                    winner = pool.submit(client.patch, base + '/facts',
                        json={'expected_revision': 0, 'changes': {'advancer_name': '虚构赢家'}}, headers=h).result()
                assert winner.status_code == 200, winner.text
                db.add(OperationLog(account_id=account_id, operator='user', entity_type='invoice_intake',
                                    entity_id=intake_id, operation='fixture_uncommitted'))
                command = SaveIntakeBusinessFacts(account_id=account_id, operator='user', intake_id=intake_id,
                    expected_revision=0, changes={'advancer_name': '虚构输家'})
                with pytest.raises(BusinessError) as caught:
                    dispatch(command, db)
                assert caught.value.code == ErrorCode.INTAKE_FACTS_BUSY
                assert getattr(caught.value.__cause__.orig, 'sqlite_errorname', 'SQLITE_BUSY_SNAPSHOT') == (
                    'SQLITE_BUSY_SNAPSHOT')
                # 即使外层捕获错误并继续，不能再次派发或把新写入与失败操作分开提交。
                with pytest.raises(BusinessError) as prevented:
                    dispatch(command, db)
                assert prevented.value is caught.value
        assert aborted.value is caught.value and not db.in_transaction() and not db.new

        with unit_of_work(db):
            db.add(OperationLog(account_id=account_id, operator='user', entity_type='invoice_intake',
                                entity_id=intake_id, operation='fixture_new_transaction'))

        saved, = db.query(IntakeBusiness).filter_by(intake_id=intake_id).all()
        assert saved.facts == winner.json()['facts'] and saved.revision == 1 and len(saved.history) == 1
        operations = db.query(OperationLog.operation).filter_by(entity_type='invoice_intake', entity_id=intake_id)
        operations = [name for (name,) in operations]
        assert operations.count('confirm_facts') == 1
        assert 'fixture_committed' in operations and 'fixture_new_transaction' in operations
        assert 'fixture_uncommitted' not in operations

    def test_first_confirmation_rolls_back_if_audit_write_fails(self, client, db, monkeypatch):
        import sqlite3

        from sqlalchemy.exc import OperationalError

        from commands import intake_business_commands as intake_commands
        from models import IntakeBusiness

        intake_id = create_intake(client, '首次确认审计失败.pdf')
        h = headers()

        def fail_audit(*args, **kwargs):
            raise OperationalError('fixture: audit write', {}, sqlite3.OperationalError('disk I/O error'))

        monkeypatch.setattr(intake_commands, 'log_op', fail_audit)
        failed = client.patch(f'/api/intakes/{intake_id}/business/facts',
            json={'expected_revision': 0, 'changes': {'advancer_name': '虚构甲'}},
            headers=h)
        assert failed.status_code == 500, failed.text
        assert failed.json()['error']['code'] == 'INTERNAL_ERROR'
        assert db.query(IntakeBusiness).filter_by(intake_id=intake_id).count() == 0


class TestMaterialClassification:
    def test_materials_cannot_be_sold_as_goods_without_reclassification(self, client):
        intake_id, product_id = complete_purchase(client, '维修材料库存.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        posted = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
        assert posted['status'] == 'executed', posted
        customer_id, _ = api_create_customer(client, headers(), name='虚构材料销售客户')
        sale_id = create_intake(client, '材料错误转售.pdf')
        draft = client.patch(f'/api/intakes/{sale_id}', json={

            "certification_status": 'n_a', "is_red_invoice": False,
            'invoice_no': 'FICTIONAL-MATERIAL-SALE', 'direction': 'out', 'invoice_type': 'ordinary',
            'counterparty_name': '虚构材料销售客户', 'issue_date': '2026-10-04', 'tax_rate': '0.13',
            'amount_with_tax': '113.00', 'tax_amount': '13.00',
        }, headers=headers())
        assert draft.status_code == 200, draft.text
        sale_base = f'/api/intakes/{sale_id}/business'
        saved = client.patch(sale_base + '/facts', json={'expected_revision': 0, 'changes': {
            'business_kind': 'sale', 'purpose': 'resale', 'actual_date': '2026-10-04', 'delivery_completed': True,
            'partner_id': customer_id, 'amount_with_tax': '113.00', 'tax_amount': '13.00', 'settlement': 'unpaid',
            'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '113.00', 'tax_rate': '0.13', 'tax_amount': '13.00'}],
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        blocked = client.post(sale_base + '/preview', headers=headers()).json()
        assert blocked['status'] == 'failed', blocked
        assert blocked['last_error']['code'] == 'INTAKE_CLASSIFICATION_CONFLICT'
        assert len(client.get('/api/invoices', headers=headers()).json()['items']) == 1


class TestPreviewAccountScope:
    def test_reconnect_detects_stale_preview_without_consuming_it(self, client):
        intake_id, _ = complete_purchase(client, '断线时账本变动.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        assert _assistant_status(intake_id)['status'] == 'previewed'
        expense = client.post('/api/expenses', json={
            'category': '办公用品', 'functional_category': '管理费用', 'amount': '100.00',
            'expense_date': '2026-10-02', 'payment_method': 'company',
        }, headers=headers())
        assert expense.status_code == 200, expense.text
        assert _assistant_status(intake_id)['status'] == 'stale'
        assert client.get(base, headers=headers()).json()['preview_token'] == preview['preview_token']
        assert client.post(base + '/execute', json={'preview_token': preview['preview_token']},
                           headers=headers()).status_code == 409


    def test_another_accounts_voucher_does_not_invalidate_current_preview(self, client):
        intake_id, _ = complete_purchase(client, '预演账本归属.pdf')
        base = f'/api/intakes/{intake_id}/business'
        preview = client.post(base + '/preview', headers=headers()).json()
        other = client.post('/api/accounts', json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构无关账本', 'code': 'fictional-unrelated', 'type': 'company'}, headers=headers())
        assert other.status_code == 200, other.text
        other_headers = make_headers(operator='user', account_id=other.json()['id'])
        bank = client.post('/api/bank-accounts', json={
            'bank_name': '虚构无关账本银行', 'account_number': 'INTAKE-OTHER-500', 'balance': 0,
        }, headers=other_headers)
        assert bank.status_code == 200, bank.text
        opening = client.post('/api/opening-balances', json={"cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'bank_balance': '500.00', 'paid_in_capital': '500.00'}, headers=other_headers)
        assert opening.status_code == 200, opening.text
        executed = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
        assert executed.status_code == 200, executed.text
        assert executed.json()['status'] == 'executed', executed.text


class TestPurchaseRounding:
    def test_unclaimed_tax_with_line_tax_is_shared_exactly(self, client):
        intake_id, first_id = complete_purchase(client, '成本尾差.pdf')
        second_id, _ = api_create_product(client, headers(), name='虚构备件乙')
        third_id, _ = api_create_product(client, headers(), name='虚构备件丙')
        edited = client.patch(f'/api/intakes/{intake_id}', json={'amount_with_tax': '0.17', 'tax_amount': '0.02'}, headers=headers())
        assert edited.status_code == 200, edited.text
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
            'amount_with_tax': '0.17', 'tax_amount': '0.02', 'settlement': 'unpaid',
            'items': [
                {'product_id': first_id, 'quantity': 1, 'unit_price': '0.06', 'tax_rate': '0.13', 'tax_amount': '0.01'},
                {'product_id': second_id, 'quantity': 1, 'unit_price': '0.06', 'tax_rate': '0.13', 'tax_amount': '0.01'},
                {'product_id': third_id, 'quantity': 1, 'unit_price': '0.05', 'tax_rate': '0.13', 'tax_amount': '0.00'},
            ],
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview.get('last_error')
        assert [line['value'] for line in preview['preview']['inventory_changes']] == ['0.06', '0.06', '0.05']
        assert preview['preview']['vouchers'][0]['lines'][0]['debit'] == '0.17'


class TestConfirmedInputTax:
    def test_deducted_input_tax_requires_explicit_date_and_does_not_enter_inventory_cost(self, client):
        configured = client.put(f'/api/accounts/{get_account_id()}', json={
            'name': '虚构一般纳税人', 'taxpayer_type': 'general',
            'effective_date': '2026-01-01', 'basis': '测试一般纳税人登记'}, headers=headers())
        assert configured.status_code == 200, configured.text
        intake_id, _ = complete_purchase(client, '已确认抵扣.pdf')
        base = f'/api/intakes/{intake_id}/business'
        saved = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
            'input_tax_deducted': True, 'settlement': 'unpaid', 'actual_date': '2026-10-02',
        }}, headers=headers()).json()
        assert 'input_tax_deduction_date' in saved['missing_fields']
        saved = client.patch(base + '/facts', json={'expected_revision': 2, 'changes': {
            'input_tax_deduction_date': '2026-10-03',
        }}, headers=headers())
        assert saved.status_code == 200, saved.text
        preview = client.post(base + '/preview', headers=headers()).json()
        assert preview['status'] == 'previewed', preview.get('last_error')
        assert preview['preview']['inventory_changes'][0]['value'] == '100.00'
        assert any(line['account_code'] == '222102' and line['debit'] == '13.00'
                   for v in preview['preview']['vouchers'] for line in v['lines'])


class TestBusinessOwnership:
    def test_software_and_assistant_cannot_read_or_change_another_accounts_facts(self, client):
        import pytest
        from errors import BusinessError
        from mcp_server import tools
        intake_id, _ = complete_purchase(client, '事实账本边界.pdf')
        other = client.post('/api/accounts', json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构另一个账本', 'code': 'fictional-business-other', 'type': 'company'}, headers=headers())
        assert other.status_code == 200, other.text
        other_id = other.json()['id']
        other_headers = make_headers(operator='user', account_id=other_id)
        base = f'/api/intakes/{intake_id}/business'
        for method, path, body in [
            ('GET', base, None), ('PATCH', base + '/facts', {'expected_revision': 0, 'changes': {}}),
            ('POST', base + '/preview', None), ('POST', base + '/execute', {'preview_token': 'other'}),
        ]:
            response = client.request(method, path, json=body, headers=other_headers)
            assert response.status_code == 404, response.text
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account(discovered_test_selection(tools, {'account_id': other_id, 'instance_id': identity['instance_id']}))
        try:
            for name, extra in [
                ('get_intake_business', {}), ('save_intake_business_facts', {'expected_revision': 0, 'changes': {}}),
                ('preview_intake_business', {}), ('execute_intake_business', {'preview_token': 'other'}),
            ]:
                with pytest.raises(BusinessError) as failure:
                    tools.TOOL_HANDLERS[name]({'intake_id': intake_id, **extra})
                assert failure.value.code.value == 'INTAKE_NOT_FOUND'
        finally:
            tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))


def test_status_missing_tax_rate_matches_business_preview(client):
    intake_id = create_intake(client, "费用缺税率.pdf")
    base = f"/api/intakes/{intake_id}"
    draft = client.patch(base, json={
        "invoice_no": "TAX-MISSING", "direction": "in", "invoice_type": "ordinary",
        "counterparty_name": "虚构出租人", "issue_date": "2026-09-01",
        "amount_with_tax": "1300.00", "tax_amount": "0.00",
    }, headers=headers())
    assert draft.status_code == 200
    saved = client.patch(base + "/business/facts", json={"expected_revision": 0, "changes": {
        "business_kind": "expense", "purpose": "expense", "actual_date": "2026-09-01",
        "delivery_completed": True, "amount_with_tax": "1300.00", "tax_amount": "0.00",
        "has_invoice": True, "expense_category": "房租", "functional_category": "管理费用",
        "settlement": "unpaid",
    }}, headers=headers())
    assert saved.status_code == 200 and not saved.json()["missing_fields"], saved.text
    fields = _assistant_status(intake_id)["missing_face_fields"]
    preview = client.post(base + "/business/preview", headers=headers()).json()
    assert preview["last_error"]["data"]["missing_fields"] == ["tax_rate"]
    assert fields == ["tax_rate"]
