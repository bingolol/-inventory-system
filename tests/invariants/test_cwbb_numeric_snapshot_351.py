"""#351 底稿数值快照：三张表每一行的金额都钉死。

作用：底稿是报税用的对外报送数据，任何改动取数路径的重构都必须先证明
「数字一个都没变」。本文件用同一份基线账把三张表的全部行金额固化成期望值，
改取数来源后逐行比对，差异必须在这里显式更新——不允许静默漂移。

基线账与 tests/invariants/test_cwbb_draft_reconcile_265.py 的 book 同源
（资本金 10 万、借款 5 千、销售 1.13 万、成本 6 千、管理费 2 千，全部已过账）。

数值形态有两类，快照里分别钉住：
- 数字：这一行有事实可取，金额是 Decimal 的两位字符串；
- None：第四态（#248 D1）「本账套没有这个事实」——科目未建账或官方表样固有无取数行，
  与「事实为零」（'0.00'）是两回事，不能混。
"""
from datetime import date
from decimal import Decimal

import pytest

from account_codes import (
    ACCOUNTS_RECEIVABLE, ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS,
    MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, PAID_IN_CAPITAL,
    SHORT_TERM_LOANS, VAT_OUTPUT,
)


def _day(day):
    return date(2026, 6, day)


def _ledger_account_id(db, ledger_id, code):
    from models_finance import LedgerAccount
    return db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).one()[0]


def _add_move(db, ledger_id, on_date, lines, *, source_type="sale", name="MV"):
    from models_finance import AccountMove, AccountMoveLine
    move = AccountMove(ledger_id=ledger_id, move_type="entry", date_l1=on_date,
                       source_type=source_type, source_id=0, name=name, state="posted")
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


@pytest.fixture
def book(db, ledger_id):
    """基线账：全部过账、全部记在主科目、无期初存货。"""
    _add_move(db, ledger_id, _day(1), [
        (BANK_DEPOSITS, Decimal("100000"), Decimal("0")),
        (PAID_IN_CAPITAL, Decimal("0"), Decimal("100000")),
    ], source_type="opening", name="SNAP-CAP")
    _add_move(db, ledger_id, _day(2), [
        (BANK_DEPOSITS, Decimal("5000"), Decimal("0")),
        (SHORT_TERM_LOANS, Decimal("0"), Decimal("5000")),
    ], source_type="loan", name="SNAP-LOAN")
    _add_move(db, ledger_id, _day(10), [
        (ACCOUNTS_RECEIVABLE, Decimal("11300"), Decimal("0")),
        (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("10000")),
        (VAT_OUTPUT, Decimal("0"), Decimal("1300")),
    ], source_type="sale", name="SNAP-SALE")
    _add_move(db, ledger_id, _day(12), [
        (MAIN_BUSINESS_COST, Decimal("6000"), Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), Decimal("6000")),
    ], source_type="sale", name="SNAP-COGS")
    _add_move(db, ledger_id, _day(15), [
        (ADMINISTRATIVE_EXPENSES, Decimal("2000"), Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), Decimal("2000")),
    ], source_type="expense", name="SNAP-EXP")
    db.commit()
    return ledger_id


def _cwbb(db, report_type="monthly", report_date="2026-06-30"):
    from crud.finance import generate_cwbb_xqykjzz
    from models import Account
    account = db.query(Account).filter(Account.id == 1).one()
    return generate_cwbb_xqykjzz(db, 1, report_type, report_date, account)


def _amounts(rows, columns):
    """(行号, 行名) → {列: 金额或 None}。"""
    return {
        (row["line_no"], row["name"]): {col: row.get(col + "_amount") for col in columns}
        for row in rows
    }


def _normalize(value):
    """金额归一到「两位小数字符串」；None 保持 None（第四态「不适用」不是 0）。"""
    if value is None:
        return None
    return str(Decimal(str(value)).quantize(Decimal('0.01')))


