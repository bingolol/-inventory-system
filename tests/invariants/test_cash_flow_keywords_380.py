"""#380 — 银行流水与现金流水共用同一套 CF 分类规则。

修复前两份关键词表各写一份：同一句「营业收入」，银行给 CF01、现金给 CF02。
现在关键词、默认档、方向规则只在 `cash_flow_classifier.LEGACY_KEYWORD_RULES`
声明一处，本文件钉四件事：

1. 同描述、同方向、同活动分类且无显式来源时，银行与现金得到同一项目码（parity）；
2. 显式来源/对方科目/手工项目码的分流是具名规则，优先级高于关键词；
3. confirmed_only 路径继续「不确定不猜」，不因统一规则扩大推断范围；
4. 分类关键词只许出现在共享表里——现金侧恢复独立关键词表即红（护栏）。
"""
import ast
from pathlib import Path

import pytest

from crud.finance.cash_flow_classifier import (
    LEGACY_KEYWORD_RULES,
    _counter_account_rule,
    classify_bank_transaction,
    classify_cash_flow_transaction,
    classify_confirmed_cash_flow,
    legacy_keyword_code,
)
from enums import FlowCategory

CLASSIFIER = Path(__file__).resolve().parents[2] / 'backend' / 'crud' / 'finance' / 'cash_flow_classifier.py'


def _bank(description, direction, category=FlowCategory.OPERATING, **kwargs):
    from models import BankTransaction

    return BankTransaction(
        account_id=1, bank_account_id=1, transaction_type=direction,
        amount_l1=100, balance_after_l4=0, description=description,
        flow_category_l2=category, **kwargs,
    )


def _cash(description, direction, category=FlowCategory.OPERATING, **kwargs):
    from models import CashFlowTransaction

    return CashFlowTransaction(
        account_id=1, type=direction, amount_l1=100, description=description,
        flow_category_l2=category, **kwargs,
    )


@pytest.mark.parametrize(
    'description,direction,expected',
    [
        # #380 的原始复现：同一句「营业收入」必须同为 CF01
        ('营业收入', 'inflow', 'CF01'),
        ('销售商品收款', 'inflow', 'CF01'),
        ('收到货款', 'inflow', 'CF01'),
        ('收到往来款', 'inflow', 'CF02'),
        ('银行结息', 'inflow', 'CF02'),
        ('', 'inflow', 'CF02'),
        ('发放工资', 'outflow', 'CF04'),
        ('缴纳税费', 'outflow', 'CF05'),
        ('支付采购款', 'outflow', 'CF03'),
        ('银行手续费', 'outflow', 'CF06'),
        ('', 'outflow', 'CF06'),
    ],
)
def test_bank_and_cash_parity_on_shared_keywords(db, description, direction, expected):
    bank = classify_bank_transaction(db, _bank(description, direction))
    cash = classify_cash_flow_transaction(_cash(description, direction))

    assert bank == cash == expected, (description, direction, bank, cash)


def test_keyword_priority_is_one_shared_order(db):
    """「工资」早于「税」是共享表里的同一条次序，不允许两侧各排一套。"""
    description = '发放工资代扣个税'

    assert legacy_keyword_code('outflow', description) == 'CF04'
    assert classify_bank_transaction(db, _bank(description, 'outflow')) == 'CF04'
    assert classify_cash_flow_transaction(_cash(description, 'outflow')) == 'CF04'


def test_direction_rules_are_shared(db):
    """流入关键词不会跨到流出：流出描述「销售」只落默认档 CF06，不是 CF01。"""
    for description in ('销售', '营业收入'):
        assert classify_bank_transaction(db, _bank(description, 'outflow')) == 'CF06'
        assert classify_cash_flow_transaction(_cash(description, 'outflow')) == 'CF06'


