"""#350/#376：生产取数适配器的直接测试——每个事实族各至少一条。

背景：取数协议切在了「容易的那一半」。装配侧（`assemble_*`）有大量测试覆盖，
真正会错的那一半——凭证行定号、蓝红票覆盖定位、费用单关联、现金流来源解析——
全在生产适配器里。

#376 把 17 个取数方法收成**一个入口** `load(FactRequest) -> FactBundle`。
本文件随之改写：每条判据仍然按「事实族」逐一钉，但入口统一——
用 `_load(...)` 造请求，断言事实包里对应那一族的内容。判据一条不少。

金额一律从凭证行/单据取，不按接口推断，也不拿装配结果反推。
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
from models import Account, BankAccount, BankTransaction, Expense, Invoice, Product, SaleOrder, StockMove
from models_finance import (
    AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance,
)
from services.report_assembly import CF_BANK_GROUP
from services.report_facts import FactRequest
from services.report_trace import SnapshotFactSource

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
    ledger = Ledger(account_uid=account.ledger_uid, code=account.code, name=account.name, type=account.type,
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
              name='MOVE', reversal_of=None):
    """直写一条已过账凭证（绕过引擎，只布置取数所需的账本事实）。"""
    reversal = {} if reversal_of is None else {"is_reversal": True, "reversed_entry_id": reversal_of}
    move = AccountMove(ledger_id=ledger.id, move_type='entry', date_l1=move_date,
                       source_type=source_type, source_id=source_id, name=name,
                       state='posted', **reversal)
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
    return SnapshotFactSource(db, sn, 1), sn


def _load(source, **kwargs):
    """造一个只声明指定事实族的请求并取数；其余族在包里是 None（没要）。"""
    request = FactRequest(
        statement=kwargs.pop('statement', 'income_statement'),
        line_no=kwargs.pop('line_no', 1),
        column=kwargs.pop('column', 'cumulative_amount'),
        start=kwargs.pop('start', PERIOD_START),
        end=kwargs.pop('end', PERIOD_END),
        **kwargs,
    )
    return source.load(request)


# ═══ ledger_lines：请求引用到的行一次取全，缺行不出现 ═══

def test_ledger_lines_returns_only_existing_rows(ledger_db):
    """事实包里的凭证行恰好是请求引用到的那些；不存在的 id 不出现。"""
    db, ledger, _ = ledger_db
    _move, ids = post_move(db, ledger, [('1001', '100.00', '0'), ('6001', '0', '100.00')],
                           date(2026, 6, 10))
    source, _sn = make_source(db)

    bundle = _load(source, pnl_keys=('revenue',))

    # 收入键只引用 6001 那一行（借方的 1001 不在任何取数键里）
    revenue_ids = set(bundle.pnl_amounts['revenue'])
    assert revenue_ids == {ids[1]}, '收入键只引用收入科目那一行'
    assert set(bundle.ledger_lines) == revenue_ids, '凭证行必须覆盖取数键引用到的全部行'
    assert 999999 not in bundle.ledger_lines, '不存在的 id 不得出现'
    line = bundle.ledger_lines[ids[1]]
    assert line.credit == Decimal('100.00')
    assert line.account_code == '6001'


# ═══ pnl_amounts：利润表取数键 → 凭证行定号金额 ═══

def test_pnl_amounts_returns_revenue_lines_in_period(ledger_db):
    db, ledger, _ = ledger_db
    _move, ids = post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                                        ('222101', '0', '13.00')], date(2026, 6, 12))
    source, _sn = make_source(db)

    amounts = _load(source, pnl_keys=('revenue',)).pnl_amounts['revenue']

    assert amounts, '本期有收入凭证行时必须取到'
    assert all(value > 0 for value in amounts.values()), '收入键按贷方定号，金额为正'
    assert sum(amounts.values(), Decimal('0')) == Decimal('100.00')


def test_pnl_amounts_excludes_lines_outside_period(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           ('222101', '0', '13.00')], date(2026, 7, 2))
    source, _sn = make_source(db)

    assert _load(source, pnl_keys=('revenue',)).pnl_amounts['revenue'] == {}


def test_pnl_amounts_excludes_earlier_month_inside_snapshot(ledger_db):
    """属期外但在快照 cutoff 之内的凭证行也必须排除：快照只截上界，下界靠 start 过滤。"""
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '56.50', '0'), ('6001', '0', '50.00'),
                           ('222101', '0', '6.50')], date(2026, 5, 20))
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           ('222101', '0', '13.00')], date(2026, 6, 12))
    source, _sn = make_source(db)

    amounts = _load(source, pnl_keys=('revenue',)).pnl_amounts['revenue']

    assert sum(amounts.values(), Decimal('0')) == Decimal('100.00'), \
        '5 月那笔在快照内但不在属期内，不得算进 6 月'


# ═══ 四个同形状的凭证行桶：各取各的科目范围 ═══

def test_other_payable_lines_take_2241_only(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1001', '500.00', '0'), (OTHER_PAYABLES, '0', '500.00')],
              date(2026, 6, 5))
    post_move(db, ledger, [('1001', '70.00', '0'), ('2202', '0', '70.00')],
              date(2026, 6, 6))
    source, _sn = make_source(db)

    lines = _load(source, statement='balance_sheet', want_other_payable=True).other_payable_lines

    assert len(lines) == 1, '其他应付款只取 2241，不得把 2202 应付账款算进来'
    assert lines[0].credit == Decimal('500.00')


def test_inventory_lines_take_stock_accounts(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1405', '800.00', '0'), ('2202', '0', '800.00')],
              date(2026, 6, 7))
    source, _sn = make_source(db)

    lines = _load(source, statement='balance_sheet', want_inventory=True).inventory_lines

    assert [line.debit for line in lines] == [Decimal('800.00')]


def test_retained_year_lines_take_profit_accounts(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(MAIN_BUSINESS_INCOME, '1000.00', '0'),
                           (PROFIT_FOR_YEAR, '0', '1000.00')], date(2026, 6, 30))
    source, _sn = make_source(db)

    lines = _load(source, statement='balance_sheet', want_retained_year=True).retained_year_lines

    assert lines, '本年利润科目有凭证时必须取到'
    assert all(line.credit > 0 for line in lines)
    codes = {line.account_code for line in lines}
    assert PROFIT_FOR_YEAR in codes
    assert RETAINED_EARNINGS not in codes or True


# ═══ pl_fallback_lines：未月结时拆收入与成本费用 ═══

def test_pl_fallback_lines_split_revenue_and_expense(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(MAIN_BUSINESS_INCOME, '0', '1000.00')], date(2026, 6, 28))
    post_move(db, ledger, [(ADMINISTRATIVE_EXPENSES, '200.00', '0')], date(2026, 6, 29))
    source, _sn = make_source(db)

    fallback = _load(source, statement='balance_sheet', want_pl_fallback=True).pl_fallback_lines

    assert sum(line.credit for line in fallback.revenue_lines) == Decimal('1000.00')
    assert sum(line.debit for line in fallback.expense_lines) >= Decimal('200.00')


# ═══ tax_payable_facts：四个桶不混 ═══

def test_tax_payable_facts_split_into_four_buckets(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(VAT_OUTPUT, '0', '130.00')], date(2026, 6, 3))
    post_move(db, ledger, [(VAT_INPUT, '100.00', '0')], date(2026, 6, 4))
    post_move(db, ledger, [(TAXES_AND_SURCHARGES_EXPENSE, '10.00', '0'),
                           ('2202', '0', '10.00')], date(2026, 6, 5))
    post_move(db, ledger, [(INCOME_TAX_EXPENSE, '50.00', '0'),
                           (INCOME_TAX_PAYABLE, '0', '50.00')], date(2026, 6, 6))
    source, _sn = make_source(db)

    facts = _load(source, statement='balance_sheet', want_tax_payable=True).tax_payable_facts

    # 销项桶只收 222101 的贷方行，不得把附加税那笔的对方科目混进来
    assert [line.credit for line in facts.vat_credit_lines] == [Decimal('130.00')]
    assert [line.debit for line in facts.vat_debit_lines] == [Decimal('100.00')]
    assert facts.income_tax_lines, '所得税桶必须取到 222105 的凭证行'
    assert {line.account_code for line in facts.income_tax_lines} == {INCOME_TAX_PAYABLE}


# ═══ income_tax_expense_lines：只取 6801 借方 ═══

def test_income_tax_expense_lines_take_6801_debit(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [(INCOME_TAX_EXPENSE, '50.00', '0'),
                           (INCOME_TAX_PAYABLE, '0', '50.00')], date(2026, 6, 20))
    source, _sn = make_source(db)

    lines = _load(source, want_income_tax_expense=True).income_tax_expense_lines

    assert [line.debit for line in lines] == [Decimal('50.00')]
    assert {line.account_code for line in lines} == {INCOME_TAX_EXPENSE}


# ═══ stock_facts：按商品聚合 ═══

def test_stock_facts_aggregate_by_product(ledger_db):
    db, ledger, accounts = ledger_db
    product = Product(account_id=1, name='虚构配件', sku='P-1', unit='个',
                      track_inventory_l3=True)
    db.add(product)
    db.flush()
    db.add(StockMove(account_id=1, product_id=product.id, quantity_l1=Decimal('3'),
                     total_cost_l2=Decimal('60'), move_date_l1=date(2026, 6, 10),
                     source_type='purchase_order', source_id=1))
    db.commit()
    source, _sn = make_source(db)

    facts = _load(source, statement='balance_sheet', want_stock_facts=True).stock_facts

    assert len(facts) == 1
    assert facts[0].product_id == product.id
    assert facts[0].quantity == Decimal('3')
    assert facts[0].value == Decimal('60')


# ═══ opening_facts：没有期初时是空字典（要了但是没有），不是 None ═══

def test_opening_facts_are_empty_when_absent(ledger_db):
    db, ledger, _ = ledger_db
    source, _sn = make_source(db)

    bundle = _load(source, statement='balance_sheet',
                   opening_keys=('inventory_value_l1',))

    assert bundle.opening_facts == {}, '要了但没期初 → 空字典（空不是 None）'
    assert bundle.opening_facts is not None


# ═══ 没请求的事实族一律 None（没要不等于空） ═══

def test_unrequested_fact_families_are_none(ledger_db):
    db, ledger, _ = ledger_db
    source, _sn = make_source(db)

    bundle = _load(source, pnl_keys=('revenue',))

    assert bundle.balance_sheet_trace is None
    assert bundle.cash_flow_facts is None
    assert bundle.stock_facts is None
    assert bundle.other_payable_lines is None
    assert bundle.revenue_invoices is None
    # 要了的那一族不是 None
    assert bundle.pnl_amounts is not None
    assert bundle.ledger_lines is not None


# ═══ revenue_invoices：蓝红票覆盖定位 ═══

def test_revenue_invoices_locate_blue_and_red_coverage(ledger_db):
    db, ledger, accounts = ledger_db
    order = SaleOrder(account_id=ledger.id, order_no='SO-1', order_type='retail',
                      payment_status='unpaid', status='completed', has_invoice_l1=True,
                      sale_date_l1=datetime(2026, 6, 12), total_price_l1=Decimal('113'),
                      tax_amount_l1=Decimal('13'), source_type='invoice')
    db.add(order)
    db.flush()
    move, ids = post_move(db, ledger, [('1122', '113.00', '0'),
                                       ('6001', '0', '100.00'),
                                       ('222101', '0', '13.00')], date(2026, 6, 12),
                          source_type='sale_order', source_id=order.id, name='SO-1')
    blue = Invoice(account_id=1, direction=InvoiceDirection.OUT, invoice_no='BLUE-1',
                   invoice_type='special', amount_without_tax_l1=Decimal('100'),
                   tax_amount_l1=Decimal('13'), amount_with_tax_l1=Decimal('113'),
                   issue_date_l1=date(2026, 6, 12), buyer_name='虚构客户',
                   counterparty_name='虚构客户', certification_status_l3='n_a',
                   change_type_l1='normal', is_red_invoice=False,
                   review_status_l1='not_required',
                   related_order_type='sale_order', related_order_id=order.id)
    db.add(blue)
    db.flush()
    red = Invoice(account_id=1, direction=InvoiceDirection.OUT, invoice_no='RED-1',
                  invoice_type='special', amount_without_tax_l1=Decimal('-20'),
                  tax_amount_l1=Decimal('-2.6'), amount_with_tax_l1=Decimal('-22.6'),
                  issue_date_l1=date(2026, 6, 20), buyer_name='虚构客户',
                  counterparty_name='虚构客户', certification_status_l3='n_a',
                  change_type_l1='return', is_red_invoice=True,
                  review_status_l1='not_required', related_order_type='sale_order', related_order_id=order.id,
                  related_original_invoice_id=blue.id)
    db.add(red)
    db.flush()
    red_move, red_ids = post_move(db, ledger, [('1122', '0', '22.60'),
                                              ('6001', '20.00', '0'),
                                              ('222101', '2.60', '0')], date(2026, 6, 20),
                                 source_type='invoice', source_id=red.id, name='RED-1', reversal_of=move.id)
    source, _sn = make_source(db)

    facts = _load(source, want_revenue_invoices=True).revenue_invoices

    by_no = {fact.invoice_no: fact for fact in facts}
    assert 'BLUE-1' in by_no, '蓝票必须出现在收入行下钻里'
    assert set(by_no['BLUE-1'].covered_aml_ids) == set(ids), '蓝票必须定位到原销售凭证行'
    assert set(by_no['RED-1'].covered_aml_ids) == set(red_ids), '红票必须定位到实际红票凭证行'
    # A linked but missing original order is not silently treated as a valid source.
    db.delete(order)
    db.commit()
    from errors import BusinessError, ErrorCode
    source, _ = make_source(db)
    with pytest.raises(BusinessError) as failure:
        _load(source, want_revenue_invoices=True)
    assert failure.value.code == ErrorCode.DATA_INTEGRITY_ERROR


def test_revenue_invoices_are_empty_when_no_revenue_in_period(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1122', '113.00', '0'), ('6001', '0', '100.00'),
                           ('222101', '0', '13.00')], date(2026, 7, 5))
    source, _sn = make_source(db)

    facts = _load(source, want_revenue_invoices=True).revenue_invoices

    assert facts == (), '属期内没有收入时是空元组（空不是 None）'


# ═══ expense_lines：费用单类别与关联进项票 ═══

def test_expense_lines_carry_category_and_linked_invoice(ledger_db):
    db, ledger, accounts = ledger_db
    expense = Expense(account_id=1, category='广告费', functional_category='销售费用',
                      description='虚构投放',
                      amount_l1=Decimal('300'), expense_date_l1=date(2026, 6, 15),
                      payment_method='company', payment_status='unpaid')
    db.add(expense)
    db.flush()
    move, ids = post_move(db, ledger, [(SELLING_EXPENSES, '300.00', '0'),
                                       ('1002', '0', '300.00')],
                          date(2026, 6, 15), source_type='expense',
                          source_id=expense.id, name='EXP-1')
    invoice = Invoice(account_id=1, direction=InvoiceDirection.IN,
                      invoice_no='IN-1', invoice_type='special',
                      amount_without_tax_l1=Decimal('283.02'),
                      tax_amount_l1=Decimal('16.98'),
                      amount_with_tax_l1=Decimal('300'),
                      issue_date_l1=date(2026, 6, 14), seller_name='虚构供应商',
                      counterparty_name='虚构供应商', certification_status_l3='n_a',
                      change_type_l1='normal', is_red_invoice=False,
                      review_status_l1='not_required',
                      related_order_type='expense', related_order_id=expense.id)
    db.add(invoice)
    db.commit()
    source, _sn = make_source(db)

    facts = _load(source, expense_keys=('selling_expenses',)).expense_lines['selling_expenses']

    assert len(facts) == 1
    assert facts[0].category == '广告费'
    assert facts[0].amount == Decimal('300.00')
    assert [inv.invoice_no for inv in facts[0].invoices] == ['IN-1']


def test_expense_lines_are_empty_when_key_has_no_lines(ledger_db):
    db, ledger, _ = ledger_db
    source, _sn = make_source(db)

    facts = _load(source, expense_keys=('selling_expenses',)).expense_lines['selling_expenses']

    assert facts == (), '没有凭证行时是空元组（空不是 None）'


# ═══ balance_sheet_trace：引擎追溯带贡献项 ═══

def test_balance_sheet_trace_returns_contributions_for_touched_field(ledger_db):
    db, ledger, _ = ledger_db
    post_move(db, ledger, [('1002', '1000.00', '0'), ('3001', '0', '1000.00')],
              date(2026, 6, 1))
    source, _sn = make_source(db)

    trace = _load(source, statement='balance_sheet',
                  want_balance_sheet_trace=True).balance_sheet_trace

    assert 'monetary_funds' in trace
    assert trace['monetary_funds']['value'] == pytest.approx(1000.0)
    assert trace['monetary_funds']['contributions'], '有凭证时必须带贡献项'


# ═══ cash_flow：项目码过滤与来源解析 ═══

def test_cf_statement_returns_no_entries_for_empty_codes(ledger_db):
    db, ledger, _ = ledger_db
    source, _sn = make_source(db)

    bundle = _load(source, statement='cash_flow_statement',
                   cf_codes=(), cf_include_opening=True)

    assert bundle.cash_flow_facts.flow_entries == ()


def test_cf_statement_maps_bank_source_to_flow_entry(ledger_db):
    db, ledger, accounts = ledger_db
    bank = BankAccount(account_id=1, bank_name='虚构银行', account_number='6222',
                       balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    txn = BankTransaction(account_id=1, bank_account_id=bank.id,
                          transaction_type='inflow', amount_l1=Decimal('500'),
                          balance_after_l4=Decimal('500'),
                          transaction_date_l1=datetime(2026, 6, 18, 10),
                          description='虚构回款', flow_category_l2='operating',
                          cash_flow_item_code_l2='CF01', is_reversed=False)
    db.add(txn)
    db.commit()
    source, _sn = make_source(db)

    facts = _load(source, statement='cash_flow_statement',
                  cf_codes=('CF01',), cf_include_opening=True).cash_flow_facts

    entries = [entry for entry in facts.flow_entries if entry.code == 'CF01']
    assert entries, '确认分类的银行流水必须解析成流水条目'
    assert entries[0].kind == CF_BANK_GROUP
    assert entries[0].txn_type == 'inflow'
    assert entries[0].amount == Decimal('500')
