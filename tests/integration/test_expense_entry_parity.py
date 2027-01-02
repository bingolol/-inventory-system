"""费用录入：两个入口同一笔业务必须得到同一业务结果（费用样板验收）。

本文件钉的是「入口一致性」这一层，不是某一侧的单独行为：

1. 缺业务日期 / 缺分类 / 缺付款方式 → HTTP 与 MCP 都明确拒绝，都不补默认值；
2. 显式零金额 → 按同一业务规则校验，不能与「缺金额」混为一谈；
3. 已月结期间录入 → 两个入口给出一致的业务拒绝（同一错误码、同一期间）；
4. 正常录入 → 入账效果一致（凭证行一致），审计能识别 AI 操作；
5. 执行中失败 → 不留下半笔业务或半张凭证；
6. 幂等键与重复确认出口 → 两个入口都能用、都按同一判据；
7. 付款方式合法值与付款状态派生 → 两个入口同一结果，状态不由调用方决定。

判据来源：`docs/架构/单一真相源原则.md` §2.9（缺值抛 TRUTH_SOURCE_FIELD_MISSING，
0 是金额值不是空值）、`services/accounting_periods.is_period_closed`（月结唯一入口）。
"""
import asyncio
import json
from decimal import Decimal

import itertools
import uuid

import pytest

import database
import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers, field
from models import Expense
from models_finance import AccountMove, AccountMoveLine
from mcp_server import account_context, server, tools
from test_support.auth import ensure_test_user, issue_test_token

ACCOUNT_DATE = "2026-09-10"


def _set_account(db, monkeypatch):
    """仅明确调用 MCP 的测试签入真实合成成员，并使用发现的实际永久 UID。"""
    aid = get_account_id()
    user = ensure_test_user(db, account_id=aid, username="expense-parity-member", role="user")
    assert user.account_id == aid and user.role == "user"
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", issue_test_token(db, user))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    book, = context["accounts"]
    assert book["id"] == aid and len(book["ledger_uid"]) == 32
    selected = tools.set_current_account({
        "account_id": aid, "instance_id": context["identity"]["instance_id"], "ledger_uid": book["ledger_uid"],
    })
    assert selected["ok"] and selected["current_account"] == book
    return book


def _all_table_snapshot(db, *, include_auth_audit=True):
    db.expire_all()
    return tuple(
        (table.name, tuple(tuple(row) for row in db.execute(
            table.select().order_by(*table.primary_key.columns))))
        for table in database.Base.metadata.sorted_tables
        if include_auth_audit or table.name != "auth_audit_logs"
    )


def _http_body(**overrides):
    body = {
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": "100.00",
        "expense_date": ACCOUNT_DATE,
        "payment_method": "company",
        "payment_status": "unpaid",
    }
    body.update(overrides)
    return body


def _mcp_body(**overrides):
    body = {
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": 100.00,
        "expense_date": ACCOUNT_DATE,
        "payment_method": "company",
    }
    body.update(overrides)
    return body


_EXPENSE_SEQ = itertools.count(1)


def _distinct_body(**overrides):
    """每次调用给一个不同描述，让每笔费用在业务上确实是另一笔。

    命令层有「60 秒内同内容重复」闸，判据含描述；同一个类里的用例共享同一个
    类级数据库，同描述连录会撞闸。描述不参与本文件任何断言，只用来区分单据。
    """
    overrides.setdefault("description", f"集成用例-{next(_EXPENSE_SEQ)}")
    return _http_body(**overrides)


def _expense_count(client):
    return client.get("/api/expenses", headers=make_headers()).json()["total"]


def _move_count(client):
    return client.get("/api/finance/journal/moves", headers=make_headers()).json()["total"]


def _mcp_error(payload):
    with pytest.raises(BusinessError) as caught:
        tools.create_expense(payload)
    return caught.value


def _error_code(response):
    """取错误码：普通路由在顶层 error，走 OperationResult 信封的塞在 entity 里。"""
    body = response.json()
    if isinstance(body.get("error"), dict):
        return body["error"]["code"]
    entity = body.get("entity") or {}
    if isinstance(entity.get("error"), dict):
        return entity["error"]["code"]
    return None


def _entity(response):
    """取成功响应体：走 OperationResult 信封时在 entity 里，否则就是顶层。"""
    body = response.json()
    entity = body.get("entity")
    return entity if isinstance(entity, dict) else body


def _changes(response):
    """取成功响应的 changes：AI 网关会把 changes 提到 state_after，两处都认。"""
    body = response.json()
    changes = body.get("state_after")
    if isinstance(changes, dict) and changes:
        return changes
    return _entity(response).get("changes") or {}


def _error_data(response):
    """取错误详情：普通路由在顶层 error，走 OperationResult 信封的塞在 entity 里。"""
    body = response.json()
    if isinstance(body.get("error"), dict):
        return body["error"]
    entity = body.get("entity") or {}
    if isinstance(entity.get("error"), dict):
        return entity["error"]
    raise AssertionError(f"响应里没有错误详情：{body}")


def _close_period(client, period):
    response = client.post("/api/finance/month-close",
                           json={"period": period, "require_confirm": False},
                           headers=make_headers())
    assert response.status_code == 200, response.text
    return response


