"""月结防线收在命令层 dispatch 一个 seam 上的验收（#322 候选①）。

判据本体只有一处：`services.accounting_periods.is_period_closed`。本文件证明三件事：

1. **闸门真在命令层**：已月结期间的写命令在 dispatch 处被拒，HTTP 与 MCP 拿到同一个
   错误码，不再是一个入口放行、另一个入口拒绝。
2. **判据不再分叉**：`AccountPeriod.state='closed'` 表达月结时（旧 MCP 漏判）费用命令
   被拒；月结凭证已红冲时（旧 MCP 误判）费用命令放行。
3. **闸门不越界**：未声明 `business_date_field` 的命令不受影响；声明了但日期为 None
   时不拦（缺值仍由各命令自己的必填校验报）。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from account_codes import SELLING_EXPENSES
from errors import BusinessError, ErrorCode
from helpers import make_headers
from models import Expense
from models_finance import AccountMove, AccountPeriod, Ledger
from operation_result import EntityType
from services.accounting_periods import is_period_closed
from tests.unit.test_engine_period_close import post_manual_move

HEADERS = make_headers(operator="user")
CLOSED_MONTH = "2026-07"


def _expense_payload(expense_date: str, **extra):
    return {
        "functional_category": "管理费用",
        "payment_status": "unpaid",
        "category": "房租",
        "amount": "100.00",
        "expense_date": expense_date,
        "payment_method": "company",
        "description": "虚构月结防线测试",
        **extra,
    }


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _ledger(db):
    return db.query(Ledger).filter(Ledger.code == "test").one()


def _close_via_period_table(db, month=CLOSED_MONTH, state="closed"):
    """用期间表的关闭标记表达月结（旧 MCP 判据看不见的那一种表达）。

    幂等：类级夹具下同一期间只写一行（期间名按账本唯一）。
    """
    ledger_id = _ledger(db).id
    if db.query(AccountPeriod).filter(
            AccountPeriod.ledger_id == ledger_id,
            AccountPeriod.name == month).first():
        return
    year, mon = (int(part) for part in month.split("-"))
    start = date(year, mon, 1)
    end = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
    db.add(AccountPeriod(ledger_id=ledger_id, name=month,
                         date_start=start, date_end=end, state=state))
    db.commit()


def _bind_mcp_account():
    """把 MCP 的当前账本指到测试账本，工具才能跑 require_account_id。"""
    from helpers import get_account_id
    from mcp_server import tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account(
        {"account_id": get_account_id(), "instance_id": identity["instance_id"]})
    return tools


class TestAccountPeriodClosedGate:
    """期间表 state='closed' 表达月结：旧 MCP 判据漏判，费用命令被真写进库。"""

    @pytest.fixture
    def closed_period(self, db):
        _close_via_period_table(db)
        return db

    def test_expense_rejected_when_period_table_says_closed(self, client, closed_period):
        """漏判反例：期间表已关，费用命令必须在命令层被拒且不落任何行。"""
        db = closed_period
        assert is_period_closed(db, 1, date(2026, 7, 15)) is True

        response = client.post('/api/expenses', json=_expense_payload("2026-07-15"),
                               headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == CLOSED_MONTH, error
        assert "已月结" in error["message"], error["message"]
        db.expire_all()
        assert db.query(Expense).count() == 0, "已月结期间被拒后不得留下费用行"

    def test_http_and_mcp_return_the_same_code(self, client, closed_period):
        """分叉反例：同一笔已月结期间的费用，两个入口必须是同一个错误码。"""
        tools = _bind_mcp_account()

        http_response = client.post('/api/expenses', json=_expense_payload("2026-07-15"),
                                    headers=HEADERS)
        http_code = _error(http_response)["code"]

        with pytest.raises(BusinessError) as caught:
            tools.create_expense({
                "category": "房租", "functional_category": "管理费用",
                "amount": 100, "expense_date": "2026-07-15",
                "payment_method": "company", "description": "虚构月结防线测试",
            })
        mcp_code = caught.value.code.value

        assert http_code == mcp_code == ErrorCode.PERIOD_CLOSED.value, (http_code, mcp_code)
        closed_period.expire_all()
        assert closed_period.query(Expense).count() == 0, "两个入口都不得写库"


class TestReversedCloseVoucher:
    """月结凭证已红冲（只留 is_reversal=True 的行）：旧 MCP 误判成仍月结。"""

    @pytest.fixture
    def reversed_close(self, db):
        db.add(AccountMove(
            ledger_id=_ledger(db).id, move_type=EntityType.PERIOD_CLOSE.value,
            date_l1=date(2026, 7, 31), state="posted",
            source_type=EntityType.PERIOD_CLOSE.value, is_reversal=True,
        ))
        db.commit()
        return db

    def test_expense_allowed_when_close_voucher_is_reversed(self, client, reversed_close):
        """误判反例：唯一判据说未月结，费用命令放行；MCP 侧不得再说已月结。"""
        db = reversed_close
        assert is_period_closed(db, 1, date(2026, 7, 15)) is False

        tools = _bind_mcp_account()
        from mcp_server.tools import _check_business_date
        is_closed, _warnings = _check_business_date("2026-07-15", "create_expense")
        assert is_closed is False, "已红冲的月结凭证不能仍判成已月结"

        response = client.post('/api/expenses', json=_expense_payload("2026-07-15"),
                               headers=HEADERS)
        assert response.status_code == 200, response.text
        db.expire_all()
        assert db.query(Expense).count() == 1


class TestUndeclaredCommand:
    """未声明 business_date_field 的命令不受闸门影响（防误拦）。"""

    def test_command_without_declaration_still_writes(self, db):
        from commands.base import dispatch
        from commands.partner_commands import CreatePartner

        _close_via_period_table(db)
        assert is_period_closed(db, 1, date(2026, 7, 15)) is True

        assert getattr(CreatePartner, "business_date_field", None) is None
        partner = dispatch(CreatePartner(
            account_id=1, operator="test", partner_type="supplier",
            name="虚构供应商-未声明日期"), db)

        assert partner.id is not None, "未声明业务日期的命令不应被月结闸门拦截"


class TestMissingDeclaredDate:
    """声明了业务日期但取值为 None：闸门不拦，缺值由命令自己报。"""

    def test_update_without_expense_date_is_not_blocked(self, client, db):
        created = client.post('/api/expenses', json=_expense_payload("2026-08-10"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        expense_id = created.json()['entity_id']

        _close_via_period_table(db, month="2026-08")
        assert is_period_closed(db, 1, date(2026, 8, 10)) is True

        # 不带 expense_date 的更新：声明了但值为 None，闸门不拦
        updated = client.put(f'/api/expenses/{expense_id}',
                             json={"description": "只改说明"}, headers=HEADERS)
        assert updated.status_code == 200, updated.text
        db.expire_all()
        assert db.get(Expense, expense_id).description == "只改说明"

    def test_update_with_closed_period_date_is_blocked(self, client, db):
        """同一命令带上已月结期间日期时被拒，证明 UpdateExpense 的声明真接上了。"""
        created = client.post('/api/expenses', json=_expense_payload("2026-09-10"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        expense_id = created.json()['entity_id']

        _close_via_period_table(db, month="2026-09")

        blocked = client.put(f'/api/expenses/{expense_id}',
                             json={"expense_date": "2026-09-11"}, headers=HEADERS)
        assert blocked.status_code == 409, blocked.text
        error = _error(blocked)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == "2026-09", error
        db.expire_all()
        assert db.get(Expense, expense_id).expense_date_l1.date() == date(2026, 9, 10), \
            "被拒的更新不得改到业务日期"


class TestCashPaymentAndReceiptDeclared:
    """收付款命令也声明了业务日期：已月结期间的收付款在命令层被拒。"""

    def test_payment_in_closed_period_is_rejected(self, client, db):
        created = client.post('/api/expenses', json=_expense_payload("2026-10-10"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        expense_id = created.json()['entity_id']

        _close_via_period_table(db, month="2026-10")

        blocked = client.post('/api/payments', json={
            "withholding_tax_amount": 0, "payment_type": "expense",
            "related_entity_type": "expense", "related_entity_id": expense_id,
            "amount": "100.00", "payment_method": "company",
            "payment_date": "2026-10-10", "description": "虚构月结期付款",
        }, headers=HEADERS)
        assert blocked.status_code == 409, blocked.text
        error = _error(blocked)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == "2026-10", error

    def test_receipt_in_closed_period_is_rejected(self, client, db):
        _close_via_period_table(db, month="2026-11")

        blocked = client.post('/api/receipts', json={
            "receipt_type": "sale", "related_entity_type": "sale_order",
            "related_entity_id": 1, "amount": 100,
            "receipt_method": "company", "receipt_date": "2026-11-10",
            "description": "虚构月结期收款",
        }, headers=HEADERS)
        assert blocked.status_code == 409, blocked.text
        error = _error(blocked)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == "2026-11", error


class TestDryRunStillChecked:
    """预演也必须过同一套月结校验：预演不得放行必然失败的操作。"""

    @pytest.fixture
    def really_closed_june(self, db, client):
        """走真实月结链路关 2026-06：空期间不落 period_close 凭证，
        先布置 1 元销售费用让损益结转真过账。"""
        post_manual_move(db, _ledger(db).id,
                         [(SELLING_EXPENSES, Decimal("1.00"), Decimal("0"))],
                         datetime(2026, 6, 20))
        response = client.post('/api/finance/month-close',
                               json={'period': '2026-06', 'require_confirm': False},
                               headers=HEADERS)
        assert response.status_code == 200, response.text
        db.expire_all()
        assert is_period_closed(db, 1, date(2026, 6, 10)) is True
        return db

    def test_dry_run_expense_in_closed_period_is_rejected(self, client, really_closed_june):
        tools = _bind_mcp_account()

        with pytest.raises(BusinessError) as caught:
            tools.create_expense({
                "category": "房租", "functional_category": "管理费用",
                "amount": 100, "expense_date": "2026-06-10",
                "payment_method": "company", "dry_run": True,
            })

        assert caught.value.code is ErrorCode.PERIOD_CLOSED, caught.value.message
        really_closed_june.expire_all()
        assert really_closed_june.query(Expense).count() == 0, "预演本身不得写库"