def _assert_snapshot(actual, expected, sheet_name):
    """逐行比对；缺行、多行、金额变化都指名道姓。"""
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    assert not missing, f"{sheet_name} 缺行（映射表被删行？）：{missing}"
    assert not extra, f"{sheet_name} 多出未登记的行：{extra}"
    drift = []
    for key, expected_columns in expected.items():
        for column, want in expected_columns.items():
            got = _normalize(actual[key][column])
            if got != want:
                drift.append((key, column, want, got))
    assert not drift, (
        f"{sheet_name} 行金额发生漂移（改取数路径必须显式更新本快照）：\n"
        + "\n".join(f"  第 {key[0]} 行 {key[1]} 的 {column}：期望 {want}，实得 {got}"
                    for key, column, want, got in drift)
    )


ZERO = '0.00'

# ═══ 资产负债表（会小企01表）：期末 / 年初 ═══
# 年初列大量为 None：这些科目在本账套没有建账（第四态「不适用」），不是 0。
BALANCE_SHEET_SNAPSHOT = {
    (1, '货币资金'): {'end': '97000.00', 'start': '0.00'},
    (2, '短期投资'): {'end': None, 'start': None},
    (3, '应收票据'): {'end': None, 'start': None},
    (4, '应收账款'): {'end': '11300.00', 'start': '0.00'},
    (5, '预付账款'): {'end': ZERO, 'start': ZERO},
    (6, '应收股利'): {'end': None, 'start': None},
    (7, '应收利息'): {'end': None, 'start': None},
    (8, '其他应收款'): {'end': ZERO, 'start': ZERO},
    (9, '存货'): {'end': ZERO, 'start': ZERO},
    (10, '其中：原材料'): {'end': ZERO, 'start': ZERO},
    (11, '在产品'): {'end': ZERO, 'start': ZERO},
    (12, '库存商品'): {'end': ZERO, 'start': ZERO},
    (13, '周转材料'): {'end': None, 'start': None},
    (14, '其他流动资产'): {'end': ZERO, 'start': ZERO},
    (15, '流动资产合计'): {'end': '108300.00', 'start': '0.00'},
    (16, '长期债券投资'): {'end': None, 'start': None},
    (17, '长期股权投资'): {'end': None, 'start': None},
    (18, '固定资产原价'): {'end': ZERO, 'start': ZERO},
    (19, '减：累计折旧'): {'end': ZERO, 'start': ZERO},
    (20, '固定资产账面价值'): {'end': ZERO, 'start': ZERO},
    (21, '在建工程'): {'end': None, 'start': None},
    (22, '工程物资'): {'end': None, 'start': None},
    (23, '固定资产清理'): {'end': None, 'start': None},
    (24, '生产性生物资产'): {'end': None, 'start': None},
    (25, '无形资产'): {'end': ZERO, 'start': ZERO},
    (26, '开发支出'): {'end': None, 'start': None},
    (27, '长期待摊费用'): {'end': None, 'start': None},
    (28, '其他非流动资产'): {'end': None, 'start': None},
    (29, '非流动资产合计'): {'end': ZERO, 'start': ZERO},
    (30, '资产合计'): {'end': '108300.00', 'start': '0.00'},
    (31, '短期借款'): {'end': '5000.00', 'start': ZERO},
    (32, '应付票据'): {'end': None, 'start': None},
    (33, '应付账款'): {'end': ZERO, 'start': ZERO},
    (34, '预收账款'): {'end': ZERO, 'start': ZERO},
    (35, '应付职工薪酬'): {'end': ZERO, 'start': ZERO},
    (36, '应交税费'): {'end': '1300.00', 'start': ZERO},
    (37, '应付利息'): {'end': None, 'start': None},
    (38, '应付利润'): {'end': None, 'start': None},
    (39, '其他应付款'): {'end': ZERO, 'start': ZERO},
    (40, '其他流动负债'): {'end': None, 'start': None},
    (41, '流动负债合计'): {'end': '6300.00', 'start': ZERO},
    (42, '长期借款'): {'end': ZERO, 'start': ZERO},
    (43, '长期应付款'): {'end': None, 'start': None},
    (44, '递延收益'): {'end': None, 'start': None},
    (45, '其他非流动负债'): {'end': None, 'start': None},
    (46, '非流动负债合计'): {'end': ZERO, 'start': ZERO},
    (47, '负债合计'): {'end': '6300.00', 'start': ZERO},
    (48, '实收资本（或股本）'): {'end': '100000.00', 'start': ZERO},
    (49, '资本公积'): {'end': ZERO, 'start': ZERO},
    (50, '盈余公积'): {'end': ZERO, 'start': ZERO},
    (51, '未分配利润'): {'end': '2000.00', 'start': ZERO},
    (52, '所有者权益（或股东权益）合计'): {'end': '102000.00', 'start': ZERO},
    (53, '负债和所有者权益（或股东权益）总计'): {'end': '108300.00', 'start': ZERO},
}