class Test缺失必填项两个入口一致拒绝:
    """缺值不许补默认值：HTTP 与 MCP 都必须拒，且错误码指得出缺的是哪个字段。"""

    @pytest.mark.parametrize("field", ["expense_date", "category", "payment_method"])
    def test_http_拒绝缺必填项(self, client, field):
        body = _http_body()
        body.pop(field)
        expenses_before = _expense_count(client)
        response = client.post("/api/expenses", headers=make_headers(), json=body)
        assert response.status_code in (400, 422), response.text
        # 钉死同一个错误码，而不是「是错误就算过」：宽断言会把两个入口不一致洗成绿
        assert _error_code(response) == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value, response.text
        assert _expense_count(client) == expenses_before

    @pytest.mark.parametrize("field", ["expense_date", "category", "payment_method"])
    def test_mcp_拒绝缺必填项(self, client, db, field, monkeypatch):
        _set_account(db, monkeypatch)
        body = _mcp_body()
        body.pop(field)
        expenses_before = _expense_count(client)
        error = _mcp_error(body)
        assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING, (field, error.code)
        assert _expense_count(client) == expenses_before

    @pytest.mark.parametrize("field", ["expense_date", "category", "payment_method",
                                       "amount", "functional_category"])
    def test_两个入口对同一缺项给同一个错误码(self, client, db, field, monkeypatch):
        """同一笔缺项业务，HTTP 与 MCP 必须报同一个码——这是「两个入口同一结果」的核心判据。"""
        http_body = _http_body()
        http_body.pop(field)
        response = client.post("/api/expenses", headers=make_headers(), json=http_body)

        _set_account(db, monkeypatch)
        mcp_body = _mcp_body()
        mcp_body.pop(field)
        mcp_error = _mcp_error(mcp_body)

        assert _error_code(response) == mcp_error.code.value, \
            (field, _error_code(response), mcp_error.code)

    def test_mcp_缺业务日期不按今天补(self, client, db, monkeypatch):
        """缺日期必须问，不许用今天：错误里要指出缺的是业务日期。"""
        _set_account(db, monkeypatch)
        error = _mcp_error({k: v for k, v in _mcp_body().items() if k != "expense_date"})
        text = f"{error.message}{error.data}"
        assert "日期" in text, text


class Test零金额与缺失可区分:
    """0 是金额值不是空值：显式 0 走「金额必须大于 0」的业务拒绝，不是「缺值」。"""

    def test_http_显式零金额被业务规则拒绝(self, client):
        expenses_before = _expense_count(client)
        response = client.post("/api/expenses", headers=make_headers(),
                               json=_http_body(amount="0"))
        # 钉 422 + VALIDATION_ERROR + 「金额必须大于 0」：
        # 只断 `in (400, 422)` 时，「显式 0 被当成缺字段」也满足，
        # 而本类要证的正是「0 是金额值不是空值」
        assert response.status_code == 422, response.text
        error = field(response.json(), "error")
        assert error["code"] == "VALIDATION_ERROR", error
        assert "金额必须大于 0" in error["data"]["details"], error
        assert _expense_count(client) == expenses_before

    def test_mcp_显式零金额与缺失报不同错误(self, client, db, monkeypatch):
        _set_account(db, monkeypatch)
        missing = _mcp_error({k: v for k, v in _mcp_body().items() if k != "amount"})
        zero = _mcp_error(_mcp_body(amount=0))
        assert missing.code != zero.code, (missing.code, zero.code)


class Test已月结期间两个入口一致拒绝:
    """月结判断只有一个入口：services.accounting_periods.is_period_closed。"""

    def test_两个入口都给一致的业务拒绝(self, client, db, monkeypatch):
        # 先录一笔，月结才会真的生成损益结转凭证（空账本月结不产生任何标记）
        first = client.post("/api/expenses", headers=make_headers(),
                            json=_http_body(amount="100.00"))
        assert first.status_code == 200, first.text
        _close_period(client, "2026-09")

        expenses_before = _expense_count(client)
        moves_before = _move_count(client)

        http_response = client.post("/api/expenses", headers=make_headers(),
                                    json=_http_body())
        assert http_response.status_code == 409, http_response.text
        assert _error_code(http_response) == ErrorCode.PERIOD_CLOSED.value, http_response.text

        _set_account(db, monkeypatch)
        mcp_error = _mcp_error(_mcp_body())
        assert mcp_error.code == ErrorCode.PERIOD_CLOSED, mcp_error.code

        assert _expense_count(client) == expenses_before
        assert _move_count(client) == moves_before


class Test正常录入两个入口入账一致:
    def test_正常录入生成同一组凭证行(self, client, db, monkeypatch):
        # 两笔描述不同：master 的 60 秒同内容重复闸按描述匹配，同描述会被判重复。
        # 凭证行只由科目与金额决定，描述不同不影响本用例要比的「入账效果一致」。
        http_response = client.post("/api/expenses", headers=make_headers(),
                                    json=_http_body(amount="100.00",
                                                    description="HTTP 入口登记"))
        assert http_response.status_code == 200, http_response.text

        _set_account(db, monkeypatch)
        mcp_result = tools.create_expense(_mcp_body(amount=100.00,
                                                    description="MCP 入口登记"))
        assert mcp_result["ok"] is True, mcp_result

        db.expire_all()
        moves = (db.query(AccountMove)
                 .filter(AccountMove.source_type == "expense")
                 .order_by(AccountMove.id.asc()).all())
        # 下面取 moves[-2] / moves[-1] 做对照，所以必须恰好 2 条；
        # `>= 2` 下多出一张凭证时会静默取到最后两张、漏掉中间那张
        assert len(moves) == 2, [m.id for m in moves]
        first, second = moves[-2], moves[-1]
        lines_first = _lines_of(db, first.id)
        lines_second = _lines_of(db, second.id)
        assert _signature(lines_first) == _signature(lines_second), (lines_first, lines_second)

    def test_审计能识别AI操作(self, client, db, monkeypatch):
        _set_account(db, monkeypatch)
        tools.create_expense(_mcp_body())
        db.expire_all()
        operators = {row.operator for row in db.query(models.OperationLog).all()}
        assert "ai" in operators, operators


