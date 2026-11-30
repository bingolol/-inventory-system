"""#361 C1-3：DSL 新增的 12 个利润表字段与 legacy 输出必须逐项相等。

本票给 DSL 补了 12 个字段（4 税种 + 5 费用明细 + 利息费用），让利润表全部行都有
DSL 取数。补齐的价值在于「这 9 行获得第二条独立路径」，而**前提是两条路径真的
算出同一个数**——所以本文件不是断言字段存在，是逐项对拍数值。

两套口径来源不同：
- legacy：`generate_income_statement` 用 `sn.pnl_dc(code)` 逐科目取数、按
  `Expense.category` 归类（`_confirmed_expense_details`）、按银行流水方向认利息
  （`_bank_financial_details`）；
- DSL：新增的 `ExpenseCategory` / `BankFinancial` 公式在引擎里做同一件事。

本文件用三套账本各验一次：①只有科目发生额（无费用单、无银行流水）②有费用单且
类别命中 ③有银行流水确认的利息。第②③套才能区分「两条路径是否都真的在按类别/
方向取数」——只有第①套的话，两边都是 0，测不出任何东西。

过渡声明（准入规则见测试规范「不变量测试 (invariants)」）：本文件全部判据是
「DSL ≡ legacy」的对拍，属过渡性等价锁——legacy 路径退役时本文件必须同步处置
（期望值改钉独立口径，或删除并改由数值快照兜底），不许静默留着对拍一条已不存在的路径。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from account_codes import (
    ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS, FINANCIAL_EXPENSES, SELLING_EXPENSES,
    TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE,
    TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE,
    TAX_SURCHARGE_VEHICLE_AND_VESSEL,
)

PERIOD_START = datetime(2026, 6, 1)
PERIOD_END = datetime(2026, 6, 30, 23, 59, 59)


def _ledger_account_id(db, ledger_id, code):
    from models_finance import LedgerAccount
    return db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).one()[0]


def _add_move(db, ledger_id, on_date, lines, *, source_type="manual", source_id=0,
              name="MV"):
    from models_finance import AccountMove, AccountMoveLine
    move = AccountMove(ledger_id=ledger_id, move_type="entry", date_l1=on_date,
                       source_type=source_type, source_id=source_id, name=name,
                       state="posted")
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=_ledger_account_id(db, ledger_id, code),
            debit_l2=debit, credit_l2=credit, amount_residual_l2=debit or credit,
        ))
    db.flush()
    return move


@pytest.fixture
def ledger_id(db, bootstrap_db):
    from models import Account
    from models_finance import Ledger
    acc = db.query(Account).filter(Account.id == 1).one()
    return db.query(Ledger.id).filter(Ledger.code == acc.code).one()[0]


def _legacy(db, start=PERIOD_START, end=PERIOD_END):
    """legacy 输出的 12 个字段平铺出来，便于与 DSL 逐项对拍。

    legacy 把 5 个费用明细放在嵌套的 `expense_details.amounts` 里（底稿也是从那里
    读的），利息费用在顶层。这里把嵌套摊平，比较口径才与 DSL 的平铺字段一致。
    """
    from crud.finance.income_statement import generate_income_statement
    raw = generate_income_statement(db, 1, start.date().isoformat(), end.date().isoformat())
    flat = dict(raw)
    flat.update(raw.get('expense_details', {}).get('amounts', {}))
    return flat


def _dsl(db, start=PERIOD_START, end=PERIOD_END):
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.engine import ReportEngine
    sn = LedgerSnapshot(db, 1, bs_cutoff=end, period_start=start, period_end=end)
    return ReportEngine().execute(INCOME_STATEMENT, sn)


# 12 个新增字段的清单：本票的交付面
NEW_FIELDS = (
    'resource_tax', 'land_appreciation_tax',
    'property_tax', 'land_use_tax', 'vehicle_vessel_tax', 'stamp_tax',
    'goods_repair', 'advertising', 'startup', 'entertainment', 'research',
    'interest_net_expense',
)


def _compare(legacy, dsl, fields=NEW_FIELDS):
    """逐项对拍；返回不一致清单（空表示全部相等）。"""
    drift = []
    for key in fields:
        want = Decimal(str(legacy.get(key, 0))).quantize(Decimal('0.01'))
        got = Decimal(str(dsl.get(key, 0))).quantize(Decimal('0.01'))
        if want != got:
            drift.append((key, want, got))
    return drift


def test_new_fields_exist_in_dsl_definition():
    """C1-2：12 个字段都已声明进 DSL 定义。"""
    from reports.definitions.income_statement import INCOME_STATEMENT
    keys = {field.key for field in INCOME_STATEMENT}
    missing = [key for key in NEW_FIELDS if key not in keys]
    assert not missing, f'DSL 定义缺字段：{missing}'


def test_four_taxes_match_legacy(db, ledger_id):
    """第①套账：只有科目发生额——4 个税种（6 个字段）必须与 legacy 相等。"""
    for code, amount in [
        (TAX_SURCHARGE_RESOURCE, '11.00'),
        (TAX_SURCHARGE_LAND_VALUE_ADDED, '22.00'),
        (TAX_SURCHARGE_PROPERTY, '33.00'),
        (TAX_SURCHARGE_URBAN_LAND_USE, '44.00'),
        (TAX_SURCHARGE_VEHICLE_AND_VESSEL, '55.00'),
        (TAX_SURCHARGE_STAMP_DUTY, '66.00'),
    ]:
        _add_move(db, ledger_id, date(2026, 6, 5),
                  [(code, Decimal(amount), Decimal('0')),
                   (BANK_DEPOSITS, Decimal('0'), Decimal(amount))],
                  name=f'TAX-{code}')
    db.commit()

    drift = _compare(_legacy(db), _dsl(db),
                     ('resource_tax', 'land_appreciation_tax', 'property_tax',
                      'land_use_tax', 'vehicle_vessel_tax', 'stamp_tax'))
    assert not drift, f'4 税种两路径不一致：{drift}'

    dsl = _dsl(db)
    assert Decimal(str(dsl['resource_tax'])) == Decimal('11.00'), '资源税应取 640305'
    assert Decimal(str(dsl['stamp_tax'])) == Decimal('66.00'), '印花税应取 640310'


def test_expense_details_match_legacy_by_category(db, ledger_id):
    """第②套账：有费用单且类别命中——5 个费用明细必须与 legacy 相等。

    这套账才测得出「两条路径是否都真的在按费用单类别取数」：
    只有科目发生额的话两边都是 0，看不出区别。
    """
    from models import Expense

    cases = [
        ('广告费', SELLING_EXPENSES, '70.00', 'advertising'),
        ('商品维修费', SELLING_EXPENSES, '30.00', 'goods_repair'),
        ('开办费', ADMINISTRATIVE_EXPENSES, '80.00', 'startup'),
        ('业务招待费', ADMINISTRATIVE_EXPENSES, '90.00', 'entertainment'),
        ('研究费用', ADMINISTRATIVE_EXPENSES, '100.00', 'research'),
    ]
    for index, (category, account, amount, _key) in enumerate(cases, start=1):
        expense = Expense(account_id=1, category=category,
                          functional_category='销售费用' if account == SELLING_EXPENSES else '管理费用',
                          amount_l1=Decimal(amount),
                          expense_date_l1=datetime(2026, 6, 10),
                          payment_method='company', payment_status='paid',
                          description=f'测试{category}')
        db.add(expense)
        db.flush()
        _add_move(db, ledger_id, date(2026, 6, 10),
                  [(account, Decimal(amount), Decimal('0')),
                   (BANK_DEPOSITS, Decimal('0'), Decimal(amount))],
                  source_type='expense', source_id=expense.id, name=f'EXP-{index}')
    db.commit()

    drift = _compare(_legacy(db), _dsl(db),
                     ('goods_repair', 'advertising', 'startup', 'entertainment', 'research'))
    assert not drift, f'5 个费用明细两路径不一致：{drift}'

    dsl = _dsl(db)
    assert Decimal(str(dsl['advertising'])) == Decimal('70.00')
    assert Decimal(str(dsl['research'])) == Decimal('100.00')


def test_expense_detail_synonyms_are_covered(db, ledger_id):
    """类别同义词必须命中同一个字段：「广告费和业务宣传费」也算广告费。"""
    from models import Expense

    for index, category in enumerate(['广告费', '业务宣传费', '广告费和业务宣传费'], start=1):
        expense = Expense(account_id=1, category=category,
                          functional_category='销售费用',
                          amount_l1=Decimal('10.00'),
                          expense_date_l1=datetime(2026, 6, 12),
                          payment_method='company', payment_status='paid',
                          description=f'同义词{category}')
        db.add(expense)
        db.flush()
        _add_move(db, ledger_id, date(2026, 6, 12),
                  [(SELLING_EXPENSES, Decimal('10.00'), Decimal('0')),
                   (BANK_DEPOSITS, Decimal('0'), Decimal('10.00'))],
                  source_type='expense', source_id=expense.id, name=f'SYN-{index}')
    db.commit()

    dsl = _dsl(db)
    assert Decimal(str(dsl['advertising'])) == Decimal('30.00'), '三个同义类别都应计入广告费'
    assert not _compare(_legacy(db), dsl, ('advertising',))


def test_unclassified_expense_is_not_counted_as_interest(db, ledger_id):
    """类别未命中的费用不能算进任何明细行——按名称猜分类会让数字依赖用户措辞。"""
    from models import Expense

    expense = Expense(account_id=1, category='其他',
                      functional_category='管理费用',
                      amount_l1=Decimal('500.00'),
                      expense_date_l1=datetime(2026, 6, 15),
                      payment_method='company', payment_status='paid',
                      description='类别不明的费用')
    db.add(expense)
    db.flush()
    _add_move(db, ledger_id, date(2026, 6, 15),
              [(ADMINISTRATIVE_EXPENSES, Decimal('500.00'), Decimal('0')),
               (BANK_DEPOSITS, Decimal('0'), Decimal('500.00'))],
              source_type='expense', source_id=expense.id, name='EXP-OTHER')
    db.commit()

    dsl = _dsl(db)
    for key in ('goods_repair', 'advertising', 'startup', 'entertainment', 'research'):
        assert Decimal(str(dsl[key])) == Decimal('0.00'), (
            f'类别「其他」不该计入 {key}，实得 {dsl[key]}')
    assert not _compare(_legacy(db), dsl,
                        ('goods_repair', 'advertising', 'startup', 'entertainment', 'research'))


def test_interest_matches_legacy_on_bank_inflow(db, ledger_id):
    """第③套账：有银行流水确认的利息——利息费用必须与 legacy 相等。

    legacy 的 `_bank_financial_details` 只认「来源是银行流水 + 方向 inflow」的
    6603 凭证行，不看摘要文字。DSL 的 `BankFinancial` 必须同一口径。
    """
    from models import BankAccount, BankTransaction

    bank = BankAccount(account_id=1, bank_name='测试银行', account_number='6222',
                       balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    # inflow：银行付款给我们的利息收入（财务费用贷方净额），legacy 记为利息
    txn = BankTransaction(
        account_id=1, bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal('88.00'), balance_after_l4=Decimal('88.00'),
        transaction_date_l1=datetime(2026, 6, 20), description='存款利息',
        flow_category_l2='operating', cash_flow_item_code_l2='CF09',
        is_reversed=False,
    )
    db.add(txn)
    db.flush()
    _add_move(db, ledger_id, date(2026, 6, 20),
              [(BANK_DEPOSITS, Decimal('88.00'), Decimal('0')),
               (FINANCIAL_EXPENSES, Decimal('0'), Decimal('88.00'))],
              source_type='bank_entry', source_id=txn.id, name='BANK-INT')
    db.commit()

    drift = _compare(_legacy(db), _dsl(db), ('interest_net_expense',))
    assert not drift, f'利息费用两路径不一致：{drift}'


def test_bank_outflow_is_not_interest(db, ledger_id):
    """方向为 outflow 的 6603 不是利息收入——不能因为科目是 6603 就算进来。"""
    from models import BankAccount, BankTransaction

    bank = BankAccount(account_id=1, bank_name='测试银行', account_number='6223',
                       balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    txn = BankTransaction(
        account_id=1, bank_account_id=bank.id, transaction_type='outflow',
        amount_l1=Decimal('120.00'), balance_after_l4=Decimal('0'),
        transaction_date_l1=datetime(2026, 6, 21), description='手续费',
        flow_category_l2='operating', cash_flow_item_code_l2='CF06',
        is_reversed=False,
    )
    db.add(txn)
    db.flush()
    _add_move(db, ledger_id, date(2026, 6, 21),
              [(FINANCIAL_EXPENSES, Decimal('120.00'), Decimal('0')),
               (BANK_DEPOSITS, Decimal('0'), Decimal('120.00'))],
              source_type='bank_entry', source_id=txn.id, name='BANK-FEE')
    db.commit()

    dsl = _dsl(db)
    assert Decimal(str(dsl['interest_net_expense'])) == Decimal('0.00'), (
        f'outflow 的手续费不该算作利息，实得 {dsl["interest_net_expense"]}')
    assert not _compare(_legacy(db), dsl, ('interest_net_expense',))


def test_all_twelve_fields_match_legacy_together(db, ledger_id):
    """12 个字段在同一份综合账本上一次性对拍——防止单项都对、合起来串账。"""
    from models import BankAccount, BankTransaction, Expense

    for code, amount in [
        (TAX_SURCHARGE_RESOURCE, '7.00'),
        (TAX_SURCHARGE_LAND_VALUE_ADDED, '8.00'),
        (TAX_SURCHARGE_PROPERTY, '9.00'),
        (TAX_SURCHARGE_URBAN_LAND_USE, '10.00'),
        (TAX_SURCHARGE_VEHICLE_AND_VESSEL, '11.00'),
        (TAX_SURCHARGE_STAMP_DUTY, '12.00'),
    ]:
        _add_move(db, ledger_id, date(2026, 6, 6),
                  [(code, Decimal(amount), Decimal('0')),
                   (BANK_DEPOSITS, Decimal('0'), Decimal(amount))],
                  name=f'MIX-{code}')

    for index, (category, account, amount) in enumerate([
        ('广告费', SELLING_EXPENSES, '40.00'),
        ('业务招待费', ADMINISTRATIVE_EXPENSES, '50.00'),
    ], start=1):
        expense = Expense(account_id=1, category=category,
                          functional_category='销售费用' if account == SELLING_EXPENSES else '管理费用',
                          amount_l1=Decimal(amount),
                          expense_date_l1=datetime(2026, 6, 18),
                          payment_method='company', payment_status='paid',
                          description=f'综合{category}')
        db.add(expense)
        db.flush()
        _add_move(db, ledger_id, date(2026, 6, 18),
                  [(account, Decimal(amount), Decimal('0')),
                   (BANK_DEPOSITS, Decimal('0'), Decimal(amount))],
                  source_type='expense', source_id=expense.id, name=f'MIX-EXP-{index}')

    bank = BankAccount(account_id=1, bank_name='测试银行', account_number='6224',
                       balance_l4=Decimal('0'))
    db.add(bank)
    db.flush()
    txn = BankTransaction(
        account_id=1, bank_account_id=bank.id, transaction_type='inflow',
        amount_l1=Decimal('25.00'), balance_after_l4=Decimal('25.00'),
        transaction_date_l1=datetime(2026, 6, 22), description='利息',
        flow_category_l2='operating', cash_flow_item_code_l2='CF09',
        is_reversed=False,
    )
    db.add(txn)
    db.flush()
    _add_move(db, ledger_id, date(2026, 6, 22),
              [(BANK_DEPOSITS, Decimal('25.00'), Decimal('0')),
               (FINANCIAL_EXPENSES, Decimal('0'), Decimal('25.00'))],
              source_type='bank_entry', source_id=txn.id, name='MIX-INT')
    db.commit()

    drift = _compare(_legacy(db), _dsl(db))
    assert not drift, f'12 个字段综合对拍不一致：{drift}'
