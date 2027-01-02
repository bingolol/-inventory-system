"""月结防线收在命令层 dispatch 一个 seam 上的验收（#322 候选①）。

判据本体只有一处：`services.accounting_periods.is_period_closed`。本文件证明四件事：

1. **闸门真在命令层**：已月结期间的写命令在 dispatch 处被拒，HTTP 与 MCP 拿到同一个
   错误码，不再是一个入口放行、另一个入口拒绝。
2. **判据不再分叉**：`AccountPeriod.state='closed'` 表达月结时（旧 MCP 漏判）费用命令
   被拒；月结凭证已红冲时（旧 MCP 误判）费用命令放行。
3. **闸门不越界**：未声明 `business_date_field` 的命令不受影响；声明了但日期为 None
   时不拦（缺值仍由各命令自己的必填校验报）。
4. **MCP 自研判据全部收编**：`batch_depreciate` / `month_end_close` / 红冲前置提示三处
   原本各写一份 `source_type=period_close` 计数，现在都调唯一入口。
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from account_codes import SELLING_EXPENSES
from errors import BusinessError, ErrorCode
from helpers import make_headers
from models import Expense
from models_finance import AccountMove, AccountPeriod, Ledger
from operation_result import EntityType
from services.accounting_periods import is_period_closed
from utils.period import period_bounds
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
    # AccountPeriod stores inclusive real accounting dates, not the exclusive
    # right boundary of a query window. Use the same canonical monthly bounds.
    start, end = period_bounds(month)
    db.add(AccountPeriod(ledger_id=ledger_id, name=month,
                         date_start=start, date_end=end, state=state))
    db.commit()


def _reversed_close_voucher(db, month):
    """只留一张已红冲的 period_close 凭证：唯一判据应判未月结。"""
    year, mon = (int(part) for part in month.split("-"))
    end = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
    db.add(AccountMove(
        ledger_id=_ledger(db).id, move_type=EntityType.PERIOD_CLOSE.value,
        date_l1=end, state="posted",
        source_type=EntityType.PERIOD_CLOSE.value, is_reversal=True,
    ))
    db.commit()


def _unclose(db, month):
    """撤掉期间表的关闭标记，用于「先录成功、再月结、后重试」的场景布置。"""
    db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == _ledger(db).id,
        AccountPeriod.name == month,
    ).delete()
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
        # 单拒（#343）：同一笔费用只允许一条 PERIOD_CLOSED，文案唯一来自闸门；
        # 服务层校验不再判月结——合法费用直调不抛任何错（月结只归闸门管）。
        assert error["data"]["action"] == "直接补录", error
        from services.expense_entry import validate_expense_entry
        from schemas.expense import ExpenseCreate
        validate_expense_entry(db, 1, ExpenseCreate(
            functional_category="管理费用", category="房租", amount="100.00",
            expense_date="2026-07-15", payment_method="company",
            payment_status="unpaid"))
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


class TestBusinessDateDeclarationMandatory:
    """业务日期必答（#343）：不声明 = 派发即报错；显式 NO_BUSINESS_DATE 才放行。"""

    def test_undeclared_command_is_rejected_by_gate(self, db):
        """未作答的命令在闸门处报编程错误，不再静默不受管。"""
        from dataclasses import dataclass
        from commands.base import Command, _assert_period_open

        @dataclass
        class _UndeclaredProbe(Command):
            payload: str = ""

        with pytest.raises(RuntimeError, match="未声明 business_date_field"):
            _assert_period_open(
                _UndeclaredProbe(account_id=1, operator="user"), db)

    def test_explicit_no_business_date_writes_through_closed_period(self, db):
        """显式 NO_BUSINESS_DATE 的命令（主数据维护）在已月结期间照常写入。"""
        from commands.base import NO_BUSINESS_DATE, dispatch
        from commands.partner_commands import CreatePartner

        _close_via_period_table(db)
        assert is_period_closed(db, 1, date(2026, 7, 15)) is True

        assert getattr(CreatePartner, "business_date_field", None) is NO_BUSINESS_DATE
        partner = dispatch(CreatePartner(
            account_id=1, operator="user", partner_type="supplier",
            name="虚构供应商-显式无业务日期"), db)

        assert partner.id is not None, "显式不受管的命令不应被月结闸门拦截"


