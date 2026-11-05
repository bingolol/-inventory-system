"""LedgerEngine 集成测试"""
import pytest
from datetime import date as date_obj
from decimal import Decimal
from models_finance import (
    Ledger, LedgerAccount, LedgerAccountBalance, AccountMove, AccountMoveLine,
)
from accounting_engine import AccountingError
from engine_ledger import LedgerEngine
from database import set_maintenance_mode
import domain.ledger_sign as ledger_sign
from domain.ledger_sign import signed_net

import uuid


@pytest.fixture(autouse=True)
def _maintenance_mode():
    set_maintenance_mode(True)
    yield
    set_maintenance_mode(False)

@pytest.fixture
def ledger(db):
    suffix = uuid.uuid4().hex[:8]
    l = Ledger(name="测试账本", type="company", code=f"test_{suffix}")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accounts(db, ledger):
    """创建科目树：一个父级非叶子 + 两个叶子子科目 + 库存现金"""
    parent = LedgerAccount(
        ledger_id=ledger.id, code="2000", name="测试负债类",
        account_type="liability", is_leaf=False,
    )
    db.add(parent)
    db.flush()

    child1 = LedgerAccount(
        ledger_id=ledger.id, code="2100", name="测试应付账款",
        account_type="liability_payable", is_leaf=True, parent_id=parent.id,
    )
    db.add(child1)
    db.flush()

    child2 = LedgerAccount(
        ledger_id=ledger.id, code="2101", name="测试其他应付款",
        account_type="liability", is_leaf=True, parent_id=parent.id,
    )
    db.add(child2)
    db.flush()

    cash = LedgerAccount(
        ledger_id=ledger.id, code="1001", name="库存现金",
        account_type="asset", is_leaf=True,
    )
    db.add(cash)
    db.flush()

    db.commit()
    return {"parent": parent, "child1": child1, "child2": child2, "cash": cash}


def make_line(db, account_id, debit=Decimal("0"), credit=Decimal("0"),
              partner_id=None, partner_type=None, move_date=None,
              ledger_id=1):
    """辅助：创建一条分录行（关联一个虚拟凭证）"""
    move = AccountMove(
        ledger_id=ledger_id, move_type="test",
        date_l1=move_date or date_obj(2026, 6, 1),
        state="draft",
    )
    db.add(move)
    db.flush()
    line = AccountMoveLine(
        move_id=move.id,
        ledger_account_id=account_id,
        debit_l2=debit,
        credit_l2=credit,
        partner_id=partner_id,
        partner_type=partner_type,
        amount_residual_l2=debit or credit,
    )
    db.add(line)
    db.flush()
    return line


class TestNonLeafAccountGuard:
    """非叶子科目不能记账"""

    def test_raises_on_non_leaf(self, db, accounts):
        engine = LedgerEngine(db)
        line = make_line(db, accounts["parent"].id, debit=Decimal("100"))
        with pytest.raises(AccountingError) as exc:
            engine.update_balance(line)
        assert exc.value.code == "NON_LEAF_ACCOUNT"

    def test_passes_on_leaf(self, db, accounts):
        engine = LedgerEngine(db)
        line = make_line(db, accounts["child1"].id, debit=Decimal("100"))
        engine.update_balance(line)
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["child1"].id
        ).first()
        assert bal is not None
        assert bal.balance_l4 == Decimal("100")


class TestLeafBalanceUpdate:
    """叶子科目余额更新正确"""

    def test_debit_increases_balance(self, db, accounts):
        engine = LedgerEngine(db)
        line = make_line(db, accounts["child1"].id, debit=Decimal("200"))
        engine.update_balance(line)
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["child1"].id
        ).first()
        assert bal.balance_l4 == Decimal("200")
        assert bal.debit_total_l4 == Decimal("200")
        assert bal.credit_total_l4 == Decimal("0")

    def test_credit_decreases_balance(self, db, accounts):
        engine = LedgerEngine(db)
        line1 = make_line(db, accounts["child1"].id, debit=Decimal("500"))
        engine.update_balance(line1)
        line2 = make_line(db, accounts["child1"].id, credit=Decimal("300"))
        engine.update_balance(line2)
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["child1"].id
        ).first()
        assert bal.balance_l4 == Decimal("200")
        assert bal.debit_total_l4 == Decimal("500")
        assert bal.credit_total_l4 == Decimal("300")

    def test_multiple_leaf_accounts_independent(self, db, accounts):
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["child1"].id, debit=Decimal("100")))
        engine.update_balance(make_line(db, accounts["child2"].id, debit=Decimal("200")))
        db.commit()

        b1 = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["child1"].id
        ).first().balance_l4
        b2 = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["child2"].id
        ).first().balance_l4
        assert b1 == Decimal("100")
        assert b2 == Decimal("200")


