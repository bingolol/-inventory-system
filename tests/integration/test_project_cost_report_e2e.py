"""#166/#165 端到端报表用例：项目成本归集 → 完工结转 → 报表数。

既有 #165/#166 用例只验到"结转凭证借 6401/贷 4001 + 报表行按 6401 取数、报表代码零改动"，
本文件补上缺的那一层：整条业务链（采购入存货 → 项目领用 → 外包归集 → 完工结转）
在一张测试里跑通，断的是公开报表入口
`GET /api/financial-reports/cwbb-xqykjzz`（会小企01/02表）渲染出来的行金额。
覆盖：结转前/结转后、红冲回落、跨期属期、部分批次、月结不误结转 4001，
并逐条钉住 BS 恒等式与"归集台账 = 总账 4001 = 报表行"三处逐分相等。

口径来自 docs/adr/0007-项目成本归集两条线.md：
- 采购：小规模纳税人含税全额入 1403 原材料（借 1403 / 贷 2202）；
- 领用：借 4001 生产成本 / 贷 1403，金额取库存移动加权实际成本；
- 外包：借 4001 / 贷 2202（不经过存货）；
- 结转：借 6401 主营业务成本 / 贷 4001，金额 = 本批次未结转归集合计；
- 未完工时 4001 借方余额在资产负债表「存货」（第9行）与「在产品」（第11行）列示，
  且 4001 不在月结损益结转清单内。
"""
import uuid
from decimal import Decimal

from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from enums import ProjectCostEntryType, ProjectStatus
from models import Account, Project, ProjectCostEntry
from models_finance import AccountMoveLine, Ledger, LedgerAccount
from tests.factories import api_create_product, api_create_supplier
from tests.helpers import headers

ACCOUNT_ID = 1

# 会小企01表行次：9 存货、10 其中：原材料、11 在产品、12 库存商品、13 周转材料、
# 30 资产合计、33 应付账款、47 负债合计、51 未分配利润、52 所有者权益合计、53 负债和所有者权益总计
BS_INVENTORY = 9
BS_RAW_MATERIALS = 10
BS_WORK_IN_PROGRESS = 11
BS_FINISHED_GOODS = 12
BS_TURNOVER_MATERIALS = 13
BS_TOTAL_ASSETS = 30
BS_ACCOUNTS_PAYABLE = 33
BS_TOTAL_LIABILITIES = 47
BS_RETAINED_EARNINGS = 51
BS_TOTAL_EQUITY = 52
BS_TOTAL_LIABILITIES_AND_EQUITY = 53

# 会小企02表行次：1 营业收入、2 减：营业成本、32 四、净利润
IS_REVENUE = 1
IS_COST_OF_GOODS_SOLD = 2
IS_NET_PROFIT = 32

JUNE = '2026-06-30'
JULY = '2026-07-31'

# 本文件的金额全部来自这些常量，逐分写进断言
PURCHASE_QUANTITY = 10
PURCHASE_UNIT_PRICE = '200.00'
PURCHASE_TOTAL = Decimal('2000.00')
ISSUE_QUANTITY = 3
ISSUE_COST = Decimal('600.00')            # 移动加权 200.00 × 3
OUTSOURCE_AMOUNT = Decimal('1500.00')
COLLECTED_TOTAL = ISSUE_COST + OUTSOURCE_AMOUNT   # 2100.00 归集合计
RAW_MATERIALS_LEFT = PURCHASE_TOTAL - ISSUE_COST   # 1400.00 原材料余额
# 存货行（第9行）= 未领用原材料 + 未完工归集（4001 借方余额并入存货类，ADR-0007）
INVENTORY_WHILE_UNCLOSED = RAW_MATERIALS_LEFT + COLLECTED_TOTAL      # 3500.00
INVENTORY_AFTER_PARTIAL = RAW_MATERIALS_LEFT + ISSUE_COST            # 2000.00


def _exact(value):
    """报表 JSON 里的金额（float）转 Decimal，避免二进制浮点比较。"""
    return Decimal('0') if value is None else Decimal(str(value))