# ═══ 利润表（会小企02表）：本期 / 本年累计（月报不展示上年） ═══
# 第 5 行「营业税」是官方表样固有无取数行（营改增后已废止），恒为 None。
INCOME_STATEMENT_SNAPSHOT = {
    (1, '一、营业收入'): {'period': '10000.00', 'cumulative': '10000.00'},
    (2, '减：营业成本'): {'period': '6000.00', 'cumulative': '6000.00'},
    (3, '税金及附加'): {'period': ZERO, 'cumulative': ZERO},
    (4, '其中：消费税'): {'period': ZERO, 'cumulative': ZERO},
    (5, '营业税'): {'period': None, 'cumulative': None},
    (6, '城市维护建设税'): {'period': ZERO, 'cumulative': ZERO},
    (7, '资源税'): {'period': ZERO, 'cumulative': ZERO},
    (8, '土地增值税'): {'period': ZERO, 'cumulative': ZERO},
    (9, '城镇土地使用税、房产税、车船税、印花税'): {'period': ZERO, 'cumulative': ZERO},
    (10, '教育费附加、矿产资源补偿费、排污费'): {'period': ZERO, 'cumulative': ZERO},
    (11, '销售费用'): {'period': ZERO, 'cumulative': ZERO},
    (12, '其中：商品维修费'): {'period': ZERO, 'cumulative': ZERO},
    (13, '广告费和业务宣传费'): {'period': ZERO, 'cumulative': ZERO},
    (14, '管理费用'): {'period': '2000.00', 'cumulative': '2000.00'},
    (15, '其中：开办费'): {'period': None, 'cumulative': None},
    (16, '业务招待费'): {'period': None, 'cumulative': None},
    (17, '研究费用'): {'period': None, 'cumulative': None},
    (18, '财务费用'): {'period': ZERO, 'cumulative': ZERO},
    (19, '其中：利息费用（收入以“-”号填列）'): {'period': ZERO, 'cumulative': ZERO},
    (20, '加：投资收益（损失以“-”号填列）'): {'period': None, 'cumulative': None},
    (21, '二、营业利润（亏损以“-”号填列）'): {'period': '2000.00', 'cumulative': '2000.00'},
    (22, '加：营业外收入'): {'period': ZERO, 'cumulative': ZERO},
    (23, '其中：政府补助'): {'period': None, 'cumulative': None},
    (24, '减：营业外支出'): {'period': ZERO, 'cumulative': ZERO},
    (25, '其中：坏账损失'): {'period': None, 'cumulative': None},
    (26, '无法收回的长期债券投资损失'): {'period': None, 'cumulative': None},
    (27, '无法收回的长期股权投资损失'): {'period': None, 'cumulative': None},
    (28, '自然灾害等不可抗力因素造成的损失'): {'period': None, 'cumulative': None},
    (29, '税收滞纳金'): {'period': ZERO, 'cumulative': ZERO},
    (30, '三、利润总额（亏损总额以“-”号填列）'): {'period': '2000.00', 'cumulative': '2000.00'},
    (31, '减：所得税费用'): {'period': ZERO, 'cumulative': ZERO},
    (32, '四、净利润（净亏损以“-”号填列）'): {'period': '2000.00', 'cumulative': '2000.00'},
}

