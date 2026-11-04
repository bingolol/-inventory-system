"""#167 归集台账两个 GET 端点 + 个人垫付 2241 归集线：接口层验收。

票面验收对照：
- 台账 API：给一个项目能取回归集行明细、结转批次、4001 期末余额拆分；
- 金额取 amount_l1 真相源，缺值抛 TRUTH_SOURCE_FIELD_MISSING（不用 0 顶替）；
- 查询口径覆盖多项目与跨期；
- 个人垫付归集行引用已存在的垫付凭证，不重复过账，台账能一眼看到对应哪张垫付单。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import models
from account_codes import OTHER_PAYABLES, PRODUCTION_COST
from enums import ProjectCostEntryType
from models import PersonalAdvance, ProjectCostEntry
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from utils import _d

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _exact(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(client, name, status="active") -> int:
    response = client.post('/api/projects', json={'name': name, 'status': status},
                           headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def _outsource(client, project_id, amount, entry_date, **overrides) -> int:
    payload = {
        'project_id': project_id,
        'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
        'amount': str(amount),
        'entry_date': entry_date,
        'channel': 'payable',
    }
    payload.update(overrides)
    response = client.post('/api/projects/cost-entries', json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['entity_id']


def _advance(client, amount, advance_date, debit_account_code=PRODUCTION_COST,
             advancer='老板张三') -> dict:
    response = client.post('/api/personal-advances', json={
        'advancer_name': advancer,
        'amount': str(amount),
        'advance_date': advance_date,
        'debit_account_code': debit_account_code,
        'description': f'垫付-{uuid.uuid4().hex[:6]}',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    return {'id': body['entity_id'], 'advance_no': body['data']['advance_no']}


def _account_balance(db, account_id, code) -> Decimal:
    """总账某科目的累计借-贷余额（与台账 4001 期末余额同一读法：按科目码前缀累计）。"""
    ledger = db.query(Ledger).join(
        models.Account, Ledger.code == models.Account.code
    ).filter(models.Account.id == account_id).one()
    rows = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(LedgerAccount.ledger_id == ledger.id,
                LedgerAccount.code.like(f"{code}%"))
        .all()
    )
    return sum((_d(debit) - _d(credit) for debit, credit in rows), Decimal("0")).quantize(
        Decimal("0.01"))


def _seed_product_with_stock(db, quantity=10):
    """一个有采购分类、有库存的商品（领用出库用）。"""
    from engine_inventory import InventoryEngine
    from enums import OrderStatus
    from models import PurchaseItem, PurchaseOrder
    from account_codes import RAW_MATERIALS
    from tests.factories import make_product

    product = make_product(db, 1, purchase_price=Decimal("999"), sale_price=Decimal("888"))
    order = PurchaseOrder(
        account_id=1,
        order_no=f"PO-{uuid.uuid4().hex[:8]}",
        inventory_account_code_l3=RAW_MATERIALS,
        status=OrderStatus.COMPLETED,
        purchase_date_l1=datetime(2026, 6, 1),
    )
    db.add(order)
    db.flush()
    db.add(PurchaseItem(
        order_id=order.id, product_id=product.id, quantity_l1=quantity,
        unit_price_l1=Decimal("10"), tax_rate_l1=Decimal("0.13"),
        total_price_l1=(Decimal(str(quantity)) * Decimal("10")).quantize(Decimal("0.01")),
    ))
    db.flush()
    InventoryEngine(db).inbound(
        1, product.id, quantity, Decimal("10"), "purchase", 101,
        move_date=datetime(2026, 6, 1))
    db.commit()
    return product


# ═══════════════════════════════════════════════════════════
# 1. 归集行明细台账
# ═══════════════════════════════════════════════════════════

class TestProjectCostEntryLedger:

    def test_lists_rows_per_project_with_transfer_flag(self, db, client):
        """多项目：A 的归集行不出现在 B 的台账里；结转后 transferred 与批次号跟随。"""
        project_a = _project(client, f'台账项目A-{uuid.uuid4().hex[:6]}')
        project_b = _project(client, f'台账项目B-{uuid.uuid4().hex[:6]}')
        entry_1 = _outsource(client, project_a, '100.00', '2026-06-10')
        entry_2 = _outsource(client, project_a, '50.00', '2026-07-10')
        _outsource(client, project_b, '700.00', '2026-06-20')

        response = client.get(f'/api/projects/{project_a}/cost-entries', headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['project_id'] == project_a
        assert [row['id'] for row in body['items']] == [entry_1, entry_2]
        assert all(row['transferred'] is False for row in body['items'])
        assert _exact(body['totals']['collected_total']) == Decimal('150.00')
        assert _exact(body['totals']['unclosed_amount']) == Decimal('150.00')

        transfer = client.post('/api/projects/transfers', json={
            'project_id': project_a, 'transfer_date': '2026-07-31',
            'entry_ids': [entry_1]}, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text
        transfer_id = transfer.json()['entity_id']

        rows = client.get(f'/api/projects/{project_a}/cost-entries',
                          headers=HEADERS).json()['items']
        by_id = {row['id']: row for row in rows}
        assert by_id[entry_1]['transferred'] is True
        assert by_id[entry_1]['transfer_id'] == transfer_id
        assert by_id[entry_2]['transferred'] is False
        assert by_id[entry_2]['transfer_id'] is None
        assert _exact(by_id[entry_1]['amount']) == Decimal('100.00')

    def test_rows_show_source_document_and_business_date(self, db, client):
        """来源引用类型与标识成对，凭证日期随行给出（跨期台账看得见月份）。"""
        product = _seed_product_with_stock(db, quantity=10)
        project = _project(client, f'领用台账-{uuid.uuid4().hex[:6]}')
        issue = client.post('/api/projects/issues', json={
            'project_id': project, 'product_id': product.id, 'quantity': 3,
            'issue_date': '2026-06-05'}, headers=HEADERS)
        assert issue.status_code == 200, issue.text

        rows = client.get(f'/api/projects/{project}/cost-entries',
                          headers=HEADERS).json()['items']
        assert len(rows) == 1
        row = rows[0]
        assert row['source']['source_type'] == EntityType.PROJECT_ISSUE.value
        assert row['source']['source_id']  # 标识非空，能查回出库流水
        assert row['source_label'].startswith('项目领用出库')
        assert row['voucher_date'] == '2026-06-05'
        assert _exact(row['amount']) == Decimal('30.00')

    def test_untransferred_filter(self, db, client):
        project = _project(client, f'过滤台账-{uuid.uuid4().hex[:6]}')
        first = _outsource(client, project, '20.00', '2026-06-10')
        second = _outsource(client, project, '30.00', '2026-06-11')
        transfer = client.post('/api/projects/transfers', json={
            'project_id': project, 'transfer_date': '2026-06-30'}, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text

        unclosed = client.get(f'/api/projects/{project}/cost-entries',
                              params={'transferred': False}, headers=HEADERS).json()
        assert unclosed['items'] == []
        # 整项目结转把两行都吃掉了，未结转筛选为空但合计仍是项目级的真实数字
        assert _exact(unclosed['totals']['collected_total']) == Decimal('50.00')
        assert _exact(unclosed['totals']['transferred_total']) == Decimal('50.00')
        assert first != second

    def test_unknown_project_returns_404(self, client):
        response = client.get('/api/projects/999999/cost-entries', headers=HEADERS)
        assert response.status_code == 404, response.text
        assert _error(response)['code'] == 'PROJECT_NOT_FOUND'


# ═══════════════════════════════════════════════════════════
# 2. 结转批次台账 + 4001 期末余额拆分
# ═══════════════════════════════════════════════════════════

class TestProjectTransferLedger:

    def test_batches_show_entries_and_balance_split(self, db, client):
        """批次呈现"哪批结转了哪些行"；余额块给出归集合计/已结转/未结转 + 总账 4001 余额拆分。"""
        project_a = _project(client, f'结转台账A-{uuid.uuid4().hex[:6]}')
        project_b = _project(client, f'结转台账B-{uuid.uuid4().hex[:6]}')
        a_entry_1 = _outsource(client, project_a, '100.00', '2026-06-10')
        a_entry_2 = _outsource(client, project_a, '60.00', '2026-07-05')
        b_entry = _outsource(client, project_b, '700.00', '2026-06-20')

        first = client.post('/api/projects/transfers', json={
            'project_id': project_a, 'transfer_date': '2026-06-30',
            'entry_ids': [a_entry_1]}, headers=HEADERS)
        assert first.status_code == 200, first.text
        first_batch = first.json()['entity_id']

        response = client.get(f'/api/projects/{project_a}/transfers', headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['total'] == 1
        batch = body['items'][0]
        assert batch['id'] == first_batch
        assert batch['status'] == 'posted'
        assert batch['transfer_date'] == '2026-06-30'
        assert _exact(batch['amount']) == Decimal('100.00')
        assert batch['entry_count'] == 1
        assert [item['entry_id'] for item in batch['entries']] == [a_entry_1]
        assert _exact(batch['entries'][0]['amount']) == Decimal('100.00')

        balance = body['balance']
        assert _exact(balance['collected_total']) == Decimal('160.00')
        assert _exact(balance['transferred_total']) == Decimal('100.00')
        assert _exact(balance['unclosed_amount']) == Decimal('60.00')

        production_cost = balance['production_cost']
        assert production_cost['account_code'] == PRODUCTION_COST
        # 总账 4001 期末借方余额 = 全账本各项目未结转之和（台账与书证同口径，可逐分核对）
        split = {row['project_id']: row for row in production_cost['by_project']}
        assert _exact(split[project_a]['unclosed_amount']) == Decimal('60.00')
        assert _exact(split[project_b]['unclosed_amount']) == Decimal('700.00')
        split_sum = sum((Decimal(str(row['unclosed_amount']))
                         for row in production_cost['by_project']), Decimal('0'))
        assert _exact(production_cost['closing_debit_balance']) == split_sum
        assert _exact(split_sum) >= Decimal('760.00')

        # 第二批次把剩下的 a_entry_2 结完：跨期（6 月归集、7 月结转）后未结转归零
        second = client.post('/api/projects/transfers', json={
            'project_id': project_a, 'transfer_date': '2026-07-31'}, headers=HEADERS)
        assert second.status_code == 200, second.text
        body = client.get(f'/api/projects/{project_a}/transfers', headers=HEADERS).json()
        assert [item['entry_id'] for item in body['items'][1]['entries']] == [a_entry_2]
        assert _exact(body['balance']['unclosed_amount']) == Decimal('0.00')
        assert _exact(body['balance']['transferred_total']) == Decimal('160.00')
        after = body['balance']['production_cost']
        assert _exact({row['project_id']: row for row in after['by_project']}[project_a]
                      ['unclosed_amount']) == Decimal('0.00')
        assert _exact(after['closing_debit_balance']) == sum(
            (Decimal(str(row['unclosed_amount']))
             for row in after['by_project']), Decimal('0'))

    def test_reversed_batch_stays_visible_and_counts_as_unclosed(self, db, client):
        """红冲批次不删不藏：台账仍列出（status=reversed），其行回到未结转。"""
        project = _project(client, f'红冲台账-{uuid.uuid4().hex[:6]}')
        entry_id = _outsource(client, project, '120.00', '2026-06-10')
        transfer = client.post('/api/projects/transfers', json={
            'project_id': project, 'transfer_date': '2026-06-30'}, headers=HEADERS)
        batch_id = transfer.json()['entity_id']

        reversal = client.post('/api/projects/transfers/reverse',
                               json={'transfer_id': batch_id}, headers=HEADERS)
        assert reversal.status_code == 200, reversal.text

        body = client.get(f'/api/projects/{project}/transfers', headers=HEADERS).json()
        assert [row['status'] for row in body['items']] == ['reversed']
        assert _exact(body['balance']['transferred_total']) == Decimal('0.00')
        assert _exact(body['balance']['unclosed_amount']) == Decimal('120.00')

        rows = client.get(f'/api/projects/{project}/cost-entries', headers=HEADERS).json()['items']
        assert rows[0]['transferred'] is False
        assert rows[0]['transfer_id'] is None


# ═══════════════════════════════════════════════════════════
# 3. 个人垫付 2241 归集线
# ═══════════════════════════════════════════════════════════

class TestPersonalAdvanceCollection:

    def test_entry_reuses_advance_voucher_without_second_posting(self, db, client):
        """引用垫付单：金额取垫付单、凭证沿用、不新增凭证，2241 与 4001 余额只动一次。"""
        project = _project(client, f'垫付归集-{uuid.uuid4().hex[:6]}')
        payable_before = _account_balance(db, 1, OTHER_PAYABLES)
        cost_before = _account_balance(db, 1, PRODUCTION_COST)

        advance = _advance(client, '5387.00', '2026-06-05')
        db.expire_all()
        assert _account_balance(db, 1, OTHER_PAYABLES) == payable_before - Decimal('5387.00')
        assert _account_balance(db, 1, PRODUCTION_COST) == cost_before + Decimal('5387.00')

        vouchers_before = db.query(AccountMove).count()
        created = client.post('/api/projects/cost-entries', json={
            'project_id': project,
            'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'],
            'entry_date': '2026-06-05',
            'notes': '联通硬件由老板垫付',
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        body = created.json()
        assert _exact(body['data']['amount']) == Decimal('5387.00')
        assert body['data']['personal_advance_no'] == advance['advance_no']

        db.expire_all()
        entry = db.query(ProjectCostEntry).filter_by(id=body['entity_id']).one()
        assert _exact(entry.amount_l1) == Decimal('5387.00')
        assert entry.source_type == EntityType.PERSONAL_ADVANCE.value
        assert entry.source_id == advance['id']
        assert db.query(AccountMove).count() == vouchers_before, '归集行不得新增凭证'
        advance_voucher = db.query(AccountMove).filter_by(
            source_type=EntityType.PERSONAL_ADVANCE.value, source_id=advance['id'],
            is_reversal=False).one()
        assert entry.voucher_ref == advance_voucher.id
        # 同一笔支出不过两遍账：4001 与 2241 的余额都停在垫付单那一次
        assert _account_balance(db, 1, OTHER_PAYABLES) == payable_before - Decimal('5387.00')
        assert _account_balance(db, 1, PRODUCTION_COST) == cost_before + Decimal('5387.00')

        rows = client.get(f'/api/projects/{project}/cost-entries', headers=HEADERS).json()['items']
        assert rows[0]['advance_no'] == advance['advance_no']
        assert advance['advance_no'] in rows[0]['source_label']
        assert rows[0]['source']['source_type'] == EntityType.PERSONAL_ADVANCE.value

    def test_transfer_after_advance_collection_closes_4001(self, db, client):
        """报表侧口径：垫付归集进 4001 后结转回 6401，4001 余额落回原处、2241 仍挂着。"""
        project = _project(client, f'垫付结转-{uuid.uuid4().hex[:6]}')
        payable_before = _account_balance(db, 1, OTHER_PAYABLES)
        cost_before = _account_balance(db, 1, PRODUCTION_COST)

        advance = _advance(client, '1500.00', '2026-06-06')
        created = client.post('/api/projects/cost-entries', json={
            'project_id': project,
            'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'],
            'entry_date': '2026-06-06',
        }, headers=HEADERS)
        assert created.status_code == 200, created.text

        db.expire_all()
        body = client.get(f'/api/projects/{project}/transfers', headers=HEADERS).json()
        assert _exact(body['balance']['unclosed_amount']) == Decimal('1500.00')
        # 台账给的 4001 期末余额与总账读数逐分相同（不是另算一套）
        assert _exact(body['balance']['production_cost']['closing_debit_balance']) \
            == _account_balance(db, 1, PRODUCTION_COST)
        assert _account_balance(db, 1, PRODUCTION_COST) == cost_before + Decimal('1500.00')

        transfer = client.post('/api/projects/transfers', json={
            'project_id': project, 'transfer_date': '2026-06-30'}, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text

        db.expire_all()
        body = client.get(f'/api/projects/{project}/transfers', headers=HEADERS).json()
        assert _exact(body['balance']['transferred_total']) == Decimal('1500.00')
        assert _account_balance(db, 1, PRODUCTION_COST) == cost_before
        assert _exact(body['balance']['production_cost']['closing_debit_balance']) \
            == _account_balance(db, 1, PRODUCTION_COST)
        # 结转只动 4001/6401，个人垫付的 2241 负债还在
        assert _account_balance(db, 1, OTHER_PAYABLES) == payable_before - Decimal('1500.00')

    def test_duplicate_advance_reference_is_refused(self, db, client):
        """同一张垫付单只能归集一次（防双重计成本）。"""
        project = _project(client, f'重复垫付-{uuid.uuid4().hex[:6]}')
        advance = _advance(client, '200.00', '2026-06-07')
        first = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-07'}, headers=HEADERS)
        assert first.status_code == 200, first.text
        vouchers_after_first = db.query(AccountMove).count()

        again = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-07'}, headers=HEADERS)
        assert again.status_code == 409, again.text
        error = _error(again)
        assert error['code'] == 'PROJECT_COST_SOURCE_COLLECTED', error
        assert '个人垫付单' in error['message'], error
        assert db.query(AccountMove).count() == vouchers_after_first

    def test_wrong_debit_account_is_refused(self, db, client):
        """借方不是 4001 的垫付单不能被归集行引用。"""
        project = _project(client, f'错科目垫付-{uuid.uuid4().hex[:6]}')
        advance = _advance(client, '99.00', '2026-06-08', debit_account_code='6601')

        response = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-08'}, headers=HEADERS)
        assert response.status_code == 409, response.text
        error = _error(response)
        assert error['code'] == 'PROJECT_ADVANCE_NOT_COLLECTABLE', error
        assert '6601' in error['message'] and PRODUCTION_COST in error['message'], error

    def test_declared_amount_must_match_advance(self, db, client):
        """金额从垫付单取：显式声明与垫付单不一致就拒绝，不按比例拆、不凑数。"""
        project = _project(client, f'垫付金额不符-{uuid.uuid4().hex[:6]}')
        advance = _advance(client, '300.00', '2026-06-09')

        response = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'amount': '250.00',
            'entry_date': '2026-06-09'}, headers=HEADERS)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error['code'] == 'PROJECT_ADVANCE_AMOUNT_MISMATCH', error
        assert '300.00' in error['message'] and '250.00' in error['message'], error

    def test_channel_and_withholding_are_rejected_on_advance_path(self, db, client):
        """垫付线不再表态贷方通道，也不在这里代扣个税（凭证已经由垫付单过完）。"""
        project = _project(client, f'垫付带通道-{uuid.uuid4().hex[:6]}')
        advance = _advance(client, '120.00', '2026-06-10')

        with_channel = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-10',
            'channel': 'cash'}, headers=HEADERS)
        assert with_channel.status_code == 422, with_channel.text

        with_tax = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-10',
            'withholding_tax_amount': '10.00'}, headers=HEADERS)
        assert with_tax.status_code == 422, with_tax.text
        assert _error(with_tax)['code'] == 'PROJECT_LABOR_WITHHOLDING_INVALID', _error(with_tax)

        entries = db.query(ProjectCostEntry).filter_by(project_id=project).count()
        assert entries == 0

    def test_missing_channel_on_normal_path_asks_for_channel(self, client):
        """回归：没引用垫付单又漏了通道 → 仍是 PROJECT_COST_CHANNEL_INVALID 并给合法值清单。"""
        project = _project(client, f'漏通道-{uuid.uuid4().hex[:6]}')
        response = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'amount': '10.00', 'entry_date': '2026-06-10'}, headers=HEADERS)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error['code'] == 'PROJECT_COST_CHANNEL_INVALID', error
        assert 'payable' in error['message'] and '未提供' in error['message'], error

    def test_collected_advance_cannot_be_reversed(self, db, client):
        """归集行沿用垫付凭证后，直接冲红垫付单会把 4001 冲走而台账仍计未结转 → 必须先拒绝。"""
        project_name = f'垫付冲红护栏-{uuid.uuid4().hex[:6]}'
        project = _project(client, project_name)
        advance = _advance(client, '1200.00', '2026-06-11')
        created = client.post('/api/projects/cost-entries', json={
            'project_id': project, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
            'personal_advance_id': advance['id'], 'entry_date': '2026-06-11'}, headers=HEADERS)
        assert created.status_code == 200, created.text

        db.expire_all()
        vouchers_before = db.query(AccountMove).count()
        cost_before = _account_balance(db, 1, PRODUCTION_COST)

        reversal = client.post(f"/api/personal-advances/{advance['id']}/reverse",
                               headers=HEADERS)
        assert reversal.status_code == 409, reversal.text
        error = _error(reversal)
        assert error['code'] == 'PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE', error
        assert advance['advance_no'] in error['message'], error
        assert project_name in error['message'], error

        db.expire_all()
        assert db.query(PersonalAdvance).filter_by(id=advance['id']).one().is_reversed is False
        assert db.query(AccountMove).count() == vouchers_before, '被拒绝的冲红不得产生红冲凭证'
        assert _account_balance(db, 1, PRODUCTION_COST) == cost_before

        # 未被引用的垫付单仍可正常冲红（护栏只拦归集过的）
        other = _advance(client, '60.00', '2026-06-12')
        untouched = client.post(f"/api/personal-advances/{other['id']}/reverse", headers=HEADERS)
        assert untouched.status_code == 200, untouched.text