def _lines_of(db, move_id):
    from models_finance import LedgerAccount
    rows = (db.query(AccountMoveLine, LedgerAccount.code)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(AccountMoveLine.move_id == move_id)
            .order_by(AccountMoveLine.id.asc()).all())
    return [(code, line) for line, code in rows]


def _signature(lines):
    return sorted((code, str(line.debit_l2), str(line.credit_l2)) for code, line in lines)


class Test执行中失败不留半笔:
    def test_非法分类不留下业务与凭证(self, client, db):
        expenses_before = _expense_count(client)
        moves_before = _move_count(client)
        response = client.post("/api/expenses", headers=make_headers(),
                               json=_http_body(category="随手写的类别"))
        assert response.status_code in (400, 422), response.text
        assert _expense_count(client) == expenses_before
        assert _move_count(client) == moves_before

    def test_缺垫付人时整笔回滚(self, client, db):
        expenses_before = _expense_count(client)
        moves_before = _move_count(client)
        response = client.post("/api/expenses", headers=make_headers(),
                               json=_http_body(payment_method="private_advance"))
        assert response.status_code in (400, 422), response.text
        assert _expense_count(client) == expenses_before
        assert _move_count(client) == moves_before


class Testdry_run不得跳过校验:
    """dry_run 通过不能被解释为正式入账一定成功：预演也必须跑完同一套业务校验。"""

    def test_已月结期间dry_run仍被拒(self, client, db, monkeypatch):
        first = client.post("/api/expenses", headers=make_headers(),
                            json=_http_body(amount="100.00"))
        assert first.status_code == 200, first.text
        _close_period(client, "2026-09")
        _set_account(db, monkeypatch)
        error = _mcp_error(_mcp_body(dry_run=True))
        assert error.code == ErrorCode.PERIOD_CLOSED, error.code

    def test_非法分类dry_run仍被拒(self, client, db, monkeypatch):
        _set_account(db, monkeypatch)
        error = _mcp_error(_mcp_body(category="随手写的类别", dry_run=True))
        # 实测非法分类由 EXPENSE_CATEGORY_INVALID 拦下（不是兜底的 VALIDATION_ERROR），
        # 与 test_非法分类走精确断言 那条一致
        assert error.code is ErrorCode.EXPENSE_CATEGORY_INVALID, error.code


class Test工具不得静默改写调用方入参:
    """工具是适配层：可选的合法入参要么生效、要么明确报错，不许悄悄丢掉。"""

    def test_调用方字典不被工具修改(self, client, db, monkeypatch):
        _set_account(db, monkeypatch)
        payload = _mcp_body(dry_run=True)
        snapshot = dict(payload)
        tools.create_expense(payload)
        assert payload == snapshot, "工具改了调用方传入的 dict"

    def test_可选字段被透传而不是丢弃(self, client, db, monkeypatch):
        """currency 要进模型：外币应明确拒绝，不能因字段被丢弃而静默按 CNY 入账。"""
        _set_account(db, monkeypatch)
        error = _mcp_error(_mcp_body(currency="USD"))
        assert error.code is ErrorCode.VALIDATION_ERROR, error.code
        assert "CNY" in error.message, error.message

    def test_垫付信息缺一不可(self, client, db, monkeypatch):
        """给了垫付人但没给垫付日期，仍要按垫付规则拒绝，不能因字段半缺而跳过校验。"""
        _set_account(db, monkeypatch)
        error = _mcp_error(_mcp_body(payment_method="private_advance",
                                     advancer_name="张三"))
        assert error.code is ErrorCode.VALIDATION_ERROR, error.code
        assert "垫付" in error.message, error.message