# ═══ 现金流量表（会小企03表）：22 行全部有取数，基线账无现金流水 → 全 0 ═══
CASH_FLOW_SNAPSHOT = {
    (1, '销售产成品、商品、提供劳务收到的现金'): {'period': ZERO, 'cumulative': ZERO},
    (2, '收到其他与经营活动有关的现金'): {'period': ZERO, 'cumulative': ZERO},
    (3, '购买原材料、商品、接受劳务支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (4, '支付的职工薪酬'): {'period': ZERO, 'cumulative': ZERO},
    (5, '支付的税费'): {'period': ZERO, 'cumulative': ZERO},
    (6, '支付其他与经营活动有关的现金'): {'period': ZERO, 'cumulative': ZERO},
    (7, '经营活动产生的现金流量净额'): {'period': ZERO, 'cumulative': ZERO},
    (8, '收回短期投资、长期债券投资和长期股权投资收到的现金'): {'period': ZERO, 'cumulative': ZERO},
    (9, '取得投资收益收到的现金'): {'period': ZERO, 'cumulative': ZERO},
    (10, '处置固定资产、无形资产和其他非流动资产收回的现金净额'): {'period': ZERO, 'cumulative': ZERO},
    (11, '短期投资、长期债券投资和长期股权投资支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (12, '购建固定资产、无形资产和其他非流动资产支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (13, '投资活动产生的现金流量净额'): {'period': ZERO, 'cumulative': ZERO},
    (14, '取得借款收到的现金'): {'period': ZERO, 'cumulative': ZERO},
    (15, '吸收投资者投资收到的现金'): {'period': ZERO, 'cumulative': ZERO},
    (16, '偿还借款本金支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (17, '偿还借款利息支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (18, '分配利润支付的现金'): {'period': ZERO, 'cumulative': ZERO},
    (19, '筹资活动产生的现金流量净额'): {'period': ZERO, 'cumulative': ZERO},
    (20, '四、现金净增加额'): {'period': ZERO, 'cumulative': ZERO},
    (21, '加：期初现金余额'): {'period': ZERO, 'cumulative': ZERO},
    (22, '五、期末现金余额'): {'period': ZERO, 'cumulative': ZERO},
}


def test_balance_sheet_snapshot(book, db):
    """资产负债表 53 行逐行金额快照（期末 + 年初）。"""
    report = _cwbb(db)
    actual = _amounts(report['balance_sheet'], ('end', 'start'))
    assert len(actual) == len(BALANCE_SHEET_SNAPSHOT), (
        f'资产负债表行数应为 {len(BALANCE_SHEET_SNAPSHOT)}，实得 {len(actual)}')
    _assert_snapshot(actual, BALANCE_SHEET_SNAPSHOT, '资产负债表')


def test_income_statement_snapshot(book, db):
    """利润表 32 行逐行金额快照（本期 + 本年累计）。"""
    report = _cwbb(db)
    actual = _amounts(report['income_statement'], ('period', 'cumulative'))
    assert len(actual) == len(INCOME_STATEMENT_SNAPSHOT), (
        f'利润表行数应为 {len(INCOME_STATEMENT_SNAPSHOT)}，实得 {len(actual)}')
    _assert_snapshot(actual, INCOME_STATEMENT_SNAPSHOT, '利润表')


def test_cash_flow_statement_snapshot(book, db):
    """现金流量表 22 行逐行金额快照（本期 + 本年累计）。"""
    report = _cwbb(db)
    actual = _amounts(report['cash_flow_statement'], ('period', 'cumulative'))
    assert len(actual) == len(CASH_FLOW_SNAPSHOT), (
        f'现金流量表行数应为 {len(CASH_FLOW_SNAPSHOT)}，实得 {len(actual)}')
    _assert_snapshot(actual, CASH_FLOW_SNAPSHOT, '现金流量表')


def test_three_statements_are_balanced(book, db):
    """底稿自身的勾稽恒等式：资产 = 负债 + 权益；净利润 = 利润总额 − 所得税。"""
    report = _cwbb(db)
    bs = {row['line_no']: row for row in report['balance_sheet']}
    assert bs[30]['end_amount'] == bs[53]['end_amount'], '资产合计 ≠ 负债和所有者权益总计'
    is_rows = {row['line_no']: row for row in report['income_statement']}
    profit = Decimal(is_rows[30]['period_amount'])
    tax = Decimal(is_rows[31]['period_amount'])
    net = Decimal(is_rows[32]['period_amount'])
    assert net == profit - tax, '净利润 ≠ 利润总额 − 所得税费用'
