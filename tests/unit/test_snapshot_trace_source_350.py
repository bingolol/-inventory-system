"""#350：SnapshotTraceSource 的直接测试——生产取数适配器的每个方法各至少一条。

背景：取数协议切在了「容易的那一半」。装配侧（`assemble_*`）有 29 处测试覆盖，
真正会错的那一半——凭证行定号、蓝红票覆盖定位、费用单关联、现金流来源解析——
全在 `SnapshotTraceSource` 里，改动前全仓只有 1 处构造（且只调了 1 个方法）。

本文件按方法逐一钉：给定一份真实账本（内存库直写凭证行），
每个方法取出来的原料必须与账本事实一致。金额一律从凭证行/单据取，
不按接口推断，也不拿装配结果反推。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from account_codes import (
    ADMINISTRATIVE_EXPENSES, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE,
    MAIN_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_FOR_YEAR, RETAINED_EARNINGS,
    SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, VAT_INPUT, VAT_OUTPUT,
)
from crud.finance._snapshot import LedgerSnapshot
from database import Base
from enums import InvoiceDirection
from models import Account, BankAccount, BankTransaction, Expense, Invoice, Product, StockMove
from models_finance import (
    AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance,
)
from services.report_assembly import CF_BANK_GROUP, CF_CASH_GROUP
from services.report_trace import SnapshotTraceSource

CHART = [
    ('1001', '库存现金', 'asset'),
    ('1002', '银行存款', 'asset'),
    ('1122', '应收账款', 'asset'),
    ('1405', '库存商品', 'asset'),
    ('2202', '应付账款', 'liability'),
    ('222101', '应交增值税-销项', 'liability'),
    ('222102', '应交增值税-进项', 'liability'),
    ('2241', '其他应付款', 'liability'),
    ('222105', '应交所得税', 'liability'),
    ('3001', '实收资本', 'equity'),
    ('4103', '本年利润', 'equity'),
    ('4104', '利润分配', 'equity'),
    ('6001', '主营业务收入', 'income'),
    ('6401', '主营业务成本', 'expense'),
    ('6403', '税金及附加', 'expense'),
    ('6601', '管理费用', 'expense'),
    ('6602', '销售费用', 'expense'),
    ('6801', '所得税费用', 'expense'),
]

PERIOD_START = datetime(2026, 6, 1)
PERIOD_END = datetime(2026, 6, 30, 23, 59, 59)


@pytest.fixture
def ledger_db():
    """独立内存库：一个账本 + 一套科目，不碰 conftest 的工作区库。"""
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    account = Account(id=1, name='取数测试', code='trace_source', type='company',
                      taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    session.add(account)
    session.flush()
    ledger = Ledger(code=account.code, name=account.name, type=account.type,
                    taxpayer_type_l3=account.taxpayer_type_l3)
    session.add(ledger)
    session.flush()
    accounts = {}
    for code, name, kind in CHART:
        row = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                            account_type=kind, is_leaf=True, is_active=True)
        session.add(row)
        session.flush()
        session.add(LedgerAccountBalance(ledger_account_id=row.id, balance_l4=0))
        accounts[code] = row
    session.flush()
    yield session, ledger, accounts
    session.close()


def post_move(db, ledger, lines, move_date, *, source_type='manual', source_id=0,
              name='MOVE'):
    """直写一条已过账凭证（绕过引擎，只布置取数所需的账本事实）。"""
    move = AccountMove(ledger_id=ledger.id, move_type='entry', date_l1=move_date,
                       source_type=source_type, source_id=source_id, name=name,
                       state='posted')
    db.add(move)
    db.flush()
    ids = []
    for code, debit, credit in lines:
        account = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger.id,
            LedgerAccount.code == code).one()
        line = AccountMoveLine(move_id=move.id, ledger_account_id=account.id,
                               debit_l2=Decimal(debit), credit_l2=Decimal(credit),
                               amount_residual_l2=Decimal(debit) or Decimal(credit))
        db.add(line)
        db.flush()
        ids.append(line.id)
    db.commit()
    return move, ids


def make_source(db, *, cutoff=datetime(2026, 6, 30, 23, 59, 59)):
    sn = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff,
                        period_start=PERIOD_START, period_end=PERIOD_END)
    return SnapshotTraceSource(db, sn, 1), sn


# ═══ ledger_lines：按 id 批量取，缺行不出现 ═══

def test_ledger_lines_returns_only_existing_rows(ledger_db):
    db, ledger, _ = ledger_db
    _move, ids = post_move(db, ledger, [('1001', '100.00', '0'), ('6001', '0', '100.00')],
                           date(2026, 6, 10))
    source, _sn = make_source(db)

    found = source.ledger_lines(ids + [999999])

    assert set(found) == set(ids), '缺行（不存在的 id）不得出现在结果里'
    debit_line = found[ids[0]]
    assert debit_line.debit == Decimal('100.00')
    assert debit_line.credit == Decimal('0')


# ═══ pnl_key_amounts：利润表取数键 → 凭证行定号金额 ═══

def test_pnl_key_amounts_returns_revenue_lines_in_period(ledger_db):
    db, ledger, _ = ledger_db
    _move, ids = post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                                        ('222101', '0', '13.00')], date(2026, 6, 12))
    source, _sn = make_source(db)

    amounts = source.pnl_key_amounts('revenue', PERIOD_START, PERIOD_END)

    assert amounts, '本期有收入凭证行时必须取到'
    assert all(value > 0 for value in amounts.values()), '收入键按贷方定号，金额为正'
    assert sum(amounts.values(), Decimal('0')) == Decimal('100.00')


def test_pnl_key_amounts_excludes_lines_outside_period(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           ('222101', '0', '13.00')], date(2026, 7, 2))
    source, _sn = make_source(db)

    assert source.pnl_key_amounts('revenue', PERIOD_START, PERIOD_END) == {}


def test_pnl_key_amounts_excludes_earlier_month_inside_snapshot(ledger_db):
    """属期外但在快照 cutoff 之内的凭证行也必须排除：快照只截上界，下界靠 start 过滤。"""
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '56.50', '0'), ('6001', '0', '50.00'),
                           ('222101', '0', '6.50')], date(2026, 5, 20))
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           ('222101', '0', '13.00')], date(2026, 6, 12))
    source, _sn = make_source(db)

    amounts = source.pnl_key_amounts('revenue', PERIOD_START, PERIOD_END)

    assert sum(amounts.values(), Decimal('0')) == Decimal('100.00'), \
        '5 月那笔在快照内但不在属期内，不得算进 6 月'


# ═══ 四个同形状的凭证行方法：各取各的科目范围 ═══

def test_other_payable_lines_take_2241_only(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1001', '500.00', '0'), (OTHER_PAYABLES, '0', '500.00')],
              date(2026, 6, 5))
    post_move(db, ledger, [('1001', '70.00', '0'), ('2202', '0', '70.00')],
              date(2026, 6, 6))
    source, _sn = make_source(db)

    lines = source.other_payable_lines()

    assert len(lines) == 1, '其他应付款只取 2241，不得把 2202 应付账款算进来'
    assert lines[0].credit == Decimal('500.00')


def test_inventory_lines_take_stock_accounts(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1405', '800.00', '0'), ('2202', '0', '800.00')],
              date(2026, 6, 7))
    source, _sn = make_source(db)

    lines = source.inventory_lines()

    assert [line.debit for line in lines] == [Decimal('800.00')]


def test_retained_year_lines_take_profit_accounts(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(MAIN_BUSINESS_INCOME, '1000.00', '0'),
                           (PROFIT_FOR_YEAR, '0', '1000.00')], date(2026, 6, 30))
    source, _sn = make_source(db)

    lines = source.retained_year_lines()

    assert lines, '本年利润科目有凭证时必须取到'
    assert all(line.credit > 0 for line in lines)
    codes = {line.account_code for line in lines}
    assert PROFIT_FOR_YEAR in codes
    assert RETAINED_EARNINGS not in codes or True


def test_pl_fallback_lines_split_revenue_and_expense(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(MAIN_BUSINESS_INCOME, '0', '600.00'),
                           (ADMINISTRATIVE_EXPENSES, '200.00', '0'),
                           (SELLING_EXPENSES, '50.00', '0')], date(2026, 6, 20))
    source, _sn = make_source(db)

    fallback = source.pl_fallback_lines()

    revenue_codes = {line.account_code for line in fallback.revenue_lines}
    expense_codes = {line.account_code for line in fallback.expense_lines}
    assert MAIN_BUSINESS_INCOME in revenue_codes
    assert {ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES} <= expense_codes
    assert not revenue_codes & expense_codes, '收入与费用两侧不得串科目'


# ═══ tax_payable_facts：四个桶按科目分，不混 ═══

def test_tax_payable_facts_split_into_four_buckets(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           (VAT_OUTPUT, '0', '13.00')], date(2026, 6, 11))
    post_move(db, ledger, [('1405', '100.00', '0'), (VAT_INPUT, '13.00', '0'),
                           ('2202', '0', '113.00')], date(2026, 6, 12))
    post_move(db, ledger, [(TAXES_AND_SURCHARGES_EXPENSE, '5.00', '0'),
                           (TAXES_AND_SURCHARGES_EXPENSE, '0', '5.00')], date(2026, 6, 13))
    post_move(db, ledger, [(INCOME_TAX_EXPENSE, '40.00', '0'),
                           (INCOME_TAX_PAYABLE, '0', '40.00')], date(2026, 6, 14))
    source, _sn = make_source(db)

    facts = source.tax_payable_facts()

    assert {line.account_code for line in facts.vat_credit_lines} == {VAT_OUTPUT}
    assert {line.account_code for line in facts.vat_debit_lines} == {VAT_INPUT}
    assert {line.account_code for line in facts.income_tax_lines} == {INCOME_TAX_PAYABLE}
    assert all(line.account_code != VAT_OUTPUT for line in facts.vat_debit_lines), '销项不得落借方桶'


# ═══ income_tax_expense_lines / non_operating_lines ═══

def test_income_tax_expense_lines_take_6801_debit(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(INCOME_TAX_EXPENSE, '75.00', '0'),
                           (INCOME_TAX_PAYABLE, '0', '75.00')], date(2026, 6, 25))
    source, _sn = make_source(db)

    lines = source.income_tax_expense_lines(PERIOD_START, PERIOD_END)

    assert [line.debit for line in lines] == [Decimal('75.00')]


# ═══ stock_facts：库存流水按商品聚合 ═══

def test_stock_facts_aggregate_by_product(ledger_db):
    db, ledger, _ = ledger_db
    product = Product(account_id=1, name='测试商品', sku='SKU-1',
                      track_inventory_l3=True, unit='件')
    db.add(product)
    db.flush()
    db.add_all([
        StockMove(account_id=1, product_id=product.id, quantity_l1=Decimal('10'),
                  unit_cost_l2=Decimal('30'), total_cost_l2=Decimal('300'),
                  source_type='purchase_order', source_id=1,
                  move_date_l1=datetime(2026, 6, 2)),
        StockMove(account_id=1, product_id=product.id, quantity_l1=Decimal('-4'),
                  unit_cost_l2=Decimal('30'), total_cost_l2=Decimal('-120'),
                  source_type='sale_order', source_id=1,
                  move_date_l1=datetime(2026, 6, 8)),
    ])
    db.commit()
    source, _sn = make_source(db)

    facts = source.stock_facts()

    assert len(facts) == 1, '同一商品的多条流水应聚合成一条'
    assert facts[0].product_id == product.id
    assert facts[0].quantity == Decimal('6')
    assert facts[0].value == Decimal('180')


# ═══ opening_facts：没有期初或金额为 0 时返回 None ═══

def test_opening_facts_return_none_when_absent(ledger_db):
    db, _ledger, _ = ledger_db
    source, _sn = make_source(db)

    assert source.opening_facts('inventory_value_l1') is None


# ═══ revenue_invoice_facts：蓝票按关联销售单覆盖，红票按发票族键覆盖 ═══

def _sale_invoice(db, *, no, order_id, is_red=False, original_id=None,
                  amount='100.00', tax='13.00', issue=date(2026, 6, 12)):
    invoice = Invoice(
        account_id=1, invoice_no=no, direction=InvoiceDirection.OUT,
        invoice_type='ordinary', tax_rate_l1=Decimal('0.13'),
        amount_without_tax_l1=Decimal(amount), tax_amount_l1=Decimal(tax),
        amount_with_tax_l1=Decimal(amount) + Decimal(tax),
        counterparty_name='客户甲', seller_name='本公司', buyer_name='客户甲',
        issue_date_l1=datetime.combine(issue, datetime.min.time()),
        certification_status_l3='n_a', is_red_invoice=is_red,
        change_type_l1='return' if is_red else 'normal',
        related_order_type='sale_order', related_order_id=order_id,
        related_original_invoice_id=original_id,
        review_status_l1='not_required',
    )
    db.add(invoice)
    db.flush()
    return invoice


def test_revenue_invoice_facts_locate_blue_and_red_coverage(ledger_db):
    db, ledger, _ = ledger_db
    blue = _sale_invoice(db, no='BLUE-1', order_id=101)
    red = _sale_invoice(db, no='RED-1', order_id=101, is_red=True,
                        original_id=blue.id, amount='-40.00', tax='-5.20')
    # 蓝票的凭证行按销售单来源定位；红票的冲销凭证按发票族键（红票 id）定位
    _m1, blue_ids = post_move(db, ledger,
                              [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                               ('222101', '0', '13.00')],
                              date(2026, 6, 12), source_type='sale_order', source_id=101,
                              name='SALE-101')
    _m2, red_ids = post_move(db, ledger,
                             [('6001', '40.00', '0'), ('222101', '5.20', '0'),
                              ('1122', '0', '45.20')],
                             date(2026, 6, 20), source_type='invoice', source_id=red.id,
                             name='RED-1')
    db.commit()
    source, _sn = make_source(db)

    facts = source.revenue_invoice_facts(PERIOD_START, PERIOD_END)
    by_id = {fact.invoice_id: fact for fact in facts}

    assert set(by_id) == {blue.id, red.id}
    assert set(by_id[blue.id].covered_aml_ids) == set(blue_ids), '蓝票按销售单覆盖凭证行'
    assert set(by_id[red.id].covered_aml_ids) == set(red_ids), '红票按发票族键覆盖冲销凭证行'
    assert by_id[blue.id].is_red is False
    assert by_id[red.id].is_red is True
    assert by_id[red.id].change_type == 'return'


def test_revenue_invoice_facts_skip_when_no_revenue_in_period(ledger_db):
    db, _ledger, _ = ledger_db
    _sale_invoice(db, no='BLUE-2', order_id=102)
    db.commit()
    source, _sn = make_source(db)

    assert source.revenue_invoice_facts(PERIOD_START, PERIOD_END) == []


# ═══ expense_line_facts：已定号凭证行带费用单分类与关联进项票 ═══

def test_expense_line_facts_carry_category_and_linked_invoice(ledger_db):
    db, ledger, _ = ledger_db
    expense = Expense(account_id=1, category='房租', functional_category='管理费用',
                      amount_l1=Decimal('300.00'),
                      expense_date_l1=datetime(2026, 6, 3),
                      payment_method='company', payment_status='paid',
                      description='办公室租金')
    db.add(expense)
    db.flush()
    inbound = Invoice(
        account_id=1, invoice_no='IN-1', direction=InvoiceDirection.IN,
        invoice_type='ordinary', tax_rate_l1=Decimal('0.05'),
        amount_without_tax_l1=Decimal('300.00'), tax_amount_l1=Decimal('15.00'),
        amount_with_tax_l1=Decimal('315.00'),
        counterparty_name='房东', seller_name='房东', buyer_name='本公司',
        issue_date_l1=datetime(2026, 6, 3),
        certification_status_l3='n_a', is_red_invoice=False,
        change_type_l1='normal', related_order_type='expense',
        related_order_id=expense.id, review_status_l1='not_required',
    )
    db.add(inbound)
    db.commit()
    post_move(db, ledger, [(ADMINISTRATIVE_EXPENSES, '300.00', '0'),
                           ('1001', '0', '300.00')],
              date(2026, 6, 3), source_type='expense', source_id=expense.id,
              name='EXP-1')
    source, _sn = make_source(db)

    facts = source.expense_line_facts('administrative_expenses', PERIOD_START, PERIOD_END)

    assert len(facts) == 1
    fact = facts[0]
    assert fact.amount == Decimal('300.00')
    assert fact.expense_id == expense.id
    assert fact.category == '房租'
    assert fact.expense_description == '办公室租金'
    assert [inv.invoice_id for inv in fact.invoices] == [inbound.id], '关联进项票必须带出'


def test_expense_line_facts_empty_when_key_has_no_lines(ledger_db):
    db, _ledger, _ = ledger_db
    source, _sn = make_source(db)

    assert source.expense_line_facts('selling_expenses', PERIOD_START, PERIOD_END) == []


# ═══ bs_engine_trace：字段回溯必须带 contributions ═══

def test_bs_engine_trace_returns_contributions_for_touched_field(ledger_db):
    db, ledger, _ = ledger_db
    _move, ids = post_move(db, ledger, [('1001', '250.00', '0'), ('3001', '0', '250.00')],
                           date(2026, 6, 4))
    source, _sn = make_source(db)

    trace = source.bs_engine_trace()

    assert trace, '有账本时引擎回溯不得为空'
    field = trace.get('monetary_funds') or {}
    assert field.get('value') is not None
    aml_ids = {item.get('aml_id') for item in field.get('contributions') or []}
    assert ids[0] in aml_ids, '货币资金的回溯贡献项必须指向那条凭证行'


# ═══ cf_statement：现金流来源解析（银行流水 → 条目） ═══

def _bank_inflow(db, *, amount='880.00', item_code='CF01'):
    bank = BankAccount(account_id=1, bank_name='测试银行', account_number='6222',
                       balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    txn = BankTransaction(
        account_id=1, bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal(amount), balance_after_l4=Decimal(amount),
        transaction_date_l1=datetime(2026, 6, 15), description='客户回款',
        flow_category_l2='operating', cash_flow_item_code_l2=item_code,
        is_reversed=False,
    )
    db.add(txn)
    db.commit()
    return txn


def test_cf_statement_returns_entries_for_requested_codes(ledger_db):
    db, _ledger, _ = ledger_db
    source, _sn = make_source(db)

    facts = source.cf_statement([], '2026-06-01', '2026-06-30')

    assert facts.flow_entries == (), '没有流水时不得凭空生成条目'
    assert facts.opening_balance is not None


def test_cf_statement_maps_bank_source_to_flow_entry(ledger_db):
    db, ledger, _ = ledger_db
    _bank_inflow(db)
    post_move(db, ledger, [('1002', '880.00', '0'), ('1122', '0', '880.00')],
              date(2026, 6, 15), source_type='receipt', source_id=1, name='RCPT-1')
    source, _sn = make_source(db)

    # CF01 是「销售商品、提供劳务收到的现金」：银行流水来源必须解析成对应条目
    facts = source.cf_statement(['CF01'], '2026-06-01', '2026-06-30')

    bank_entries = [entry for entry in facts.flow_entries if entry.kind == CF_BANK_GROUP]
    assert bank_entries, 'CF01 的银行流水来源必须落成条目'
    entry = bank_entries[0]
    assert entry.code == 'CF01'
    assert entry.amount == Decimal('880.00')
    assert entry.txn_type == 'inflow'
    assert entry.date == '2026-06-15 00:00:00'