def _sum_exact(*values):
    total = Decimal('0')
    for value in values:
        total += _exact(value)
    return total


def _report(client, date):
    """走公开报表入口取整张会小企01/02表，返回按行次索引的两张表。"""
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'monthly', 'date': date},
                          headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    balance_sheet = {row['line_no']: row for row in data['balance_sheet']}
    income_statement = {row['line_no']: row for row in data['income_statement']}
    return balance_sheet, income_statement, data


def _purchase_materials(client, product_id):
    """真实采购链路：10 件 × 200.00 含税全额入 1403 原材料，贷应付账款（未付款）。"""
    supplier_id, _ = api_create_supplier(client, headers(), name=f'项目硬件供应商')
    uploaded = client.post('/api/intakes/upload', files={
        'file': (f'{product_id}.pdf', b'%PDF-' + str(product_id).encode(), 'application/pdf')},
        headers=headers())
    assert uploaded.status_code == 200, uploaded.text
    intake_id = uploaded.json()['id']
    draft = client.patch(f'/api/intakes/{intake_id}', json={

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'PROJECT-COST-{product_id}', 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '项目硬件供应商', 'issue_date': '2026-06-04',
        'tax_rate': '0', 'amount_with_tax': str(PURCHASE_TOTAL), 'tax_amount': '0'},
        headers=headers())
    assert draft.status_code == 200, draft.text
    base = f'/api/intakes/{intake_id}/business'
    facts = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-06-05',
        'delivery_completed': True, 'partner_id': supplier_id,
        'amount_with_tax': str(PURCHASE_TOTAL), 'tax_amount': '0', 'input_tax_deducted': False,
        'items': [{'product_id': product_id, 'quantity': PURCHASE_QUANTITY,
                   'unit_price': PURCHASE_UNIT_PRICE, 'tax_rate': '0'}],
        'settlement': 'unpaid'}}, headers=headers())
    assert facts.status_code == 200, facts.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    executed = client.post(base + '/execute',
                           json={'preview_token': preview['preview_token']}, headers=headers())
    assert executed.status_code == 200, executed.text
    assert executed.json()['status'] == 'executed', executed.text


def _new_project(db):
    project = Project(account_id=ACCOUNT_ID, name=f'报表端到端项目-{uuid.uuid4().hex[:8]}',
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.commit()
    return project


def _seed_chain(client, db):
    """跑通归集前置：采购入存货 → 项目领用 600.00 → 外包归集 1500.00。

    返回 (project_id, issue_entry_id, outsource_entry_id)。
    """
    product_id, _ = api_create_product(client, headers(), name='项目硬件-摄像头')
    _purchase_materials(client, product_id)

    project = _new_project(db)
    issue = client.post('/api/projects/issues', json={
        'project_id': project.id, 'product_id': product_id,
        'quantity': ISSUE_QUANTITY, 'issue_date': '2026-06-08'}, headers=headers())
    assert issue.status_code == 200, issue.text
    assert _exact(issue.json()['data']['amount']) == ISSUE_COST, issue.text

    outsource = client.post('/api/projects/cost-entries', json={
        "withholding_tax_amount": 0,
        'project_id': project.id, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
        'amount': str(OUTSOURCE_AMOUNT), 'entry_date': '2026-06-12',
        'channel': 'payable'}, headers=headers())
    assert outsource.status_code == 200, outsource.text
    return project.id, issue.json()['entity_id'], outsource.json()['entity_id']


def _transfer(client, project_id, transfer_date, entry_ids=None):
    payload = {'project_id': project_id, 'transfer_date': transfer_date}
    if entry_ids is not None:
        payload['entry_ids'] = entry_ids
    response = client.post('/api/projects/transfers', json=payload, headers=headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['success'] is True, response.text
    return body


def _ledger_balance(db, code):
    """总账口径：本账套账簿里某科目（含子科目）的累计借-贷净额，与报表行逐分对账。"""
    account = db.query(Account).filter(Account.id == ACCOUNT_ID).one()
    ledger_id = db.query(Ledger).filter(Ledger.code == account.code).one().id
    rows = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.ledger_id == ledger_id,
                LedgerAccount.code.like(f'{code}%')).all()
    )
    return sum(((Decimal(str(debit or 0)) - Decimal(str(credit or 0)))
                for debit, credit in rows), Decimal('0'))