class Test参数转换入口自己就判合法值:
    """build_expense 承诺「先判缺值、再判合法值」，两个判据都要在转换阶段生效。

    这条防的是一类静默漏判：模型本身不写死枚举（为了两个入口错误码一致），
    于是非法值能顺利构造出模型对象，直到命令层才被拒。转换阶段漏判时，
    MCP 的 dry_run 会「预演通过」而正式执行失败——正是父票要消灭的形状。
    """

    def test_非法类别在转换阶段被拒(self):
        from services.expense_entry import build_expense

        with pytest.raises(BusinessError) as caught:
            build_expense({"category": "咨询费", "functional_category": "管理费用",
                           "amount": 3000, "expense_date": "2026-11-06",
                           "payment_method": "company"})
        assert caught.value.code is ErrorCode.EXPENSE_CATEGORY_INVALID

    def test_非法功能分类在转换阶段被拒(self):
        from services.expense_entry import build_expense

        with pytest.raises(BusinessError) as caught:
            build_expense({"category": "其他", "functional_category": "营业成本",
                           "amount": 100, "expense_date": "2026-11-06",
                           "payment_method": "company"})
        assert caught.value.code is ErrorCode.EXPENSE_FUNCTIONAL_CATEGORY_INVALID

    def test_非法付款方式在转换阶段被拒(self):
        """付款方式决定贷方走 2202 还是 2241：非法值不拦会直接记错科目。"""
        from services.expense_entry import build_expense

        with pytest.raises(BusinessError) as caught:
            build_expense({"category": "办公用品", "functional_category": "管理费用",
                           "amount": 100, "expense_date": "2026-11-06",
                           "payment_method": "cash"})
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "company" in caught.value.message
        assert "private_advance" in caught.value.message

    def test_合法值正常通过(self):
        """合法入参能建单，且「其他」分类与金额原样落库。

        付款状态派生不在这里钉：下一条 test_付款状态派生只有付款方式一个判据
        已用 company/private_advance 两种输入钉住派生函数，本条只钉建单成功。
        """
        from services.expense_entry import build_expense

        expense = build_expense({"category": "其他", "functional_category": "管理费用",
                                 "amount": 100, "expense_date": "2026-11-06",
                                 "payment_method": "company"})
        assert expense.category == "其他"
        assert Decimal(str(expense.amount)) == Decimal("100")

    def test_付款状态派生只有付款方式一个判据(self):
        """派生函数本身要按付款方式给两种值：公司付款未付、个人垫付已付。

        钉函数级判据而不是只钉落库值：个人垫付建单后还会由垫付明细重算状态，
        只看落库值的话，把派生写死成「未付」也照样绿——判据就退化了。
        """
        from services.expense_entry import build_expense, resolve_payment_status

        company = build_expense({"category": "其他", "functional_category": "管理费用",
                                 "amount": 100, "expense_date": "2026-11-06",
                                 "payment_method": "company"})
        advance = build_expense({"category": "其他", "functional_category": "管理费用",
                                 "amount": 100, "expense_date": "2026-11-06",
                                 "payment_method": "private_advance",
                                 "advancer_name": "张三",
                                 "advance_date": "2026-11-06"})
        assert resolve_payment_status(company) == "unpaid"
        assert resolve_payment_status(advance) == "paid"


class Test错误文案说人话:
    """用户看到的消息里不许出现 pydantic 英文原文，且要说清是哪种约束。"""

    @pytest.mark.parametrize("overrides,expected", [
        ({"amount": "100.005"}, "两位小数"),
        ({"amount": "abc"}, "不是有效数字"),
        ({"amount": 0}, "必须大于 0"),
        ({"expense_date": "2026-13-45"}, "费用日期无法解析"),
        ({"currency": "USD"}, "只支持 CNY"),
        ({"payment_method": "private_advance", "advancer_name": "张三",
          "advance_date": "不是日期"}, "垫付日期无法解析"),
        ({"payment_method": "private_advance", "advancer_name": "x" * 150,
          "advance_date": "2026-11-06"}, "垫付人姓名过长"),
    ])
    def test_模型错误翻成中文且区分约束(self, overrides, expected):
        from services.expense_entry import build_expense

        payload = _mcp_body()
        payload.update(overrides)
        with pytest.raises(BusinessError) as caught:
            build_expense(payload)
        message = caught.value.message
        assert expected in message, message
        for english in ("validation error", "Field required", "Input should",
                        "String should", "decimal"):
            assert english not in message, (english, message)