class TestMissingDeclaredDate:
    """声明了业务日期但取值为 None：闸门不拦，缺值由命令自己报。"""

    def test_update_without_expense_date_cannot_override_posted_record(self, client, db):
        created = client.post('/api/expenses', json=_expense_payload("2026-08-10"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        expense_id = created.json()['entity_id']

        _close_via_period_table(db, month="2026-08")
        assert is_period_closed(db, 1, date(2026, 8, 10)) is True

        before = db.get(Expense, expense_id).description
        updated = client.put(f'/api/expenses/{expense_id}',
                             json={"description": "只改说明"}, headers=HEADERS)
        assert updated.status_code == 403, updated.text
        assert updated.json()["error"]["code"] == "READONLY_DATA"
        db.expire_all()
        assert db.get(Expense, expense_id).description == before

    def test_update_with_closed_period_date_is_blocked(self, client, db):
        """改业务日期先被「进凭证字段不可改」拦住（比月结更早、更根本）。

        业务日期一进凭证就不可原地改，正确做法是冲红重做；这条断言钉住的是
        「用户不会被引导去改日期绕过月结」，而不是哪道闸先响。月结闸门本身
        由 CreateExpense 与收付款的用例覆盖。
        """
        created = client.post('/api/expenses', json=_expense_payload("2026-09-10"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        expense_id = created.json()['entity_id']

        _close_via_period_table(db, month="2026-09")

        blocked = client.put(f'/api/expenses/{expense_id}',
                             json={"expense_date": "2026-09-11"}, headers=HEADERS)
        assert blocked.status_code == 422, blocked.text
        error = _error(blocked)
        assert "expense_date" in (error["data"].get("fields") or []), error
        assert error["data"].get("correct_action") == "reverse_then_recreate", error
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


class TestIdempotentReplayBeatsGate:
    """幂等重放优先于月结闸门：重试一笔已成功的写入不该被期间状态拦成 409。"""

    @pytest.fixture
    def closed_april(self, db):
        _close_via_period_table(db, month="2026-04")
        return db

    def test_retry_with_same_request_id_returns_first_result(self, client, closed_april):
        """录一笔 → 月结 → 同 request_id 重试：返回首次结果，落库仍 1 笔。"""
        db = closed_april
        request_id = "probe-replay-001"

        # 月结前先录成功
        _unclose(db, "2026-04")
        first = client.post('/api/expenses',
                            json=_expense_payload("2026-04-10", request_id=request_id),
                            headers=HEADERS)
        assert first.status_code == 200, first.text
        first_id = first.json()['entity_id']
        _close_via_period_table(db, month="2026-04")
        db.expire_all()
        assert is_period_closed(db, 1, date(2026, 4, 10)) is True

        # 期间月结后同 request_id 重试：幂等重放先短路，拿到首次结果而非 409
        retried = client.post('/api/expenses',
                              json=_expense_payload("2026-04-10", request_id=request_id),
                              headers=HEADERS)
        assert retried.status_code == 200, retried.text
        body = retried.json()
        assert body['entity_id'] == first_id, body
        assert body['changes']['replayed'] is True, body
        db.expire_all()
        assert db.query(Expense).count() == 1, "幂等重放不得重复入账"

    def test_new_request_id_in_closed_period_is_still_rejected(self, client, closed_april):
        """闸门没失效：换一个 request_id 在已月结期间录同内容，仍被 PERIOD_CLOSED 拒。"""
        db = closed_april
        _unclose(db, "2026-04")
        # 与上一条用例的内容刻意不同（金额/摘要），避开 60 秒同内容重复窗口
        first = client.post('/api/expenses',
                            json=_expense_payload("2026-04-10", request_id="probe-replay-002",
                                                  amount="300.00",
                                                  description="虚构月结期已录费用"),
                            headers=HEADERS)
        assert first.status_code == 200, first.text
        _close_via_period_table(db, month="2026-04")
        db.expire_all()

        # 换 request_id 且换内容，确保被拒的原因只能是月结闸门
        blocked = client.post('/api/expenses',
                              json=_expense_payload("2026-04-10", request_id="probe-replay-003",
                                                    amount="200.00",
                                                    description="虚构月结期另一笔"),
                              headers=HEADERS)
        assert blocked.status_code == 409, blocked.text
        assert _error(blocked)["code"] == "PERIOD_CLOSED", blocked.text
        db.expire_all()
        # 按 request_id 过滤后计数，不依赖前序用例留下的行：
        # 只数本用例的两次提交，第一次必须落库、第二次（被闸门拒）必须不落
        assert db.query(Expense).filter(
            Expense.request_id == "probe-replay-002").count() == 1, \
            "第一次提交应落库"
        assert db.query(Expense).filter(
            Expense.request_id == "probe-replay-003").count() == 0, \
            "被闸门拒的新写入不得落库"


    def test_malformed_closed_period_range_fails_closed_without_new_business(self, client, closed_april):
        """The former fixture's next-month first day is invalid historical evidence."""
        from models_finance import AccountMoveLine
        from sqlalchemy import select

        db = closed_april
        month = "2026-04"
        start, end = period_bounds(month)
        ledger_id = _ledger(db).id
        period = db.query(AccountPeriod).filter_by(ledger_id=ledger_id, name=month).one()
        assert period.date_start == start and period.date_end == end and period.state == "closed"
        bad_id = period.id
        # Explicit synthetic damage to the real fixture row, even when run
        # after other class-scoped cases. Never create a second ambiguous row.
        period.date_end = end + timedelta(days=1)
        db.commit()
        try:
            assert period.date_end == date(2026, 5, 1)
            tables = (Expense.__table__, AccountMove.__table__, AccountMoveLine.__table__)
            before = tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id)))
                           for table in tables)
            with pytest.raises(BusinessError) as caught:
                is_period_closed(db, 1, date(2026, 4, 10))
            assert caught.value.code is ErrorCode.DATA_INTEGRITY_ERROR
            db.rollback()

            blocked = client.post("/api/expenses", json=_expense_payload("2026-04-10",
                request_id="probe-malformed-period", description="会计期间异常不得猜测并写入"), headers=HEADERS)
            assert blocked.status_code == 409, blocked.text
            assert _error(blocked)["code"] == "DATA_INTEGRITY_ERROR"
            db.expire_all()
            assert tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id)))
                         for table in tables) == before
            original = db.get(AccountPeriod, bad_id)
            assert original.date_start == start and original.date_end == date(2026, 5, 1)
            assert original.state == "closed"
        finally:
            # Restore only our synthetic damage before another class case.
            db.rollback()
            original = db.get(AccountPeriod, bad_id)
            original.date_end = end
            db.commit()


    def test_direct_handler_call_also_replays(self, db, closed_april):
        """不经 dispatch 直接实例化 Handler 时，handler 内的幂等兜底同样生效。

        派发器已在闸门之前短路，HTTP 路径走不到 handler 的这段兜底；
        只有直接实例化 Handler 的调用路径（不经过 dispatch）才依赖它。
        去掉这段兜底，本用例会重复建单而不是返回首次结果。
        """
        from commands.cash_commands import CreateExpense, CreateExpenseHandler
        from schemas.expense import ExpenseCreate

        request_id = "probe-replay-direct"
        _unclose(db, "2026-04")
        # 内容与同类其他用例不同，避开 60 秒同内容重复窗口
        payload = ExpenseCreate(**_expense_payload(
            "2026-04-10", request_id=request_id, amount="450.00",
            description="虚构直接调用 Handler 的幂等重放"))
        first = CreateExpenseHandler().handle(
            CreateExpense(account_id=1, operator="user", expense=payload), db)
        db.commit()
        _close_via_period_table(db, month="2026-04")

        again = CreateExpenseHandler().handle(
            CreateExpense(account_id=1, operator="user", expense=payload), db)

        assert again['entity_id'] == first['entity_id'], again
        assert again['changes']['replayed'] is True, again
        db.expire_all()
        assert db.query(Expense).filter(Expense.request_id == request_id).count() == 1