class TestCashBalanceCheck:
    """库存现金(1001)硬性余额不足校验"""

    def test_cash_negative_raises(self, db, accounts):
        engine = LedgerEngine(db)
        # 先存 100 现金
        engine.update_balance(make_line(db, accounts["cash"].id, debit=Decimal("100")))
        db.commit()
        # 试图取出 200 → 余额不足
        line = make_line(db, accounts["cash"].id, credit=Decimal("200"))
        with pytest.raises(AccountingError) as exc:
            engine.update_balance(line)
        assert exc.value.code == "INSUFFICIENT_BALANCE"

    def test_cash_exact_withdrawal_ok(self, db, accounts):
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["cash"].id, debit=Decimal("100")))
        db.commit()
        engine.update_balance(make_line(db, accounts["cash"].id, credit=Decimal("100")))
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["cash"].id
        ).first()
        assert bal.balance_l4 == Decimal("0")

    def test_receivable_negative_allowed(self, db, accounts):
        """应收账款(asset_receivable)允许负数（视为预收）
        child1 是 liability_payable，但我们用 cash 的 code=1001 硬编码检查，
        所以应收账款类型即使负也不会报错。
        """
        engine = LedgerEngine(db)
        # 创建一个 asset_receivable 类型的科目
        receivable = LedgerAccount(
            ledger_id=accounts["child1"].ledger_id, code="1122", name="应收账款",
            account_type="asset_receivable", is_leaf=True,
        )
        db.add(receivable)
        db.flush()
        db.commit()

        # 贷方 > 借方 → 余额为负（客户多付=预收），不应报错
        line = make_line(db, receivable.id, credit=Decimal("500"))
        engine.update_balance(line)
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == receivable.id
        ).first()
        assert bal.balance_l4 == Decimal("-500")


