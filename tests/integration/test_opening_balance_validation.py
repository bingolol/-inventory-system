"""期初余额校验回归测试

验证：资产 = 负债 + 权益 的校验包含非流动资产和非流动负债
"""
import pytest
from decimal import Decimal
from commands.base import dispatch
from commands.finance_commands import CreateOpeningBalance
from errors import BusinessError
from models import Account


@pytest.fixture(autouse=True)
def _fresh_tables_per_test(fresh_tables):
    """本文件五个用例各自独立建期初；dispatch 自带事务后写入跨用例存活，
    累积的期初会让后建用例先撞上遮蔽确认而测不到目标校验。"""
    yield


@pytest.fixture
def account(db):
    return db.query(Account).first()


class TestCreateOpeningBalanceValidation:
    """创建期初余额校验：资产负债表恒等式必须成立才放行"""

    @pytest.mark.parametrize("date, balances, label", [
        pytest.param(
            "2026-11-01",
            {"bank_balance": "100", "accounts_payable": "60", "paid_in_capital": "40"},
            "流动资产 100 = 负债 60 + 权益 40", id="basic"),
        pytest.param(
            "2026-11-02",
            {"bank_balance": "100", "fixed_assets_original": "50",
             "accumulated_depreciation": "10", "accounts_payable": "60",
             "paid_in_capital": "80"},
            "总资产 100+50-10=140 = 负债 60 + 权益 80", id="fixed_asset"),
        pytest.param(
            "2026-11-03",
            {"bank_balance": "100", "intangible_assets_original": "30",
             "accumulated_amortization": "5", "accounts_payable": "50",
             "long_term_borrowings": "20", "paid_in_capital": "55"},
            "总资产 100+30-5=125 = 负债 50+20 + 权益 55", id="intangible"),
    ])
    def test_balanced_opening_balance_passes(self, db, account, date, balances, label):
        """三种资产构成都平衡时都要放行，且流动资产原值落库。

        非流动资产那两档是判别输入：若校验漏算固定资产/无形资产，
        这两档的「不平衡」会变成「平衡」而放过，本用例会红。
        流动资产用银行存款充当：期初现金入口未开放，带现金的期初在更早一道闸门就被拒。
        """
        kwargs = {key: Decimal(value) for key, value in balances.items()}
        cmd = CreateOpeningBalance(
            account_id=account.id,
            operator="user",
            date=date,
            **kwargs,
        )
        result = dispatch(cmd, db)
        assert result is not None, label
        assert result.bank_balance_l1 == Decimal("100"), "期初银行存款未落库"

    @pytest.mark.parametrize("date, balances, label", [
        pytest.param(
            "2026-11-04",
            {"bank_balance": "100", "accounts_payable": "60", "paid_in_capital": "30"},
            "资产 100 ≠ 负债 60 + 权益 30", id="unbalanced_basic"),
        pytest.param(
            "2026-11-05",
            {"bank_balance": "100", "fixed_assets_original": "50",
             "accumulated_depreciation": "10", "accounts_payable": "60",
             "paid_in_capital": "40"},
            "总资产 140 ≠ 负债 60 + 权益 40（非流动资产必须计入校验）",
            id="unbalanced_non_current"),
    ])
    def test_unbalanced_opening_balance_rejected(self, db, account, date, balances, label):
        """不平衡必须拒：第二档专钉「非流动资产必须计入校验」。

        若固定资产被漏算，第二档的 100 == 60+40 会成立而放过，本用例会红。
        """
        kwargs = {key: Decimal(value) for key, value in balances.items()}
        cmd = CreateOpeningBalance(
            account_id=account.id,
            operator="user",
            date=date,
            **kwargs,
        )
        with pytest.raises(BusinessError) as exc_info:
            dispatch(cmd, db)
        assert exc_info.value.code == "BALANCE_SHEET_UNBALANCED", label