class Test进凭证字段在操作之前就被拦:
    """拦截要发生在进入命令层、查库之前，而不是业务走到一半才拒。

    判据两层：
    1. 契约层 `build_expense_update` 单独调用就拒绝（不需要数据库）；
    2. 走 HTTP 时命令层的 dispatch 调用次数不增加（证明没进业务链路）。
    """

    @pytest.mark.parametrize("payload", [
        {"amount": "420.00"},
        {"category": "房租"},
        {"functional_category": "销售费用"},
        {"expense_date": "2026-11-07"},
        {"payment_method": "private_advance"},
    ])
    def test_契约层单独就拒绝(self, payload):
        from services.expense_entry import build_expense_update

        with pytest.raises(BusinessError) as caught:
            build_expense_update(payload)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "冲红" in caught.value.ai_instruction, caught.value.ai_instruction

    def test_未知字段也被拒绝不被静默忽略(self):
        from services.expense_entry import build_expense_update

        with pytest.raises(BusinessError) as caught:
            build_expense_update({"随便写的字段": "x"})
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "不支持" in caught.value.message, caught.value.message

    def test_只改说明时不进命令层的字段仍可改(self):
        from services.expense_entry import build_expense_update

        model = build_expense_update({"description": "新说明"})
        assert model.description == "新说明"

    def test_拒绝发生在命令层之前(self, client, db, monkeypatch):
        """dispatch 调用次数不增加，证明业务拒绝发生在业务链路之前。

        边界说明：适配层（routers.expenses.update_expense）允许查一次库做载荷收敛，
        把前端全量表单里「与现值相同」的进凭证字段剔掉；真正的业务拒绝——提交了
        与现值不同的金额/类别/日期——仍然发生在 dispatch 之前，命令层一次都不进。
        """
        from commands import base as command_base

        created = client.post("/api/expenses", headers=make_headers(),
                              json=_http_body(expense_date="2026-11-22"))
        assert created.status_code == 200, created.text
        expense_id = field(created.json(), "entity_id")

        calls = {"n": 0}
        original = command_base.dispatch

        def counting(cmd, db_session):
            calls["n"] += 1
            return original(cmd, db_session)

        monkeypatch.setattr(command_base, "dispatch", counting)
        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"amount": "420.00"})
        assert response.status_code in (400, 422), response.text
        assert calls["n"] == 0, f"拒绝之前就进了命令层 {calls['n']} 次"
    """更新是费用链上的第三个写入入口：不许静默无效，也不许改到已月结期间。

    进凭证的字段（金额、类别、功能分类、日期）不允许原地改：凭证是不可变表，
    改台账不改凭证会造成「台账 420、总账 320」的账账不符，报表随之失真。
    这类更正只能走「冲红原费用 + 按正确值重新登记」。
    """

    @pytest.mark.parametrize("payload", [
        {"amount": "888.00"},
        {"functional_category": "销售费用"},
        {"expense_date": "2026-11-07"},
        {"category": "房租"},
    ])
    def test_进凭证的字段不能原地改(self, client, db, payload):
        # 每个参数用例都在同一个类级数据库里先建一笔；描述各不相同，
        # 避免撞上「60 秒同内容重复」闸（闸的判据含描述，与本用例要验的拦截无关）。
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = field(created.json(), "entity_id")

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(), json=payload)
        assert response.status_code in (400, 422), response.text
        assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, response.text
        assert "冲红" in response.text, response.text

        # 拒绝之后台账必须原样，不能改了一半
        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert Decimal(str(row["amount"])) == Decimal("100.0"), row
        assert row["functional_category"] == "管理费用", row

    def test_描述等不进凭证的字段也锁定(self, client, db):
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = field(created.json(), "entity_id")
        original = db.get(Expense, expense_id)
        before = (original.description, original.image_url)
        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"description": "新描述"})
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "READONLY_DATA"
        db.expire_all()
        assert (original.description, original.image_url) == before
        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert row["description"] == before[0], row

    # ── 前端全量载荷：编辑弹窗按 beforeSubmit 回传所有字段，不是只回变化字段 ──

    def _frontend_full_payload(self, **overrides):
        """`frontend/src/views/Expenses.vue` 编辑态实际提交的载荷形状。

        amount 是 JSON 数值（float）、expense_date 是 `YYYY-MM-DD` 字符串、
        未填的可选字段是 null——与库里 Decimal/datetime 的类型都不同。
        """
        payload = {
            "category": "办公用品",
            "functional_category": "管理费用",
            "amount": 100.0,
            "expense_date": ACCOUNT_DATE,
            "description": "前端编辑态回传的原值",
            "payment_method": "company",
            "payment_status": "unpaid",
            "advancer_name": None,
            "advance_date": None,
        }
        payload.update(overrides)
        return payload

    @pytest.mark.parametrize("override, field, expected", [
        pytest.param({"description": "网页上改的说明"}, "description",
                     "网页上改的说明", id="改说明"),
        pytest.param({"image_url": "http://example.test/receipt.png"}, "image_url",
                     "http://example.test/receipt.png", id="改图片"),
    ])
    def test_前端全量载荷只改不进凭证字段也被拒(self, client, db, override, field, expected):
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = _entity(created)["entity_id"]

        original = db.get(Expense, expense_id)
        before = (original.description, original.image_url)
        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json=self._frontend_full_payload(**override))
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "READONLY_DATA"
        db.expire_all()
        assert (original.description, original.image_url) == before

        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert row[field] != expected, row
        # 进凭证的金额不得被这次保存顺手改掉
        assert Decimal(str(row["amount"])) == Decimal("100.0"), row

    def test_前端全量载荷改金额仍被拒(self, client, db):
        """同形状载荷里真的改了金额 → 仍要拒绝，文案点名「金额」。"""
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = _entity(created)["entity_id"]

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json=self._frontend_full_payload(amount=420.0))
        assert response.status_code in (400, 422), response.text
        assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, response.text
        assert "金额" in response.text, response.text
        assert "冲红" in response.text, response.text

        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert Decimal(str(row["amount"])) == Decimal("100.0"), row

    def test_前端全量载荷改业务日期仍被拒(self, client, db):
        """改到另一个月 → 仍要 422。

        这里可能被两道闸拦：进凭证字段的契约层拒绝，或（另一个并行任务合入后）
        命令层 dispatch 里的月结闸。本用例只钉「拒绝 + 台账不变」，
        不区分是哪一道，以免与并行任务的口径耦合。
        """
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = _entity(created)["entity_id"]

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json=self._frontend_full_payload(expense_date="2026-10-15"))
        # 实测走「进凭证字段不可原地改」这一道闸：422 + VALIDATION_ERROR
        assert response.status_code == 422, response.text
        assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, response.text

        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert row["expense_date"].startswith(ACCOUNT_DATE), row

    def test_改到已月结期间被拒(self, client, db):
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body())
        assert created.status_code == 200, created.text
        expense_id = field(created.json(), "entity_id")
        _close_period(client, "2026-09")

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"expense_date": "2026-09-20"})
        assert response.status_code == 422, response.text
        # 实测落的是「进凭证字段不可原地改」（VALIDATION_ERROR）：
        # expense_date 属进凭证字段，适配层保留差异值后 build_expense_update 先抛
        # VALIDATION_ERROR，PERIOD_CLOSED 分支在这条路径上不可达。
        # 月结闸本身的覆盖由 test_已月结期间dry_run报PERIOD_CLOSED 承担。
        assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, response.text

    def test_进凭证字段传null也算改值被拒(self, client, db):
        """传 null 不是「没改」：想清空进凭证字段同样是改值，必须拒绝。

        适配层按「与现值相同」剔除时，None 一律按不同处理——否则 `{"amount": null}`
        会被当成回显字段静默剔掉，接口返回成功而账没动。

        用 11 月而不是 9 月：同类里更早的用例已把 2026-09 月结掉，建单会被月结闸拦。
        """
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body(expense_date="2026-11-10"))
        assert created.status_code == 200, created.text
        expense_id = _entity(created)["entity_id"]

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"amount": None})
        assert response.status_code in (400, 422), response.text
        assert "金额" in response.text, response.text

    def test_改类别被拒且指向冲红(self, client, db):
        """类别属于进凭证的字段：不管值合不合法，更新接口都不接受。

        判据顺序是「先进凭证字段、再谈值是否合法」——因为哪怕给了合法类别，
        原地改也会造成台账与总账分家，正确做法一律是冲红重录。
        """
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_distinct_body(expense_date="2026-11-10"))
        assert created.status_code == 200, created.text
        expense_id = field(created.json(), "entity_id")
        for value in ("随手写的类别", "房租"):
            response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                                  json={"category": value})
            assert response.status_code in (400, 422), (value, response.text)
            assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, (value, response.text)
            assert "冲红" in response.text, (value, response.text)