def _collected_amount(db, project_id):
    """归集台账口径：本项目全部归集行金额合计（结转命令的真相源）。"""
    entries = db.query(ProjectCostEntry).filter_by(
        account_id=ACCOUNT_ID, project_id=project_id).all()
    return sum((Decimal(str(entry.amount_l1)) for entry in entries), Decimal('0'))


def _assert_inventory_breakdown(balance_sheet, column='end'):
    """存货行（第9行）= 原材料 + 在产品 + 库存商品 + 周转材料，逐分相等。"""
    breakdown = _sum_exact(
        balance_sheet[BS_RAW_MATERIALS][f'{column}_amount'],
        balance_sheet[BS_WORK_IN_PROGRESS][f'{column}_amount'],
        balance_sheet[BS_FINISHED_GOODS][f'{column}_amount'],
        balance_sheet[BS_TURNOVER_MATERIALS][f'{column}_amount'],
    )
    assert _exact(balance_sheet[BS_INVENTORY][f'{column}_amount']) == breakdown
    return breakdown


def _assert_balance_identity(balance_sheet):
    """BS 恒等式：资产合计 = 负债合计 + 所有者权益合计 = 负债和所有者权益总计。"""
    assets = _exact(balance_sheet[BS_TOTAL_ASSETS]['end_amount'])
    liabilities = _exact(balance_sheet[BS_TOTAL_LIABILITIES]['end_amount'])
    equity = _exact(balance_sheet[BS_TOTAL_EQUITY]['end_amount'])
    total = _exact(balance_sheet[BS_TOTAL_LIABILITIES_AND_EQUITY]['end_amount'])
    assert assets == liabilities + equity == total
    return assets


def test_unclosed_project_cost_sits_in_work_in_progress_not_in_cogs(client, db):
    """结转前：营业成本为 0，归集合计逐分落在「在产品」，并含在「存货」里。"""
    project_id, _issue_id, _outsource_id = _seed_chain(client, db)

    balance_sheet, income_statement, data = _report(client, JUNE)

    # 利润表：未结转 → 营业成本本期/本年累计都是 0
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['period_amount']) == Decimal('0.00')
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == Decimal('0.00')
    assert _exact(income_statement[IS_REVENUE]['period_amount']) == Decimal('0.00')

    # 三处金额逐分相等：归集台账合计 = 总账 4001 借方净额 = 报表「在产品」行
    assert _collected_amount(db, project_id) == COLLECTED_TOTAL
    assert _ledger_balance(db, PRODUCTION_COST) == COLLECTED_TOTAL
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == COLLECTED_TOTAL

    assert _exact(balance_sheet[BS_RAW_MATERIALS]['end_amount']) == RAW_MATERIALS_LEFT
    assert _exact(balance_sheet[BS_FINISHED_GOODS]['end_amount']) == Decimal('0.00')
    assert _assert_inventory_breakdown(balance_sheet) == INVENTORY_WHILE_UNCLOSED
    assert _exact(balance_sheet[BS_INVENTORY]['end_amount']) == INVENTORY_WHILE_UNCLOSED

    # 年初数不受本期业务影响；资产 = 负债 + 权益
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['start_amount']) == Decimal('0.00')
    assert _exact(balance_sheet[BS_ACCOUNTS_PAYABLE]['end_amount']) == PURCHASE_TOTAL + OUTSOURCE_AMOUNT
    assert _assert_balance_identity(balance_sheet) == INVENTORY_WHILE_UNCLOSED

    # 归集额是报表已确认取值，不是"待确认"；整张报表无缺依据的行
    assert balance_sheet[BS_WORK_IN_PROGRESS]['end_status'] == 'known'
    assert balance_sheet[BS_RAW_MATERIALS]['end_status'] == 'known'
    assert data['precheck']['ready'] is True, data['precheck']


