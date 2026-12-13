"""MCP add_bank_account 必须走 CreateBankAccount 命令层。

bank_accounts.balance_l4 是 NOT NULL 的 L4 派生列；旧实现直插 ORM 只给
bank_name/account_number，落库即 IntegrityError（NOT NULL 约束失败），
同时绕过「余额置 0 + 首账户同步期初 + 写审计」这套命令层规则。
"""
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id
from mcp_server import tools


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(),
        "instance_id": identity["instance_id"],
    })


def test_creates_account_with_zero_balance_and_audit(client, db):
    _bind_account()

    result = tools.add_bank_account({"bank_name": "测试银行", "account_number": "6222020000001"})

    assert result["ok"] is True
    account = db.query(models.BankAccount).filter(
        models.BankAccount.id == result["bank_account"]["id"],
    ).one()
    assert account.bank_name == "测试银行"
    assert account.account_number == "6222020000001"
    assert Decimal(str(account.balance_l4)) == Decimal("0.00")

    logs = db.query(models.OperationLog).filter(
        models.OperationLog.entity_type == "bank_account",
        models.OperationLog.entity_id == account.id,
    ).all()
    assert logs, "开户必须写审计日志"
    assert {row.operator for row in logs} == {"ai"}


def test_second_account_also_gets_zero_balance(client, db):
    _bind_account()

    tools.add_bank_account({"bank_name": "测试银行甲", "account_number": "6222020000002"})
    result = tools.add_bank_account({"bank_name": "测试银行乙", "account_number": "6222020000003"})

    accounts = db.query(models.BankAccount).all()
    assert len(accounts) == 2
    assert all(Decimal(str(a.balance_l4)) == Decimal("0.00") for a in accounts)
    assert result["bank_account"]["account_number"] == "6222020000003"


def test_account_number_is_required(client, db):
    _bind_account()

    with pytest.raises(BusinessError) as excinfo:
        tools.add_bank_account({"bank_name": "测试银行"})

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "account_number" in str(excinfo.value.data)
    assert db.query(models.BankAccount).count() == 0


def test_setup_basic_data_creates_bank_account_with_zero_balance(client, db):
    """setup_basic_data 的银行账户分支同样不能漏写 NOT NULL 的 balance_l4。"""
    _bind_account()

    result = tools.setup_basic_data({
        "bank_account": {"bank_name": "初始化银行", "account_number": "6222020000005"},
    })

    account = db.query(models.BankAccount).filter(
        models.BankAccount.id == result["result"]["bank_account"]["id"],
    ).one()
    assert account.bank_name == "初始化银行"
    assert Decimal(str(account.balance_l4)) == Decimal("0.00")


def test_dry_run_does_not_create_account(client, db):
    _bind_account()

    result = tools.add_bank_account({"bank_name": "预演银行", "account_number": "6222020000006",
                                     "dry_run": True})

    assert result["dry_run"] is True
    assert result["request"]["bank_name"] == "预演银行"
    assert "银行账户" in result["accounting_hint"]
    assert db.query(models.BankAccount).count() == 0


def test_setup_basic_data_dry_run_writes_nothing(client, db):
    _bind_account()

    result = tools.setup_basic_data({
        "customers": ["预演客户"],
        "bank_account": {"bank_name": "预演银行", "account_number": "6222020000007"},
        "dry_run": True,
    })

    assert result["dry_run"] is True
    assert result["request"]["customers"] == ["预演客户"]
    assert db.query(models.Customer).count() == 0
    assert db.query(models.BankAccount).count() == 0


def test_opening_balance_is_rejected(client, db):
    _bind_account()

    with pytest.raises(BusinessError) as excinfo:
        tools.add_bank_account({"bank_name": "测试银行", "account_number": "6222020000004",
                                "balance": 1000})

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "期初余额" in str(excinfo.value.data)
    assert db.query(models.BankAccount).count() == 0