class Test幂等键与重复确认两个入口一致:
    """命令层新增的两道闸，HTTP 与 MCP 必须都能用、都按同一判据。

    1. `request_id` 幂等：同账本内同键只建一单，重复提交返回首次结果并标 replayed；
    2. `confirm_duplicate_expense_id` 确认出口：60 秒同内容重复先 409，
       回传提示中的 expense_id 才允许再记一笔，任意其它值不得绕过。
    """

    def test_mcp_同request_id重复提交返回首次结果(self, client, db, monkeypatch):
        """幂等键只认「同一笔的重提」：同事实重放返回首次结果，改事实则拒。"""
        _set_account(db, monkeypatch)
        request_id = f"parity-{uuid.uuid4().hex}"
        description = f"幂等-{uuid.uuid4().hex[:8]}"
        first = tools.create_expense(_mcp_body(request_id=request_id,
                                               description=description))
        first_id = first["result"]["entity_id"]

        same = tools.create_expense(_mcp_body(request_id=request_id,
                                              description=description))
        assert same["result"]["entity_id"] == first_id, same
        assert same["result"]["changes"].get("replayed") is True, same

        # 同请求号换了金额 = 改口，不是重提：按 DUPLICATE_ENTRY 拒，不静默返回原单。
        changed = _mcp_error(_mcp_body(request_id=request_id, amount=999.00,
                                       description=description))
        assert changed.code == ErrorCode.DUPLICATE_ENTRY
        assert db.query(Expense).filter(Expense.request_id == request_id).count() == 1

    def test_mcp_同内容重复409且确认出口才放行(self, client, db, monkeypatch):
        _set_account(db, monkeypatch)
        description = f"重复确认-{uuid.uuid4().hex[:8]}"
        first = tools.create_expense(_mcp_body(description=description))
        first_id = first["result"]["entity_id"]

        error = _mcp_error(_mcp_body(description=description))
        assert error.code is ErrorCode.EXPENSE_DUPLICATE_SUSPECTED, error.code
        assert error.data["confirm_field"] == "confirm_duplicate_expense_id", error.data
        assert error.data["confirm_value"] == first_id, error.data

        wrong = _mcp_error(_mcp_body(description=description,
                                     confirm_duplicate_expense_id=first_id + 999))
        assert wrong.code is ErrorCode.EXPENSE_DUPLICATE_SUSPECTED, wrong.code

        confirmed = tools.create_expense(_mcp_body(
            description=description, confirm_duplicate_expense_id=first_id))
        assert confirmed["result"]["entity_id"] != first_id, confirmed
        assert db.query(Expense).filter(Expense.description == description).count() == 2

    @pytest.mark.parametrize("given", ["paid", "瞎写", None])
    def test_payment_status不是调用方输入两个入口都按付款方式派生(self, client, db, given, monkeypatch):
        """付款状态由付款方式派生：调用方传什么都不影响落库值，两个入口一致。"""
        body = _http_body(description=f"派生-{uuid.uuid4().hex[:8]}")
        if given is None:
            body.pop("payment_status", None)
        else:
            body["payment_status"] = given
        response = client.post("/api/expenses", headers=make_headers(), json=body)
        assert response.status_code == 200, response.text
        assert _entity(response)["data"]["payment_status"] == "unpaid", response.text

        _set_account(db, monkeypatch)
        mcp = tools.create_expense(_mcp_body(description=f"派生-mcp-{uuid.uuid4().hex[:8]}",
                                             **({} if given is None else {"payment_status": given})))
        assert mcp["result"]["data"]["payment_status"] == "unpaid", mcp


