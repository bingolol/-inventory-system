"""#362 C1-1 / C1-2：现金流量表三个可信度结构，新路径与 legacy 逐项相等。

底稿除了 22 行金额，还要三件事才能交出去：现金流与账面不平的差、哪些流水没归好类、
每行金额由哪几笔流水构成。此前只有 legacy 的 `generate_cash_flow_statement` 提供，
所以底稿改不走引擎。

`reports/cash_flow_credibility.py` 把它们做成与取数路径无关的一层。legacy 现金流
生成器已随 #404 收口删除，本文件只钉本层自身的形状与金额，不再对拍已不存在的路径。
覆盖三种场景（票面 C1-3）：

1. 全部流水已确认分类 → 三个结构都空/零；
2. 有未确认分类的流水 → `classification_issues` 非空，且这些流水**不出现**在来源里；
3. 现金流期末与账面不平 → `cash_balance_diff` 非零。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from account_codes import BANK_DEPOSITS, CASH_ON_HAND, FINANCIAL_EXPENSES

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


def _snapshot(db):
    from crud.finance._snapshot import LedgerSnapshot
    return LedgerSnapshot(db, 1, bs_cutoff=PERIOD_END,
                          period_start=PERIOD_START, period_end=PERIOD_END)


def _new(db):
    """新路径：只用快照与引擎，不调 legacy 的取数函数。

    净流量从 DSL 的 CASH_FLOW 定义算（`net_cash_flow` 字段），这样整条链
    都不依赖 `generate_cash_flow_statement`。
    """
    from reports.cash_flow_credibility import cash_flow_credibility, cash_flow_values

    snapshot = _snapshot(db)
    dsl = cash_flow_values(snapshot)
    return cash_flow_credibility(snapshot, dsl)


def _refs_key(refs):
    """来源引用集合：按（类型, id）归一，顺序无关。"""
    keys = set()
    for ref in refs:
        ref_type = ref.get('type') or ref.get('entity_type') or ref.get('source_type')
        ref_id = ref.get('id') or ref.get('entity_id') or ref.get('source_id')
        keys.add((str(ref_type), int(ref_id) if ref_id is not None else None))
    return keys


def _add_bank_txn(db, *, amount, direction, item_code, day=15, description='流水'):
    from models import BankAccount, BankTransaction
    bank = db.query(BankAccount).filter(BankAccount.account_id == 1).first()
    if bank is None:
        bank = BankAccount(account_id=1, bank_name='测试银行', account_number='6222',
                           balance_l4=Decimal('0'))
        db.add(bank)
        db.flush()
    txn = BankTransaction(
        account_id=1, bank_account_id=bank.id, transaction_type=direction,
        amount_l1=Decimal(amount), balance_after_l4=Decimal('0'),
        transaction_date_l1=datetime(2026, 6, day), description=description,
        flow_category_l2='operating', cash_flow_item_code_l2=item_code,
        is_reversed=False,
    )
    db.add(txn)
    db.flush()
    return txn


def _add_cash_txn(db, *, amount, direction, item_code, day=16, description='现金流水'):
    from models import CashFlowTransaction
    txn = CashFlowTransaction(
        account_id=1, type=direction, amount_l1=Decimal(amount),
        flow_category_l2='operating', cash_flow_item_code_l2=item_code,
        description=description, transaction_date_l1=datetime(2026, 6, day),
    )
    db.add(txn)
    db.flush()
    return txn


# ═══ 场景 1：全部已确认分类 ═══

def test_confirmed_flows_have_no_issues_and_full_sources(db, ledger_id):
    """已确认分类的流水：无告警、来源齐全、差额为零。"""
    txn = _add_bank_txn(db, amount='880.00', direction='inflow', item_code='CF01')
    _add_move(db, ledger_id, date(2026, 6, 15),
              [(BANK_DEPOSITS, Decimal('880.00'), Decimal('0')),
               (CASH_ON_HAND, Decimal('0'), Decimal('0'))],
              source_type='receipt', source_id=1, name='RCPT-1')
    db.commit()

    new = _new(db)

    assert new['classification_issues'] == [], '已确认分类的流水不该产生告警'
    assert new['detail_sources'].get('CF01'), 'CF01 应有来源'
    assert new['cash_balance_diff'] == Decimal('0.00'), '账实一致时差额应为 0'


@pytest.mark.parametrize('direction,code,signed_amount', [
    ('inflow', 'CF02', Decimal('12.50')),
    ('outflow', 'CF06', Decimal('-8.25')),
])
def test_recognized_bank_entry_uses_posted_counterpart(
    db, ledger_id, direction, code, signed_amount
):
    """正式识别的利息/手续费按已过账对方科目确认分类，不依赖摘要或项目码。"""
    txn = _add_bank_txn(
        db, amount=str(abs(signed_amount)), direction=direction,
        item_code=None, description='银行识别流水')
    lines = [(FINANCIAL_EXPENSES, Decimal('0'), abs(signed_amount)),
             (BANK_DEPOSITS, abs(signed_amount), Decimal('0'))]
    if direction == 'outflow':
        lines = [(code_name, credit, debit) for code_name, debit, credit in lines]
    _add_move(db, ledger_id, date(2026, 6, 15), lines,
              source_type='bank_entry', source_id=txn.id, name='BANK-ENTRY')
    db.commit()

    new = _new(db)
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.engine import ReportEngine
    dsl = ReportEngine(confirmed_classification_only=True).execute(CASH_FLOW, _snapshot(db))

    assert new['classification_issues'] == []
    assert Decimal(str(dsl[code])) == signed_amount
    assert _refs_key(new['detail_sources'][code]) == {('bank_entry', txn.id)}


# ═══ 场景 2：有未确认分类的流水 ═══

def test_unconfirmed_flow_reported_and_excluded_from_sources(db, ledger_id):
    """未确认分类的流水：进告警、**不进来源**。

    这条是本票最容易做错的地方：如果未确认的流水也出现在来源里，载荷就自相矛盾
    ——「这笔没归好类」与「这笔算进了 CF01」同时成立。
    """

    txn = _add_bank_txn(db, amount='300.00', direction='outflow', item_code=None,
                        description='用途不明的转账')
    # 手工把项目代码清空，模拟「没归好类」：分类器无从确认
    txn.cash_flow_item_code_l2 = None
    db.commit()

    new = _new(db)

    assert new['classification_issues'], '未确认分类的流水必须进告警'
    # 未确认的流水不得出现在任何来源里
    all_source_ids = set()
    for refs in new['detail_sources'].values():
        all_source_ids |= _refs_key(refs)
    assert ('bank_entry', txn.id) not in all_source_ids, (
        '未确认分类的流水不该出现在 detail_sources 里')


def test_unconfirmed_flow_reported_for_cash_transactions(db, ledger_id):
    """现金流水同样要能被判为未确认。"""

    txn = _add_cash_txn(db, amount='120.00', direction='outflow', item_code=None,
                        description='现金用途不明')
    txn.cash_flow_item_code_l2 = None
    db.commit()

    new = _new(db)
    assert new['classification_issues'], '未确认分类的现金流水必须进告警'
    for refs in new['detail_sources'].values():
        assert ('cash_flow', txn.id) not in _refs_key(refs)


# ═══ 场景 3：现金流期末与账面不平 ═══

def test_bank_counter_account_confirms_classification_without_source_link(db, ledger_id):
    """银行流水未带 source_* 时，已入账凭证对方科目仍可确认分类，不误报未确认。"""
    from account_codes import FINANCIAL_EXPENSES
    txn = _add_bank_txn(db, amount='45.00', direction='outflow', item_code=None,
                        description='银行手续费')
    txn.cash_flow_item_code_l2 = None
    _add_move(db, ledger_id, date(2026, 6, 15), [
        (FINANCIAL_EXPENSES, Decimal('45.00'), Decimal('0')),
        (BANK_DEPOSITS, Decimal('0'), Decimal('45.00')),
    ], source_type='bank_entry', source_id=txn.id, name='BANK-FEE')
    db.commit()

    new = _new(db)
    assert new['classification_issues'] == []
    assert ('bank_entry', txn.id) in _refs_key(new['detail_sources']['CF06'])
    from reports.cash_flow_credibility import cash_flow_values
    assert cash_flow_values(_snapshot(db))['CF06'] == -45.0


def test_imbalance_between_flow_and_ledger_is_reported(db, ledger_id):
    """账面上有货币资金、但没有任何现金流水 → 差额非零。

    这正是 `cash_balance_diff` 存在的意义：独立账面读数（总账 1001/1002）
    与「现金流水逐笔累加」是两条不同来源，差额说明有一笔钱没走现金流通道。
    这里造的是「股东投入现金直接记总账、没录现金流水」——账上有钱，流水为零。
    """
    from account_codes import PAID_IN_CAPITAL
    _add_move(db, ledger_id, date(2026, 6, 10),
              [(BANK_DEPOSITS, Decimal('500.00'), Decimal('0')),
               (PAID_IN_CAPITAL, Decimal('0'), Decimal('500.00'))],
              source_type='manual', name='LEDGER-ONLY')
    db.commit()

    new = _new(db)

    assert new['cash_balance_diff'] != 0, '账面有钱但无现金流水，差额必须非零'


def test_balanced_book_has_zero_diff(db, ledger_id):
    """账面与现金流一致时差额为零——否则这个判据永远非零，等于没测。

    收款 250 同时记进总账（借银行、贷收入）与现金流水（CF01），两侧口径吻合。
    """
    from account_codes import MAIN_BUSINESS_INCOME
    _add_bank_txn(db, amount='250.00', direction='inflow', item_code='CF01')
    _add_move(db, ledger_id, date(2026, 6, 15),
              [(BANK_DEPOSITS, Decimal('250.00'), Decimal('0')),
               (MAIN_BUSINESS_INCOME, Decimal('0'), Decimal('250.00'))],
              source_type='receipt', source_id=1, name='RCPT-2')
    db.commit()

    new = _new(db)
    assert new['cash_balance_diff'] == Decimal('0.00'), (
        f'两侧一致时差额应为 0，实得 {new["cash_balance_diff"]}')


# ═══ 综合：三个结构一起出数 ═══

def test_all_three_structures_present_when_all_confirmed(db, ledger_id):
    """全部已确认分类时，三个结构齐全，差额按独立账面读数计算。"""
    from account_codes import MAIN_BUSINESS_INCOME
    _add_bank_txn(db, amount='600.00', direction='inflow', item_code='CF01')
    _add_cash_txn(db, amount='80.00', direction='outflow', item_code='CF06')
    _add_move(db, ledger_id, date(2026, 6, 15),
              [(BANK_DEPOSITS, Decimal('600.00'), Decimal('0')),
               (MAIN_BUSINESS_INCOME, Decimal('0'), Decimal('600.00'))],
              source_type='receipt', source_id=1, name='RCPT-3')
    db.commit()

    new = _new(db)

    # 银行收款 600 进了总账，现金支出 80 只有流水没有总账：差额 = 520 - 600。
    assert new['cash_balance_diff'] == Decimal('-80.00')
    assert new['classification_issues'] == []
    for code in ('CF01', 'CF06'):
        assert new['detail_sources'].get(code), f'{code} 应有来源'


def test_unconfirmed_flow_is_excluded_from_amounts_and_sources(db, ledger_id):
    """未确认流水既不进金额也不进来源。"""
    from account_codes import MAIN_BUSINESS_INCOME
    _add_bank_txn(db, amount='600.00', direction='inflow', item_code='CF01')
    odd = _add_bank_txn(db, amount='45.00', direction='outflow', item_code=None,
                        description='说不清的支出')
    odd.cash_flow_item_code_l2 = None
    _add_move(db, ledger_id, date(2026, 6, 15),
              [(BANK_DEPOSITS, Decimal('600.00'), Decimal('0')),
               (MAIN_BUSINESS_INCOME, Decimal('0'), Decimal('600.00'))],
              source_type='receipt', source_id=1, name='RCPT-4')
    db.commit()

    new = _new(db)
    from reports.cash_flow_credibility import cash_flow_values
    dsl = cash_flow_values(_snapshot(db))
    assert dsl['CF05'] == 0 and dsl['CF06'] == 0
    assert dsl['net_cash_flow'] == 600.0

    assert new['classification_issues'], '新路径必须报未确认流水'

    # 未确认的流水不得出现在新路径的来源里
    for refs in new['detail_sources'].values():
        assert ('bank_entry', odd.id) not in _refs_key(refs)

    from reports.definitions.cash_flow import CASH_FLOW
    from reports.engine import ReportEngine
    # 与生产同口径：底稿与可信度模块都按「确认分类」执行 CASH_FLOW，
    # 引擎默认走推断，所以这里必须显式声明，否则比的是另一条路径。
    dsl = ReportEngine(confirmed_classification_only=True).execute(CASH_FLOW, _snapshot(db))
    assert Decimal(str(dsl['net_cash_flow'])) == Decimal('600.00')
    assert Decimal(str(dsl['CF06'])) == Decimal('0.00')
    assert Decimal(str(dsl['CF05'])) == Decimal('0.00')
    all_refs = set()
    for refs in new['detail_sources'].values():
        all_refs |= _refs_key(refs)
    assert ('bank_entry', odd.id) not in all_refs


# ═══ 形态判据：底稿仍出满 22 行 ═══

def test_cwbb_cash_flow_statement_has_22_rows(db, ledger_id):
    """生产底稿的现金流量表仍出满 22 行；不再调用 legacy 由 G-59 静态护栏兜住。"""
    import crud.finance.cwbb_xqykjzz as cwbb
    from models import Account

    account = db.query(Account).filter(Account.id == 1).one()
    report = cwbb.generate_cwbb_xqykjzz(db, 1, 'monthly', '2026-06-30', account)
    assert len(report['cash_flow_statement']) == 22


def test_cwbb_unconfirmed_flow_marks_detail_rows_pending(db, ledger_id):
    """生产底稿：未确认流水不进金额，明细行 pending，告警带来源。"""
    import crud.finance.cwbb_xqykjzz as cwbb
    from models import Account
    txn = _add_bank_txn(db, amount='45.00', direction='outflow', item_code=None,
                        description='用途不明')
    txn.cash_flow_item_code_l2 = None
    db.commit()

    account = db.query(Account).filter(Account.id == 1).one()
    report = cwbb.generate_cwbb_xqykjzz(db, 1, 'monthly', '2026-06-30', account)
    issue = next(item for item in report['precheck']['issues']
                 if item['code'] == 'cash_flow_classification_missing')
    assert ('bank_entry', txn.id) in _refs_key(issue['sources'])
    for line_no in (1, 2, 3, 4, 5, 6):
        row = next(item for item in report['cash_flow_statement'] if item['line_no'] == line_no)
        assert row['period_amount'] is None
        assert row['period_status'] == 'pending'


def test_new_path_does_not_call_legacy_generator():
    """C1-1：新路径的**代码**里不得调用 legacy 生成器（文档字符串里的提及不算）。

    这条锁的是「新路径真的独立」：如果它内部又调了 legacy，等价性测试就变成
    「自己跟自己相等」，永远绿而毫无意义。
    """
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    path = root / 'backend' / 'reports' / 'cash_flow_credibility.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)
    assert 'generate_cash_flow_statement' not in called, (
        '新路径不得调用 legacy 生成器，否则等价性比对是自证')


def test_month_opening_excludes_first_day_and_is_shared_with_draft(db, ledger_id):
    from account_codes import PAID_IN_CAPITAL
    from crud.finance.cwbb_xqykjzz import generate_cwbb_xqykjzz
    from models import Account
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.engine import ReportEngine
    from services.report_statements import read_balance_sheet, read_cash_flow_statement

    for day, amount in [(date(2026, 5, 31), "123.45"), (date(2026, 6, 1), "10.01")]:
        _add_move(db, ledger_id, day, [
            (BANK_DEPOSITS, Decimal(amount), Decimal(0)),
            (PAID_IN_CAPITAL, Decimal(0), Decimal(amount)),
        ], name=str(day))
    _add_bank_txn(db, amount="10.01", day=1, direction="inflow", item_code="CF15")
    db.commit()
    raw = ReportEngine(confirmed_classification_only=True).execute(CASH_FLOW, _snapshot(db))
    assert (raw["beginning_cash"], raw["ending_cash"]) == (123.45, 133.46)
    statement = read_cash_flow_statement(db, 1, "2026-06-01", "2026-06-30")
    assert statement["beginning_cash_balance"] == Decimal("123.45")
    assert statement["ending_cash_balance"] == Decimal("133.46")
    assert statement["cash_balance_diff"] == 0
    report = generate_cwbb_xqykjzz(db, 1, "monthly", "2026-06-30", db.get(Account, 1))
    rows = {row["line_no"]: row["period_amount"] for row in report["cash_flow_statement"]}
    assert (Decimal(str(rows[21])), Decimal(str(rows[22]))) == (
        Decimal("123.45"), Decimal("133.46"))
    check = read_balance_sheet(db, 1, "2026-06-30", reconcile=True)["_reconciliation"]
    assert check["balance_check"] == {"identity": "self_evident", "matched": True}
    assert check["independent_verified"] == sum(
        f["identity"] == "independent" for f in check["fields"])