def test_completed_transfer_moves_collected_cost_into_income_statement(client, db):
    """结转后：利润表营业成本 = 归集合计，「在产品」回落为 0，BS 仍平衡。"""
    project_id, _issue_id, _outsource_id = _seed_chain(client, db)

    batch = _transfer(client, project_id, '2026-06-30')
    assert _exact(batch['data']['amount']) == COLLECTED_TOTAL, batch

    balance_sheet, income_statement, _data = _report(client, JUNE)

    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['period_amount']) == COLLECTED_TOTAL
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == COLLECTED_TOTAL
    assert _exact(income_statement[IS_NET_PROFIT]['period_amount']) == -COLLECTED_TOTAL

    # 结转后 4001 借方净额归 0，6401 借方净额 = 报表「减：营业成本」行 = 归集合计
    assert _ledger_balance(db, PRODUCTION_COST) == Decimal('0.00')
    assert _ledger_balance(db, MAIN_BUSINESS_COST) == COLLECTED_TOTAL

    # 4001 期末借方余额归 0 → 在产品行回落，存货只剩未领用的原材料
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')
    assert _exact(balance_sheet[BS_INVENTORY]['end_amount']) == RAW_MATERIALS_LEFT
    assert _assert_inventory_breakdown(balance_sheet) == RAW_MATERIALS_LEFT

    assert _exact(balance_sheet[BS_RETAINED_EARNINGS]['end_amount']) == -COLLECTED_TOTAL
    assert _assert_balance_identity(balance_sheet) == RAW_MATERIALS_LEFT