class Test付款方式与付款状态两个入口一致:
    """付款方式决定贷方科目、付款状态由付款方式派生——两条都是业务事实，不是调用方输入。"""

    def test_非法付款方式两个入口给同一错误码(self, client, db, monkeypatch):
        """付款方式决定贷方走 2202 还是 2241：非法值两个入口都必须拒，不能一个 422 一个放行。"""
        body = _http_body(payment_method="瞎写")
        expenses_before = _expense_count(client)
        http = client.post("/api/expenses", headers=make_headers(), json=body)
        assert http.status_code in (400, 422), http.text
        assert _error_code(http) == ErrorCode.VALIDATION_ERROR.value, http.text
        assert _expense_count(client) == expenses_before

        _set_account(db, monkeypatch)
        mcp = _mcp_error(_mcp_body(payment_method="瞎写"))
        assert mcp.code is ErrorCode.VALIDATION_ERROR, mcp.code
        assert _expense_count(client) == expenses_before

    def test_个人垫付派生为已付两个入口一致(self, client, db, monkeypatch):
        """垫付即已付：状态由付款方式派生，不靠调用方填。"""
        body = _http_body(payment_method="private_advance", advancer_name="张三",
                          advance_date=ACCOUNT_DATE,
                          description=f"垫付-{uuid.uuid4().hex[:8]}")
        http = client.post("/api/expenses", headers=make_headers(), json=body)
        assert http.status_code == 200, http.text
        assert _entity(http)["data"]["payment_status"] == "paid", http.text

        _set_account(db, monkeypatch)
        mcp = tools.create_expense(_mcp_body(
            payment_method="private_advance", advancer_name="李四",
            advance_date=ACCOUNT_DATE,
            description=f"垫付-mcp-{uuid.uuid4().hex[:8]}"))
        assert mcp["result"]["data"]["payment_status"] == "paid", mcp

    def test_payment_status不在工具契约里对外暴露(self):
        """MCP 侧不再把 payment_status 当输入：契约里没有这个字段，传了也不生效。"""
        from mcp_server.tools import TOOL_TEMPLATES

        template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
        assert "payment_status" not in template["inputSchema"]["properties"]
        assert "payment_status" not in template["inputSchema"].get("required", [])

    def test_工具契约带上幂等键与重复确认出口(self):
        """两个新字段必须出现在工具契约里，否则助手看不到、也传不进来。

        schema 从 `ExpenseCreate` 派生，所以新增字段自动可见；这条钉的是
        「派生没被手工清单取代」——手工清单时代正是靠漏字段造成两个入口分叉。
        """
        from mcp_server.tools import TOOL_TEMPLATES

        template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
        properties = template["inputSchema"]["properties"]
        for field in ("request_id", "confirm_duplicate_expense_id",
                      "advancer_name", "advance_date", "image_url", "currency"):
            assert field in properties, f"工具契约缺字段 {field}：{sorted(properties)}"
        assert "request_id" not in template["inputSchema"].get("required", [])

    def test_工具契约保留工具层参数dry_run(self):
        """从模型派生 schema 时，工具层参数 dry_run 不能被派生逻辑抹掉。

        只按 ExpenseCreate 的字段生成 properties，会把「预演」这个能力从契约里
        删掉——代码里还在用，助手却看不见，等于能力被隐藏。
        """
        from mcp_server.tools import TOOL_TEMPLATES

        template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
        schema = template["inputSchema"]
        assert "dry_run" in schema["properties"], "工具层参数 dry_run 从契约里消失了"
        assert schema["properties"]["dry_run"]["type"] == "boolean"
        assert "dry_run" not in schema.get("required", []), "dry_run 是可选参数"

    def test_工具契约声明付款方式合法值(self):
        """付款方式决定贷方科目，契约里必须给出合法值，不能让助手自己试。"""
        from enums import PAYMENT_METHOD_VALUES
        from mcp_server.tools import TOOL_TEMPLATES

        template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
        field = template["inputSchema"]["properties"]["payment_method"]
        assert field["enum"] == list(PAYMENT_METHOD_VALUES), field


class Test三条写入路径共用同一套校验:
    """费用有三条写入路径：HTTP 路由、MCP 工具、资料收件执行。

    三者都汇到 CreateExpense 命令，所以统一校验落在命令层而不是路由层——
    这条钉住「新增入口不会绕开校验」这个结构性事实。
    """

    def test_收件执行时非法类别被拦且不留半笔(self, client, db):
        """收件侧保存事实不校验类别，所以校验必须落在执行那一刻，且失败不留半笔。"""
        from tests.factories import create_intake, headers as intake_headers

        intake_id = create_intake(client, "费用收件.pdf")
        base = f"/api/intakes/{intake_id}/business"
        facts = {
            "business_kind": "expense", "purpose": "expense",
            "actual_date": "2026-11-06", "delivery_completed": True,
            "amount_with_tax": "3000.00", "tax_amount": "0.00",
            "has_invoice": False, "expense_category": "咨询费",
            "functional_category": "管理费用", "settlement": "unpaid",
        }
        saved = client.patch(base + "/facts", headers=intake_headers(),
                             json={"expected_revision": 0, "changes": facts})
        assert saved.status_code == 200, saved.text

        preview = client.post(base + "/preview", headers=intake_headers())
        assert preview.status_code == 200, preview.text
        executed = client.post(base + "/execute", headers=intake_headers(),
                               json={"preview_token": preview.json()["preview_token"]})
        assert executed.status_code in (400, 422), executed.text

        assert client.get("/api/expenses", headers=make_headers()).json()["total"] == 0


