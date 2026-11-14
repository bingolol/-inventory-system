"""费用录入：两个入口同一笔业务必须得到同一业务结果（费用样板验收）。

本文件钉的是「入口一致性」这一层，不是某一侧的单独行为：

1. 缺业务日期 / 缺分类 / 缺付款方式 → HTTP 与 MCP 都明确拒绝，都不补默认值；
2. 显式零金额 → 按同一业务规则校验，不能与「缺金额」混为一谈；
3. 已月结期间录入 → 两个入口给出一致的业务拒绝（同一错误码、同一期间）；
4. 正常录入 → 入账效果一致（凭证行一致），审计能识别 AI 操作；
5. 执行中失败 → 不留下半笔业务或半张凭证。

判据来源：`docs/架构/单一真相源原则.md` §2.9（缺值抛 TRUTH_SOURCE_FIELD_MISSING，
0 是金额值不是空值）、`services/accounting_periods.is_period_closed`（月结唯一入口）。
"""
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine
from mcp_server import tools

ACCOUNT_DATE = "2026-09-10"


def _set_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                              "instance_id": identity["instance_id"]})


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
    def test_mcp_拒绝缺必填项(self, client, db, field):
        _set_account()
        body = _mcp_body()
        body.pop(field)
        expenses_before = _expense_count(client)
        error = _mcp_error(body)
        assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING, (field, error.code)
        assert _expense_count(client) == expenses_before

    @pytest.mark.parametrize("field", ["expense_date", "category", "payment_method",
                                       "amount", "functional_category"])
    def test_两个入口对同一缺项给同一个错误码(self, client, db, field):
        """同一笔缺项业务，HTTP 与 MCP 必须报同一个码——这是「两个入口同一结果」的核心判据。"""
        http_body = _http_body()
        http_body.pop(field)
        response = client.post("/api/expenses", headers=make_headers(), json=http_body)

        _set_account()
        mcp_body = _mcp_body()
        mcp_body.pop(field)
        mcp_error = _mcp_error(mcp_body)

        assert _error_code(response) == mcp_error.code.value, \
            (field, _error_code(response), mcp_error.code)

    def test_mcp_缺业务日期不按今天补(self, client, db):
        """缺日期必须问，不许用今天：错误里要指出缺的是业务日期。"""
        _set_account()
        error = _mcp_error({k: v for k, v in _mcp_body().items() if k != "expense_date"})
        text = f"{error.message}{error.data}"
        assert "日期" in text, text


class Test零金额与缺失可区分:
    """0 是金额值不是空值：显式 0 走「金额必须大于 0」的业务拒绝，不是「缺值」。"""

    def test_http_显式零金额被业务规则拒绝(self, client):
        expenses_before = _expense_count(client)
        response = client.post("/api/expenses", headers=make_headers(),
                               json=_http_body(amount="0"))
        assert response.status_code in (400, 422), response.text
        assert _expense_count(client) == expenses_before

    def test_mcp_显式零金额与缺失报不同错误(self, client, db):
        _set_account()
        missing = _mcp_error({k: v for k, v in _mcp_body().items() if k != "amount"})
        zero = _mcp_error(_mcp_body(amount=0))
        assert missing.code != zero.code, (missing.code, zero.code)


class Test已月结期间两个入口一致拒绝:
    """月结判断只有一个入口：services.accounting_periods.is_period_closed。"""

    def test_两个入口都给一致的业务拒绝(self, client, db):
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

        _set_account()
        mcp_error = _mcp_error(_mcp_body())
        assert mcp_error.code == ErrorCode.PERIOD_CLOSED, mcp_error.code

        assert _expense_count(client) == expenses_before
        assert _move_count(client) == moves_before


class Test正常录入两个入口入账一致:
    def test_正常录入生成同一组凭证行(self, client, db):
        http_response = client.post("/api/expenses", headers=make_headers(),
                                    json=_http_body(amount="100.00"))
        assert http_response.status_code == 200, http_response.text

        _set_account()
        mcp_result = tools.create_expense(_mcp_body(amount=100.00))
        assert mcp_result["ok"] is True, mcp_result

        db.expire_all()
        moves = (db.query(AccountMove)
                 .filter(AccountMove.source_type == "expense")
                 .order_by(AccountMove.id.asc()).all())
        assert len(moves) >= 2, [m.id for m in moves]
        first, second = moves[-2], moves[-1]
        lines_first = _lines_of(db, first.id)
        lines_second = _lines_of(db, second.id)
        assert _signature(lines_first) == _signature(lines_second), (lines_first, lines_second)

    def test_审计能识别AI操作(self, client, db):
        _set_account()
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

    def test_已月结期间dry_run仍被拒(self, client, db):
        first = client.post("/api/expenses", headers=make_headers(),
                            json=_http_body(amount="100.00"))
        assert first.status_code == 200, first.text
        _close_period(client, "2026-09")
        _set_account()
        error = _mcp_error(_mcp_body(dry_run=True))
        assert error.code == ErrorCode.PERIOD_CLOSED, error.code

    def test_非法分类dry_run仍被拒(self, client, db):
        _set_account()
        error = _mcp_error(_mcp_body(category="随手写的类别", dry_run=True))
        assert error.code in (ErrorCode.EXPENSE_CATEGORY_INVALID, ErrorCode.VALIDATION_ERROR), \
            error.code


