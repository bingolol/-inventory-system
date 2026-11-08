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
        assert _expense_count(client) == expenses_before

    @pytest.mark.parametrize("field", ["expense_date", "category", "payment_method"])
    def test_mcp_拒绝缺必填项(self, client, db, field):
        _set_account()
        body = _mcp_body()
        body.pop(field)
        expenses_before = _expense_count(client)
        error = _mcp_error(body)
        assert error.code in (ErrorCode.TRUTH_SOURCE_FIELD_MISSING, ErrorCode.VALIDATION_ERROR), \
            (field, error.code)
        assert _expense_count(client) == expenses_before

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