class Test月结后重放不被误拒:
    """月结之后再重试同一笔已成功的写入：必须重放首次结果，不能被月结闸拦。

    单独成类是因为类级 fixture 每个类一份独立数据库；留在幂等类里会把
    2026-09 的月结状态带给同类后续用例。
    """

    def test_期间月结后重试仍返回首次结果而不是月结拒绝(self, client, db, monkeypatch):
        """重放必须先于月结校验：重试一笔已成功的写入，不该因为期间后来月结而被拒。

        否则客户端网络重试一笔已经记好的费用，会拿到「期间已月结」这种与事实
        无关的错误，既误导用户又可能促使他换日期重录，造出重复业务。

        本用例会把 2026-09 月结掉，所以单独成类：同类共享一个数据库，
        留在原类里会让后续用例撞上月结闸。
        """
        request_id = f"parity-{uuid.uuid4().hex}"
        description = f"月结后重试-{uuid.uuid4().hex[:8]}"
        first = client.post("/api/expenses", headers=make_headers(),
                            json=_http_body(request_id=request_id,
                                            description=description))
        assert first.status_code == 200, first.text
        first_id = _entity(first)["entity_id"]

        _close_period(client, "2026-09")

        retry = client.post("/api/expenses", headers=make_headers(),
                            json=_http_body(request_id=request_id,
                                            description=description))
        assert retry.status_code == 200, retry.text
        assert _entity(retry)["entity_id"] == first_id, retry.text
        assert _changes(retry).get("replayed") is True, retry.text
        assert db.query(Expense).filter(Expense.request_id == request_id).count() == 1

        _set_account(db, monkeypatch)
        before = _all_table_snapshot(db)
        preview = tools.create_expense(_mcp_body(request_id=request_id, description=description, dry_run=True))
        # 预演识别到原单时回 status=already_recorded 并给出原 expense_id。
        assert preview["status"] == "already_recorded" and preview["expense_id"] == first_id
        assert _all_table_snapshot(db) == before
        replay = tools.create_expense(_mcp_body(request_id=request_id, description=description))
        assert replay["result"]["entity_id"] == first_id
        assert replay["result"]["changes"]["replayed"] is True
        assert _all_table_snapshot(db) == before
        with pytest.raises(BusinessError) as blocked:
            tools.create_expense(_mcp_body(request_id=uuid.uuid4().hex, description=description))
        assert blocked.value.code == ErrorCode.PERIOD_CLOSED
        assert _all_table_snapshot(db) == before


def test_actual_mcp_and_http_expense_authorization_and_replay(client, db, monkeypatch):
    from main import app
    from test_support.http_client import IsolatedTestClient

    # Warm the actual HTTP fixture's real login before checking physical business state.
    assert _expense_count(client) == 0
    book = _set_account(db, monkeypatch)
    uid = book["ledger_uid"]
    headers = {**make_headers(account_id=book["id"]), "X-Ledger-UID": uid}
    request_id = f"authorization-{uuid.uuid4().hex}"
    description = "合成：真实授权与原次核验"
    payload = _mcp_body(request_id=request_id, description=description)

    def call(arguments):
        result = asyncio.run(server.call_tool("create_expense", dict(arguments)))
        blocks = result if isinstance(result, list) else result.content
        return bool(getattr(result, "isError", False)), json.loads(blocks[0].text)

    initial = _all_table_snapshot(db)
    with monkeypatch.context() as anonymous:
        anonymous.delenv("INVENTORY_MCP_ACCESS_TOKEN")
        for dry_run in (True, False):
            rejected, result = call({**payload, "dry_run": dry_run})
            assert rejected and result["error"]["code"] == "AUTH_REQUIRED"
            assert "confirm_token" not in result
            assert _all_table_snapshot(db) == initial
    with monkeypatch.context() as unselected:
        unselected.setattr(account_context, "_current_account_id", 0)
        unselected.setattr(account_context, "_current_ledger_uid", None)
        unselected.setattr(account_context, "_current_lifecycle_revision", None)
        for dry_run in (True, False):
            rejected, result = call({**payload, "dry_run": dry_run})
            assert rejected and result["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
            assert "confirm_token" not in result
            assert _all_table_snapshot(db) == initial

    # Real browser channel without login must also refuse; an authorization-denial audit is allowed.
    before_http = _all_table_snapshot(db, include_auth_audit=False)
    with IsolatedTestClient(app, token_provider=False) as raw:
        denied = raw.request("POST", "/api/expenses", headers=headers, bind_ledger=False,
                             json=_http_body(request_id=request_id, description=description))
        assert denied.status_code == 401 and _error_code(denied) == "AUTH_REQUIRED", denied.text
        assert _all_table_snapshot(db, include_auth_audit=False) == before_http

    assert tools.get_connection_context({})["current_account"] == book
    before_preview = _all_table_snapshot(db)
    rejected, preview = call({**payload, "dry_run": True})
    assert not rejected and preview["dry_run"]
    assert _all_table_snapshot(db) == before_preview

    # One authorized HTTP posting; the actual external MCP entry must replay exactly that receipt.
    posted = client.post("/api/expenses", headers=headers,
                         json=_http_body(request_id=request_id, description=description))
    assert posted.status_code == 200, posted.text
    expense_id = _entity(posted)["entity_id"]
    after = _all_table_snapshot(db)
    rejected, replay = call(payload)
    assert not rejected and replay["result"]["entity_id"] == expense_id
    assert replay["result"]["changes"]["replayed"] is True
    assert _all_table_snapshot(db) == after
    for dry_run in (True, False):
        rejected, conflict = call({**payload, "amount": 101, "dry_run": dry_run})
        assert rejected and conflict["error"]["code"] == "DUPLICATE_ENTRY"
        assert _all_table_snapshot(db) == after
    assert db.query(Expense).filter_by(request_id=request_id).count() == 1