class Test工具不得静默改写调用方入参:
    """工具是适配层：可选的合法入参要么生效、要么明确报错，不许悄悄丢掉。"""

    def test_调用方字典不被工具修改(self, client, db):
        _set_account()
        payload = _mcp_body(dry_run=True)
        snapshot = dict(payload)
        tools.create_expense(payload)
        assert payload == snapshot, "工具改了调用方传入的 dict"

    def test_可选字段被透传而不是丢弃(self, client, db):
        """currency 要进模型：外币应明确拒绝，不能因字段被丢弃而静默按 CNY 入账。"""
        _set_account()
        error = _mcp_error(_mcp_body(currency="USD"))
        assert error.code is ErrorCode.VALIDATION_ERROR, error.code
        assert "CNY" in error.message, error.message

    def test_垫付信息缺一不可(self, client, db):
        """给了垫付人但没给垫付日期，仍要按垫付规则拒绝，不能因字段半缺而跳过校验。"""
        _set_account()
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
        from services.expense_entry import build_expense, resolve_payment_status

        expense = build_expense({"category": "其他", "functional_category": "管理费用",
                                 "amount": 100, "expense_date": "2026-11-06",
                                 "payment_method": "company"})
        assert expense.category == "其他"
        # 付款状态由付款方式派生，不是输入字段（输入模型里没有这个属性）
        assert resolve_payment_status(expense) == "unpaid"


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
        """dispatch 调用次数不增加，证明拒绝发生在业务链路之前。"""
        from commands import base as command_base

        created = client.post("/api/expenses", headers=make_headers(),
                              json=_http_body(expense_date="2026-11-22"))
        assert created.status_code == 200, created.text
        expense_id = created.json()["entity"]["entity_id"]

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
        created = client.post("/api/expenses", headers=make_headers(), json=_http_body())
        assert created.status_code == 200, created.text
        expense_id = created.json()["entity"]["entity_id"]

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(), json=payload)
        assert response.status_code in (400, 422), response.text
        assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, response.text
        assert "冲红" in response.text, response.text

        # 拒绝之后台账必须原样，不能改了一半
        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert float(row["amount"]) == 100.0, row
        assert row["functional_category"] == "管理费用", row

    def test_描述等不进凭证的字段可以改(self, client, db):
        created = client.post("/api/expenses", headers=make_headers(), json=_http_body())
        expense_id = created.json()["entity"]["entity_id"]
        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"description": "新描述"})
        assert response.status_code == 200, response.text
        rows = client.get("/api/expenses?page=1&page_size=50",
                          headers=make_headers()).json()["items"]
        row = next(item for item in rows if item["id"] == expense_id)
        assert row["description"] == "新描述", row

    def test_改到已月结期间被拒(self, client, db):
        created = client.post("/api/expenses", headers=make_headers(), json=_http_body())
        assert created.status_code == 200, created.text
        expense_id = created.json()["entity"]["entity_id"]
        _close_period(client, "2026-09")

        response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                              json={"expense_date": "2026-09-20"})
        assert response.status_code in (400, 422, 409), response.text
        assert _error_code(response) in (ErrorCode.PERIOD_CLOSED.value,
                                        ErrorCode.VALIDATION_ERROR.value), response.text

    def test_改类别被拒且指向冲红(self, client, db):
        """类别属于进凭证的字段：不管值合不合法，更新接口都不接受。

        判据顺序是「先进凭证字段、再谈值是否合法」——因为哪怕给了合法类别，
        原地改也会造成台账与总账分家，正确做法一律是冲红重录。
        """
        created = client.post("/api/expenses", headers=make_headers(),
                              json=_http_body(expense_date="2026-11-10"))
        assert created.status_code == 200, created.text
        expense_id = created.json()["entity"]["entity_id"]
        for value in ("随手写的类别", "房租"):
            response = client.put(f"/api/expenses/{expense_id}", headers=make_headers(),
                                  json={"category": value})
            assert response.status_code in (400, 422), (value, response.text)
            assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, (value, response.text)
            assert "冲红" in response.text, (value, response.text)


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