def test_transfer_in_next_period_reports_cost_in_transfer_period(client, db):
    """跨期不变式：6 月归集、7 月结转 → 成本落在结转那一期，6 月报表不追溯。"""
    project_id, _issue_id, _outsource_id = _seed_chain(client, db)

    before_june, before_income, _data = _report(client, JUNE)
    assert _exact(before_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == Decimal('0.00')
    assert _exact(before_june[BS_WORK_IN_PROGRESS]['end_amount']) == COLLECTED_TOTAL

    _transfer(client, project_id, '2026-07-15')

    june_sheet, june_income, _data = _report(client, JUNE)
    assert _exact(june_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == Decimal('0.00')
    assert _exact(june_income[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == Decimal('0.00')
    # 资产负债表按 6-30 截止，7 月的结转凭证不得倒灌进 6 月
    assert _exact(june_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == COLLECTED_TOTAL
    assert _exact(june_sheet[BS_INVENTORY]['end_amount']) == INVENTORY_WHILE_UNCLOSED
    assert _assert_balance_identity(june_sheet) == INVENTORY_WHILE_UNCLOSED

    july_sheet, july_income, _data = _report(client, JULY)
    assert _exact(july_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == COLLECTED_TOTAL
    assert _exact(july_income[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == COLLECTED_TOTAL
    assert _exact(july_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')
    assert _exact(july_sheet[BS_INVENTORY]['end_amount']) == RAW_MATERIALS_LEFT
    assert _assert_balance_identity(july_sheet) == RAW_MATERIALS_LEFT


def test_partial_batch_transfer_reports_only_transferred_amount(client, db):
    """部分批次结转：只勾外包行 → 营业成本 = 1500.00，剩余 600.00 仍在产品/存货。"""
    project_id, issue_entry_id, outsource_entry_id = _seed_chain(client, db)

    batch = _transfer(client, project_id, '2026-06-30', entry_ids=[outsource_entry_id])
    assert _exact(batch['data']['amount']) == OUTSOURCE_AMOUNT, batch

    balance_sheet, income_statement, _data = _report(client, JUNE)
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['period_amount']) == OUTSOURCE_AMOUNT
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == OUTSOURCE_AMOUNT
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == ISSUE_COST
    assert _exact(balance_sheet[BS_INVENTORY]['end_amount']) == INVENTORY_AFTER_PARTIAL
    assert _assert_inventory_breakdown(balance_sheet) == INVENTORY_AFTER_PARTIAL
    assert _assert_balance_identity(balance_sheet) == INVENTORY_AFTER_PARTIAL

    # 剩余领用行随后结转 → 本年累计营业成本补齐为归集合计
    _transfer(client, project_id, '2026-07-20', entry_ids=[issue_entry_id])

    july_sheet, july_income, _data = _report(client, JULY)
    assert _exact(july_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == ISSUE_COST
    assert _exact(july_income[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == COLLECTED_TOTAL
    assert _exact(july_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')
    assert _assert_balance_identity(july_sheet) == RAW_MATERIALS_LEFT


def test_reversed_transfer_report_returns_cost_to_work_in_progress(client, db):
    """红冲结转后报表回落：营业成本回到 0，「在产品」重新等于归集合计，BS 仍平衡。"""
    project_id, _issue_id, _outsource_id = _seed_chain(client, db)

    batch = _transfer(client, project_id, '2026-06-30')
    posted_sheet, posted_income, _data = _report(client, JUNE)
    assert _exact(posted_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == COLLECTED_TOTAL
    assert _exact(posted_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')

    reversal = client.post('/api/projects/transfers/reverse',
                           json={'transfer_id': batch['entity_id']}, headers=headers())
    assert reversal.status_code == 200, reversal.text
    assert reversal.json()['data']['status'] == 'reversed'

    after_sheet, after_income, _data = _report(client, JUNE)
    assert _exact(after_income[IS_COST_OF_GOODS_SOLD]['period_amount']) == Decimal('0.00')
    assert _exact(after_income[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == Decimal('0.00')
    assert _exact(after_income[IS_NET_PROFIT]['period_amount']) == Decimal('0.00')
    assert _exact(after_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == COLLECTED_TOTAL
    assert _exact(after_sheet[BS_INVENTORY]['end_amount']) == INVENTORY_WHILE_UNCLOSED
    assert _assert_balance_identity(after_sheet) == INVENTORY_WHILE_UNCLOSED

    # 红冲凭证在原凭证之上追加，总账回到归集状态：4001 借方净额恢复、6401 归 0
    assert _ledger_balance(db, PRODUCTION_COST) == COLLECTED_TOTAL
    assert _ledger_balance(db, MAIN_BUSINESS_COST) == Decimal('0.00')


def test_month_close_leaves_unclosed_production_cost_in_work_in_progress(client, db):
    """月结不结转 4001（ADR-0007 边界）：结账后在产品仍是归集合计，营业成本仍为 0。"""
    project_id, _issue_id, _outsource_id = _seed_chain(client, db)

    closed = client.post('/api/finance/month-close',
                         json={'period': '2026-06'}, headers=headers())
    assert closed.status_code == 200, closed.text
    unclosed = closed.json()['unclosed_projects']
    assert _exact(unclosed['total_unclosed']) == COLLECTED_TOTAL
    assert _exact(unclosed['production_cost_balance']) == COLLECTED_TOTAL

    balance_sheet, income_statement, _data = _report(client, JULY)
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['period_amount']) == Decimal('0.00')
    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == Decimal('0.00')
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == COLLECTED_TOTAL
    assert _assert_inventory_breakdown(balance_sheet) == INVENTORY_WHILE_UNCLOSED
    assert _assert_balance_identity(balance_sheet) == INVENTORY_WHILE_UNCLOSED
    # 月结没有将 4001 结平：总账 4001 借方净额仍是归集合计
    assert _ledger_balance(db, PRODUCTION_COST) == COLLECTED_TOTAL

    _transfer(client, project_id, '2026-07-31')

    after_sheet, after_income, _data = _report(client, JULY)
    assert _exact(after_income[IS_COST_OF_GOODS_SOLD]['cumulative_amount']) == COLLECTED_TOTAL
    assert _exact(after_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')
    assert _assert_balance_identity(after_sheet) == RAW_MATERIALS_LEFT