def test_manual_item_code_wins_over_keywords(db):
    """手工指定的项目码是显式来源，优先级高于关键词推断。"""
    bank = _bank('营业收入', 'inflow', cash_flow_item_code_l2='CF12')
    cash = _cash('营业收入', 'inflow', cash_flow_item_code_l2='CF12')

    assert classify_bank_transaction(db, bank) == 'CF12'
    assert classify_cash_flow_transaction(cash) == 'CF12'


def test_counter_account_rule_is_named_and_wins_over_keywords(db):
    """对方科目只有银行存款与财务费用＝银行利息/手续费，命中即定档，不再看摘要。"""

    class _Snapshot:
        def source_account_codes(self, source_type, source_id):
            from account_codes import BANK_DEPOSITS, FINANCIAL_EXPENSES

            return {BANK_DEPOSITS, FINANCIAL_EXPENSES}

    snapshot = _Snapshot()
    from account_codes import BANK_DEPOSITS, FINANCIAL_EXPENSES

    assert _counter_account_rule({BANK_DEPOSITS, FINANCIAL_EXPENSES}, True) == 'CF02'
    assert _counter_account_rule({BANK_DEPOSITS, FINANCIAL_EXPENSES}, False) == 'CF06'
    assert _counter_account_rule({BANK_DEPOSITS, '6001'}, True) is None
    # 摘要命中「营业收入」，但对方科目是财务费用：对方科目规则优先
    assert classify_bank_transaction(
        db, _bank('营业收入', 'inflow'), snapshot=snapshot) == 'CF02'


def test_confirmed_only_does_not_guess(db):
    """确认分类模式不按摘要推断：只有显式码或已入账对方科目才算数。"""

    class _Snapshot:
        session = db

        def source_account_codes(self, source_type, source_id):
            return set()

    bank = _bank('销售货款到账', 'inflow')
    cash = _cash('销售货款到账', 'inflow')

    assert classify_bank_transaction(db, bank, confirmed_only=True) is None
    assert classify_confirmed_cash_flow(_Snapshot(), cash) is None
    # 显式码本身是确认过的事实，可以返回
    assert classify_bank_transaction(
        db, _bank('销售货款到账', 'inflow', cash_flow_item_code_l2='CF01'),
        confirmed_only=True) == 'CF01'


def test_dsl_snapshot_consumes_the_same_entry():
    """DSL 只读路径经 _snapshot 调同一分类入口，不另实现一份推断。"""
    snapshot_source = (
        Path(__file__).resolve().parents[2] / 'backend' / 'crud' / 'finance' / '_snapshot.py'
    ).read_text(encoding='utf-8')

    assert 'classify_cash_flow_transaction' in snapshot_source
    assert 'classify_bank_transaction' in snapshot_source


def test_keyword_literals_only_exist_in_the_shared_table():
    """护栏：分类关键词只许出现在 LEGACY_KEYWORD_RULES 里。

    现金侧若恢复一份独立关键词表（`if "销售" in desc ...`），该字面量会落在
    共享表之外，本用例即红。
    """
    tree = ast.parse(CLASSIFIER.read_text(encoding='utf-8'))
    keywords = {
        word
        for rules in LEGACY_KEYWORD_RULES.values()
        for _code, words in rules
        for word in words
    }
    allowed = set()
    for node in ast.walk(tree):
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(target, ast.Name) and target.id == 'LEGACY_KEYWORD_RULES'
               for target in targets):
            for literal in ast.walk(node.value):
                if isinstance(literal, ast.Constant):
                    allowed.add((literal.lineno, literal.col_offset))

    offenders = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value in keywords and (node.lineno, node.col_offset) not in allowed
    ]
    assert offenders == [], (
        '分类关键词出现在共享表之外，银行/现金会再次分叉：' + repr(offenders))


def test_each_direction_ends_with_a_default_rule():
    """每个方向的最后一项必须是默认档（空关键词），否则夜间流水会落空。"""
    for direction, rules in LEGACY_KEYWORD_RULES.items():
        assert rules[-1][1] == (), (direction, rules[-1])