class TestMcpOwnJudgmentsConsolidated:
    """MCP 内另两处自研月结判据（batch_depreciate / month_end_close）已收编到唯一入口。

    两处原本都是「按 source_type=period_close 计数、要求 state='posted'」：
    期间表 state='closed' 表达月结时漏判（放行重复折旧/重复月结），
    月结凭证已红冲时误判（拒绝正常操作）。这里两个反例都要钉住。
    """

    def test_batch_depreciate_rejected_when_period_table_says_closed(self, db):
        """漏判反例：期间表已关，重复折旧必须被拒。"""
        tools = _bind_mcp_account()
        _close_via_period_table(db, month="2026-05")

        with pytest.raises(BusinessError) as caught:
            tools.batch_depreciate({"period": "2026-05"})

        assert caught.value.code is ErrorCode.PERIOD_CLOSED, caught.value.message
        assert caught.value.data["period"] == "2026-05", caught.value.data

    def test_month_end_close_repeat_is_idempotent_when_period_table_says_closed(self, db):
        """期间表已关时，MCP 跟随命令层幂等重跑，不新增结转凭证。"""
        tools = _bind_mcp_account()
        post_manual_move(db, _ledger(db).id,
                         [(SELLING_EXPENSES, Decimal("1.00"), Decimal("0"))],
                         datetime(2026, 8, 20))
        db.commit()
        _close_via_period_table(db, month="2026-08")

        first = tools.month_end_close({"period": "2026-08", "require_confirm": False})
        assert first["ok"] is True, first
        close_moves = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.is_reversal == False,
            AccountMove.date_l1 >= date(2026, 8, 1),
            AccountMove.date_l1 < date(2026, 9, 1),
        ).count()
        second = tools.month_end_close({"period": "2026-08", "require_confirm": False})
        assert second["ok"] is True, second
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.is_reversal == False,
            AccountMove.date_l1 >= date(2026, 8, 1),
            AccountMove.date_l1 < date(2026, 9, 1),
        ).count() == close_moves
        assert close_moves >= 1, "必须存在真实损益结转，幂等断言才有分母"

    def test_batch_depreciate_allowed_when_close_voucher_is_reversed(self, db):
        """误判反例：月结凭证已红冲，折旧不得再被判成「已月结」。"""
        tools = _bind_mcp_account()
        # 同类前序用例可能已写期间表，先撤掉，只留红冲凭证这一种表达
        _unclose(db, "2026-05")
        _reversed_close_voucher(db, month="2026-05")
        assert is_period_closed(db, 1, date(2026, 5, 1)) is False

        result = tools.batch_depreciate({"period": "2026-05", "dry_run": True})

        assert result["dry_run"] is True, result
        assert result["already_closed"] is False, result

    def test_month_end_close_allowed_when_close_voucher_is_reversed(self, db):
        """误判反例：月结凭证已红冲，月结不得再被判成「重复月结」。

        必须真的布景「已红冲的 period_close 凭证」——只 _unclose 撤掉期间表时，
        判据靠「期间表本来就没行」也能通过，与宣称的红冲场景无关。
        """
        tools = _bind_mcp_account()
        _unclose(db, "2026-05")
        _reversed_close_voucher(db, month="2026-05")
        assert is_period_closed(db, 1, date(2026, 5, 1)) is False

        result = tools.month_end_close({"period": "2026-05", "dry_run": True})

        assert result["dry_run"] is True, result
        assert result["already_closed"] is False, result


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


class TestGateOnlyAtDispatch:
    """写拦截只在 dispatch 一处：Handler 内不再重复判月结（#439）。"""

    def test_direct_handler_write_through_closed_period_dispatch_rejects(self, db):
        from commands.base import dispatch
        from commands.cash_commands import CreateExpense, CreateExpenseHandler
        from schemas.expense import ExpenseCreate

        _close_via_period_table(db, month="2026-02")
        assert is_period_closed(db, 1, date(2026, 2, 10)) is True

        payload = ExpenseCreate(**_expense_payload(
            "2026-02-10", amount="123.45", description="虚构直调Handler月结期"))
        created = CreateExpenseHandler().handle(
            CreateExpense(account_id=1, operator="user", expense=payload), db)
        db.commit()
        assert created["entity_id"] is not None, "直接调 Handler 不经派发闸门，不应被月结拦"

        with pytest.raises(BusinessError) as caught:
            dispatch(CreateExpense(
                account_id=1, operator="user",
                expense=ExpenseCreate(**_expense_payload(
                    "2026-02-10", amount="234.56", description="虚构dispatch月结期"))), db)
        assert caught.value.code is ErrorCode.PERIOD_CLOSED, caught.value.message
