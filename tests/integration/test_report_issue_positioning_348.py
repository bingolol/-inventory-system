"""#348 契约：底稿 issue 自带报表/行次/列定位，预检不再从文案反推。

生产方 cwbb_xqykjzz 每一处 issues.append 都必须声明 statement/line_no/column：
- 静态 AST 扫描钉住「一处都不能少」；
- 行为断言钉住「值与生产方 pending 行一致」。
行次口径（bigboss 2026-11-22 拍板）：警告挂 pending 行——财务费用明细挂
IS-19（其中：利息费用）、营业外收入明细挂 IS-23（其中：政府补助）、
营业外支出明细挂 IS-25（其中：坏账损失，25-28 首行）、税收滞纳金挂 IS-29。
不由底稿生产的 issue（business_readiness、负库存警告）走 ISSUE_TARGETS 回退。
"""
import ast
from datetime import date
from pathlib import Path

from helpers import make_headers
from tests.helpers import headers
from tests.integration.test_late_fee_report import _manual_move

HEADERS = make_headers(operator='user', account_id=1)
PRODUCER = Path(__file__).resolve().parents[2] / 'backend' / 'crud' / 'finance' / 'cwbb_xqykjzz.py'
REQUIRED_KEYS = ('code', 'item', 'message', 'statement', 'line_no', 'column')
ANCHOR = 'quarterly:2026-07-01:2026-09-30'


def _report(client, date_str='2026-09-30', account_headers=None):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': date_str},
                          headers=account_headers or HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _issues(report, code, item_contains=None):
    found = [item for item in report['precheck']['issues'] if item['code'] == code]
    if item_contains is not None:
        found = [item for item in found if item_contains in (item.get('item') or '')]
    assert found, f'期望存在 {code}（item 含 {item_contains!r}），实际：{report["precheck"]["issues"]}'
    return found


def _check_lines(client):
    response = client.get('/api/report-precheck', params={'anchor_key': ANCHOR}, headers=HEADERS)
    assert response.status_code == 200, response.text
    lines = {}
    for item in response.json()['checks']:
        lines.setdefault(item['check_code'], []).append(item['line_code'])
    return lines


def test_every_producer_append_declares_positioning_fields():
    tree = ast.parse(PRODUCER.read_text(encoding='utf-8'))
    appends = [node for node in ast.walk(tree)
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == 'append' and isinstance(node.func.value, ast.Name)
               and node.func.value.id == 'issues']
    assert len(appends) == 10, f'issues.append 应为 10 处，实际 {len(appends)}'
    for call in appends:
        assert call.args and isinstance(call.args[0], ast.Dict), ast.dump(call)
        keys = {key.value for key in call.args[0].keys}
        missing = [key for key in REQUIRED_KEYS if key not in keys]
        assert not missing, f'issues.append 缺定位键 {missing}'


def test_financial_expense_issue_points_at_pending_interest_line(client, db):
    entry = client.post('/api/cash-flows/transactions', json={'type': 'outflow', 'amount': '12.34',
        'flow_category': 'operating', 'transaction_date': '2026-07-10', 'counter_account_code': '6603'}, headers=HEADERS)
    assert entry.status_code == 200, entry.text
    issue = _issues(_report(client), 'financial_classification_missing')[0]
    assert issue['statement'] == 'income_statement'
    assert issue['line_no'] == 19, issue
    assert issue['column'] == 'period_amount'


def test_non_operating_income_issue_points_at_subsidy_line(client, db):
    _manual_move(db, [('6301', '0', '8.88'), ('2241', '8.88', '0')], move_date=date(2026, 8, 3))
    issue = _issues(_report(client), 'income_detail_classification_missing', '营业外收入明细')[0]
    assert issue['statement'] == 'income_statement'
    assert issue['line_no'] == 23, issue
    assert issue['column'] == 'period_amount'