class TestGetBalance:
    """查询余额"""

    def test_leaf_without_date(self, db, accounts):
        """负债类科目借方 300 是冲减，正常方向余额为 −300（贷方为正）。"""
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["child1"].id, debit=Decimal("300")))
        db.commit()
        bal = engine.get_balance(accounts["child1"].id)
        assert bal == Decimal("-300")

    def test_leaf_with_date_asset(self, db, accounts):
        """资产类科目 date 查询：balance = debit - credit"""
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["cash"].id, debit=Decimal("300")))
        db.commit()
        bal = engine.get_balance(accounts["cash"].id, date="2026-06-01")
        assert bal == Decimal("300")

    def test_leaf_with_date_liability(self, db, accounts):
        """负债类科目正常余额在贷方：借方 300 是冲减，读数应为 −300（贷方为正）。

        带 date 与不带 date 都按 domain/ledger_sign 唯一表定号——同一科目换入参
        只许换数额，不许换符号约定。库内 balance_l4 仍是「借−贷」净值（+300），
        翻号由读接口统一做。
        """
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["child1"].id, debit=Decimal("300")))
        db.commit()
        bal = engine.get_balance(accounts["child1"].id, date="2026-06-01")
        assert bal == Decimal("-300")
        assert bal == engine.get_balance(accounts["child1"].id)

    def test_dated_balance_matches_manual_fold_for_every_type(self, db, accounts, ledger):
        """不变量：同一科目同一截止日，带 date 查询 == 不带 date（balance_l4 净值
        按唯一表翻号）== 按分录行净值定号——两条分支不得给出相反符号。

        覆盖 asset/liability_payable/liability/equity/income/asset_contra/expense
        各一档：费用归借方是 #258 拍板口径里唯一相对旧实现的翻新，必须在这条
        不变量里有档位。
        """
        engine = LedgerEngine(db)
        extra = [
            LedgerAccount(ledger_id=ledger.id, code="3001", name="实收资本",
                          account_type="equity", is_leaf=True),
            LedgerAccount(ledger_id=ledger.id, code="6001", name="主营业务收入",
                          account_type="income", is_leaf=True),
            LedgerAccount(ledger_id=ledger.id, code="1602", name="累计折旧",
                          account_type="asset_contra", is_leaf=True),
            LedgerAccount(ledger_id=ledger.id, code="6401", name="主营业务成本",
                          account_type="expense", is_leaf=True),
        ]
        db.add_all(extra)
        db.flush()

        for account in [accounts["cash"], accounts["child1"], accounts["child2"], *extra]:
            # 两行单边分录：借 500 / 贷 200 → 净值 +300（借贷互斥的行级约束不放过同一行双值）
            engine.update_balance(make_line(db, account.id, debit=Decimal("500")))
            engine.update_balance(make_line(db, account.id, credit=Decimal("200")))
            db.commit()

            rows = db.query(AccountMoveLine).filter(
                AccountMoveLine.ledger_account_id == account.id).all()
            manual_net = sum((Decimal(str(row.debit_l2 or 0)) - Decimal(str(row.credit_l2 or 0))
                              for row in rows), Decimal("0"))
            expected = signed_net(manual_net, account.account_type)

            dated = engine.get_balance(account.id, date="2026-06-30")
            assert dated == expected, (
                f"{account.account_type} 带 date 余额 {dated} 与净值定号 {expected} 不一致")
            assert engine.get_balance(account.id) == expected, (
                f"{account.account_type} 不带 date 的 balance_l4 定号与净值定号不一致")
            assert dated == engine.get_balance(account.id), (
                f"{account.account_type} 两条入参给出不同符号，口径又分叉了")

    def test_expense_side_flip_turns_the_pinned_balances_red(self, db, accounts, ledger,
                                                             monkeypatch):
        """反证：把唯一表里 expense 挪回贷方为正，上面钉的正向余额必须翻红。

        费用归借方是 #258 拍板口径；这条证明引擎读的是活表（调用时取判定），
        口径表被翻动的第一现场就是本文件全部正向期望翻红，而不是静默绿灯。
        """
        expense = LedgerAccount(ledger_id=ledger.id, code="6401", name="主营业务成本",
                                account_type="expense", is_leaf=True)
        db.add(expense)
        db.flush()
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, expense.id, debit=Decimal("500")))
        engine.update_balance(make_line(db, expense.id, credit=Decimal("200")))
        db.commit()
        assert engine.get_balance(expense.id) == Decimal("300")
        assert engine.get_balance(expense.id, date="2026-06-30") == Decimal("300")

        monkeypatch.setattr(ledger_sign, "DEBIT_NORMAL_TYPES",
                            ledger_sign.DEBIT_NORMAL_TYPES - {"expense"})
        assert engine.get_balance(expense.id) == Decimal("-300")
        assert engine.get_balance(expense.id, date="2026-06-30") == Decimal("-300")

    def test_leaf_with_date_before_move(self, db, accounts):
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["child1"].id, debit=Decimal("300")))
        db.commit()
        bal = engine.get_balance(accounts["child1"].id, date="2026-05-01")
        assert bal == Decimal("0")


class TestTrialBalance:
    """试算平衡表"""

    def test_basic_trial_balance(self, db, accounts):
        engine = LedgerEngine(db)
        engine.update_balance(make_line(db, accounts["child1"].id, debit=Decimal("400")))
        engine.update_balance(make_line(db, accounts["child2"].id, credit=Decimal("400")))
        db.commit()

        tb = engine.get_trial_balance(accounts["child1"].ledger_id, date="2026-12-31")
        assert tb["balanced"] is True
        assert tb["total_debit"] == Decimal("400")
        assert tb["total_credit"] == Decimal("400")
        assert len(tb["rows"]) == 2
