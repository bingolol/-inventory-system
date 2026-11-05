"""#248 D2/D4：报表取数的两个「有数取不到/取到不敢说」缺陷。

D2 复现（先红后绿）：科目建 4-2-2 子科目、报表父行直接引用父编码时，
精确匹配取到空 → 行显示 0.00，而账面实际有数——用户看到的是错误的会计数字。
D4：净数量 ≤ 0 且 value ≠ 0 的商品被排除出存货估值时必须走显式警告通道，
过滤可留、静默不许留；没有警告输出的同路径视为未修。
"""
from datetime import datetime
from decimal import Decimal

from tests.helpers import headers
from tests.factories import api_create_product, ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move
from models import Product, StockMove
from models_finance import Ledger, LedgerAccount

H = headers()
SUB_GOODS_CODE = '140501'


def _seed_subaccount_goods_move(db, amount='120.75', move_date=datetime(2026, 9, 10)):
    """在 1405 下建 4-2-2 子科目 140501 并把库存全部记在子科目上（布置场景）。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    existing = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == SUB_GOODS_CODE).one_or_none()
    if existing is None:
        db.add(LedgerAccount(ledger_id=ledger.id, code=SUB_GOODS_CODE,
                             name='库存商品-虚构子目', account_type='asset', is_leaf=True))
        db.flush()
    post_manual_move(db, ledger.id, [(SUB_GOODS_CODE, Decimal(amount), Decimal('0'))], move_date)


def test_goods_booked_on_subaccount_still_shows_in_report_line(client, db):
    """140501 有数、父行 1405 直接引用：库存商品行必须取到 120.75，不得显示 0。"""
    _seed_subaccount_goods_move(db)
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    rows = {row['line_no']: row for row in response.json()['balance_sheet']}
    assert rows[12]['end_amount'] == 120.75, rows[12]
    assert rows[12]['end_sources'], '父行前缀聚合后应能列出子科目的凭证来源'


def test_inventory_total_aggregates_subaccount_component(client, db):
    """存货第9行与其中行同口径前缀聚合，勾稽 9 = 10+11+12+13 不被子科目打破。"""
    _seed_subaccount_goods_move(db)
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    rows = {row['line_no']: row for row in response.json()['balance_sheet']}
    assert rows[9]['end_amount'] == 120.75, rows[9]
    assert rows[30]['end_amount'] == 120.75, rows[30]


def test_double_entry_on_parent_and_subaccount_is_reported_separately(client, db):
    """父科目与子科目各自有独立过账时，前缀聚合是科目族合计，不漏任何一侧。"""
    _seed_subaccount_goods_move(db, amount='120.75')
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    post_manual_move(db, ledger.id, [('1405', Decimal('30.00'), Decimal('0'))],
                     datetime(2026, 9, 11))
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    rows = {row['line_no']: row for row in response.json()['balance_sheet']}
    assert rows[12]['end_amount'] == 150.75, rows[12]


def test_reconciliation_paths_stay_aligned_with_subaccounts(client, db):
    """前缀聚合（#248 D2）后，两条对账路径与引擎同口径：子科目场景不比出假差异，
    第四态底稿行不参与数值差异。"""
    _seed_subaccount_goods_move(db)
    bs = client.get('/api/financial-reports/balance-sheet',
                    params={'date': '2026-09-30', 'reconcile': 'true'}, headers=H).json()
    fields = {f['key']: f for f in bs['_reconciliation']['fields']}
    for key in ('inventory', 'inventory_goods'):
        assert fields[key]['matched'] is True and not fields[key]['skipped'], fields[key]
        assert fields[key]['engine_value'] == 120.75, fields[key]

    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30',
                                  'reconcile': 'true'}, headers=H)
    assert response.status_code == 200, response.text
    recon = response.json()['_reconciliation']
    for column in ('end', 'start'):
        payload = recon['balance_sheet'][column]
        assert payload['summary']['mismatched'] == 0, payload['fields']
        turnover = next(f for f in payload['fields'] if f['key'] == 'turnover_materials')
        assert turnover['skipped'] is True and turnover['skip_reason'] == 'not_applicable', turnover


def test_negative_net_quantity_stock_is_excluded_with_explicit_warning(client, db):
    """净数量≤0 且 value≠0 的商品：数值不进估值，但必须出现写明商品与金额的警告。"""
    ensure_default_account(db, account_id=1)
    product_id, _ = api_create_product(client, H, name='负库存虚构商品')
    db.add(StockMove(account_id=1, product_id=product_id, quantity_l1=-2,
                     unit_cost_l2=Decimal('60.00'), total_cost_l2=Decimal('120.00'),
                     source_type='inventory_adjustment', source_id=0,
                     move_date_l1=datetime(2026, 9, 10)))
    db.commit()
    product = db.get(Product, product_id)

    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    data = response.json()
    rows = {row['line_no']: row for row in data['balance_sheet']}
    # 数值侧维持不进估值
    assert rows[9]['end_amount'] == 0, rows[9]
    issues = data['precheck']['issues']
    warning = next((item for item in issues if item['code'] == 'negative_stock_excluded'), None)
    assert warning is not None, issues
    assert product.name in warning['message']
    assert '120.00' in warning['message'] or warning['amount'] == '120.00', warning
    assert data['precheck']['ready'] is False


def test_zero_value_or_zeroed_stock_moves_do_not_trigger_negative_warning(client, db):
    """净数量≤0 且 value=0 的商品是已清零的正常事实，不是告警对象。"""
    ensure_default_account(db, account_id=1)
    product_id, _ = api_create_product(client, H, name='已清零虚构商品')
    db.add(StockMove(account_id=1, product_id=product_id, quantity_l1=-1,
                     unit_cost_l2=Decimal('0'), total_cost_l2=Decimal('0'),
                     source_type='inventory_adjustment', source_id=0,
                     move_date_l1=datetime(2026, 9, 10)))
    db.commit()
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    issues = response.json()['precheck']['issues']
    assert not any(item['code'] == 'negative_stock_excluded' for item in issues), issues


def test_seeding_1411_turns_not_applicable_line_into_known_values(client, db):
    """来源文案由科目存在性驱动：真建了 1411 并过账后，第13行自动改口为已知金额，
    存货合计行的「按0计入」说明随之消失，无用例以外的手工维护点。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    db.add(LedgerAccount(ledger_id=ledger.id, code='1411', name='周转材料',
                         account_type='asset', is_leaf=True))
    db.flush()
    post_manual_move(db, ledger.id, [('1411', Decimal('88.00'), Decimal('0'))],
                     datetime(2026, 9, 12))

    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=H)
    assert response.status_code == 200, response.text
    rows = {row['line_no']: row for row in response.json()['balance_sheet']}
    assert rows[13]['end_amount'] == 88.00, rows[13]
    assert rows[13]['end_status'] == 'known'
    assert '未配置' not in rows[13]['source'] and '不适用' not in rows[13]['source']
    assert '按0计入' not in rows[9]['source']