def test_non_operating_expense_and_late_fee_issues_point_at_pending_lines(client, db):
    _manual_move(db, [('6701', '6.66', '0'), ('2241', '0', '6.66')], move_date=date(2026, 8, 3))
    report = _report(client)
    expense_issue = _issues(report, 'income_detail_classification_missing', '营业外支出明细')[0]
    assert expense_issue['statement'] == 'income_statement'
    assert expense_issue['line_no'] == 25, expense_issue
    assert expense_issue['column'] == 'period_amount'
    late_fee_issue = _issues(report, 'income_detail_classification_missing', '税收滞纳金')[0]
    assert late_fee_issue['line_no'] == 29, late_fee_issue


def test_expense_detail_issues_point_at_first_pending_subline(client, db):
    _manual_move(db, [('6601', '5.55', '0'), ('2241', '0', '5.55')], move_date=date(2026, 8, 3))
    _manual_move(db, [('6602', '7.77', '0'), ('2241', '0', '7.77')], move_date=date(2026, 8, 3))
    report = _report(client)
    admin = _issues(report, 'expense_detail_classification_missing', '管理费用')[0]
    assert admin['statement'] == 'income_statement'
    assert admin['line_no'] == 15, admin
    assert admin['column'] == 'period_amount'
    selling = _issues(report, 'expense_detail_classification_missing', '销售费用')[0]
    assert selling['line_no'] == 12, selling


def test_inventory_issue_carries_balance_sheet_position(client):
    opening = client.post('/api/opening-balances', json={
        "cash_balance": 0, "bank_balance": 0, "accounts_receivable": 0, "fixed_assets_original": 0,
        "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        'date': '2026-01-01', 'inventory_value': '113.00', 'paid_in_capital': '113.00',
    }, headers=HEADERS)
    assert opening.status_code == 200, opening.text
    report = _report(client)
    found = _issues(report, 'inventory_classification_missing')
    positions = {(item['item'][:2], item['statement'], item['line_no'], item['column']) for item in found}
    assert positions == {('期末', 'balance_sheet', 9, 'end_amount'),
                         ('年初', 'balance_sheet', 9, 'start_amount')}, positions


def test_ledger_missing_issue_declares_virtual_row(client):
    account = client.post('/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale',
        "urban_tax_rate_tier": 'city', 'name': '虚构待初始化公司348', 'code': 'REPORT-348-NO-LEDGER'},
        headers=headers())
    assert account.status_code == 200, account.text
    new_headers = make_headers(operator='user', account_id=account.json()['id'])
    report = _report(client, account_headers=new_headers)
    issue = _issues(report, 'ledger_missing')[0]
    assert issue['statement'] == 'balance_sheet'
    assert issue['line_no'] == 0, issue
    assert issue['column'] == 'end_amount'


def test_issue_checks_resolve_from_declared_fields_not_item_text(client, db):
    entry = client.post('/api/cash-flows/transactions', json={'type': 'outflow', 'amount': '12.34',
        'flow_category': 'operating', 'transaction_date': '2026-07-10', 'counter_account_code': '6603'}, headers=HEADERS)
    assert entry.status_code == 200, entry.text
    _manual_move(db, [('6701', '6.66', '0'), ('2241', '0', '6.66')], move_date=date(2026, 8, 3))
    lines = _check_lines(client)
    # 季报有本期/本年累计两个激活列，每列各出一条 issue，行次相同、列不同
    assert set(lines.get('financial_classification_missing') or []) == {'IS-19'}, lines
    assert set(lines.get('income_detail_classification_missing') or []) == {'IS-25', 'IS-29'}, lines


def test_non_producer_issue_codes_keep_fixed_mapping(client):
    from services.report_precheck import ISSUE_TARGETS, _issue_target
    assert ISSUE_TARGETS == {
        'missing_depreciation': ('income_statement', 0),
        'suspicious_source': ('balance_sheet', 9),
    }
    assert _issue_target({'code': 'missing_depreciation', 'item': '联想Q7显示器'}) == ('income_statement', 0)
    assert _issue_target({'code': 'suspicious_source', 'item': '疑似测试库存来源'}) == ('balance_sheet', 9)
    assert _issue_target({'code': 'negative_stock_excluded', 'item': '某商品库存'}) == ('balance_sheet', 0)
