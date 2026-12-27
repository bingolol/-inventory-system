"""双轴审查（Standards 轴）错误规范修复回归。

钉住的形状：
- Error-AP1：异常出口不再透传 str(e)，响应只给语义化话术（helper semantic_details_error）；
- Error-AP8：合法值提示经 errors.legal_values_text() 渲染，措辞对齐「合法值」（护栏 G-34 判据词）；
- 404 语义码：凭证不再用 VALIDATION_ERROR/422 表达「不存在」；
- 死端点：被只读中间件拦截的 PUT/DELETE 函数体只剩一条引导性 raise，中间件被绕过时兜底；
- P-9：导入对账单的坏形状（缺交易日期、坏 JSON seed）给 422 + 可读原因，不再 500；
- 钉子（行为锁，改型前后必须同绿）：银行对账单金额 JSON 数字解析与回读、
  增值税月报的月界（含 12 月跨年）。
"""
from decimal import Decimal
import json
import uuid

import pytest

from enums import EXPENSE_CATEGORIES
from errors import BusinessError, ErrorCode, legal_values_text
from helpers import get_account_id, make_headers

HEADERS = make_headers(operator="user")


def _tag():
    return uuid.uuid4().hex[:8]


def _unwrap(body: dict) -> dict:
    """AI Gateway 只在 X-Operator=ai 的白名单写接口包 entity 信封；这里兜一手两种形态。"""
    if "entity" in body and isinstance(body["entity"], dict):
        return body["entity"]
    return body


def _unwrap_error(resp) -> dict:
    payload = resp.json()
    body = _unwrap(payload)
    if "error" in body:
        return body["error"]
    raise AssertionError(f"响应不是错误信封: {payload}")


def _bank_account(client) -> int:
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "错误规范银行", "account_number": f"ERRFIX{_tag()}", "balance": 0,
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


class TestCheckExpenseLegalValues:
    """S-1：check 端点合法值经 legal_values_text 渲染，不吐集合字面量（Error-AP8/G-34）。"""

    def test_check_expense_renders_legal_values_as_plain_text(self, client):
        resp = client.get("/api/check/expense",
                          params={"category": "随手写类别", "amount": 1}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = _unwrap(resp.json())
        rendered = legal_values_text(EXPENSE_CATEGORIES)
        assert rendered in body["suggestions"][0], body["suggestions"]
        assert rendered in body["ai_instruction"], body["ai_instruction"]
        # 措辞对齐「合法值」：G-34 判据匹配的词，护栏才罩得住这个出口
        assert "合法值" in body["suggestions"][0]
        # 不得出现 Python 字面量形态（Error-AP4）
        for marker in ("[", "]", "'", '"', "{", "}"):
            assert marker not in body["suggestions"][0], body["suggestions"]
            assert marker not in body["ai_instruction"], body["ai_instruction"]

    def test_check_expense_valid_category_has_no_leak(self, client):
        from enums import EXPENSE_CATEGORIES
        resp = client.get("/api/check/expense",
                          params={"category": next(iter(EXPENSE_CATEGORIES)), "amount": 1},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = _unwrap(resp.json())
        assert body["can_proceed"] is True
        assert body["suggestions"] == []


class TestRawExceptionPassthrough:
    """S-2/S-3：异常原文只进日志，响应给语义化话术（Error-AP1）。"""

    def test_cash_flow_statement_failure_hides_raw_exception(self, client, monkeypatch):
        from services import report_statements

        def boom(*args, **kwargs):
            raise RuntimeError("SECRET-LEDGER-DRIFT: select * from account_move")

        monkeypatch.setattr(report_statements, "read_cash_flow_statement", boom)
        resp = client.get("/api/cash-flows/statement",
                          params={"start_date": "2026-01-01", "end_date": "2026-01-31"},
                          headers=HEADERS)
        assert resp.status_code == 500, resp.text
        payload = json.dumps(resp.json(), ensure_ascii=False)
        assert "SECRET-LEDGER-DRIFT" not in payload, payload
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.INTERNAL_ERROR.value
        assert err["data"]["details"] == "生成现金流量表失败"

    def test_bank_statement_import_failure_hides_raw_exception(self, client):
        bank_id = _bank_account(client)
        resp = client.post("/api/bank/statement", json={
            # 坏日期格式 → 命令层 datetime.strptime 抛 ValueError（非 BusinessError）
            "bank_account_id": bank_id,
            "period_start": "2026/01/01", "period_end": "2026-01-31",
            "opening_balance": 0, "closing_balance": 100,
            "basis_source_type": "system_query",
            "basis_source_detail": "用例构造的对账单原文数字",
            "basis_confirmed": True,
            "lines": [],
        }, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.VALIDATION_ERROR.value
        assert err["data"]["details"] == "导入对账单失败"
        assert "does not match format" not in json.dumps(err, ensure_ascii=False)

    def test_bank_reconcile_failure_hides_raw_exception(self, client, monkeypatch):
        import routers.bank_reconcile as br

        def boom(cmd, db):
            raise RuntimeError("SECRET-RECONCILE-DRIFT")

        monkeypatch.setattr(br, "dispatch", boom)
        _bank_account(client)
        resp = client.post("/api/bank/reconcile", params={"period": "2026-01"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        err = _unwrap_error(resp)
        assert "SECRET-RECONCILE-DRIFT" not in json.dumps(err, ensure_ascii=False)
        assert err["data"]["details"].startswith("银行对账失败。请确认"), err

    def test_purchase_update_failure_hides_raw_exception(self, client, monkeypatch):
        import routers.purchases as pr

        def boom(cmd, db):
            raise ValueError("SECRET-ORDER-STATE: purchase 999999 missing")

        monkeypatch.setattr(pr, "dispatch", boom)
        resp = client.put("/api/purchases/999999", json={"notes": "触发透传钉子"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "SECRET-ORDER-STATE" not in json.dumps(err, ensure_ascii=False)
        assert err["data"]["details"] == "更新采购单失败，请检查输入数据"


class TestDeadDeleteEndpoints:
    """S-4：中间件拦下的 PUT/DELETE 死端点只剩一条引导性 raise（兜底，不静默执行）。"""

    @pytest.mark.parametrize("method,path", [
        ("DELETE", "/api/invoices/999999"),
        ("DELETE", "/api/fixed-assets/999999"),
        ("PUT", "/api/opening-balances/999999"),
        ("DELETE", "/api/opening-balances/999999"),
    ])
    def test_protected_endpoint_blocks_hard_delete_or_update(self, client, method, path):
        resp = client.request(method, path, headers=HEADERS)
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.READONLY_DATA.value

    @pytest.mark.parametrize("kind", ["sales", "purchases"])
    def test_missing_draft_cannot_be_deleted(self, client, kind):
        resp = client.delete(f"/api/{kind}/999999", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.ORDER_NOT_FOUND.value

    def _assert_guiding_raise(self, caught, keyword):
        err = caught.value
        assert err.code == ErrorCode.VALIDATION_ERROR, err.code
        assert keyword in err.data["details"], err.data
        assert "STOP_RETRYING" in err.ai_instruction

    def test_delete_sale_without_draft_rejected(self, db):
        from routers.sales import delete_sale
        with pytest.raises(BusinessError) as caught:
            delete_sale(999999, account_id=1, operator="user", db=db)
        assert caught.value.code == ErrorCode.ORDER_NOT_FOUND

    def test_delete_purchase_without_draft_rejected(self, db):
        from routers.purchases import delete_purchase
        with pytest.raises(BusinessError) as caught:
            delete_purchase(999999, account_id=1, operator="user", db=db)
        assert caught.value.code == ErrorCode.ORDER_NOT_FOUND

    # fixed_assets 的 DELETE 同为死端点，但 test_invoice_with_fixed_asset.py 以
    # disable_readonly_middleware fixture 绕过中间件并断言旧函数体的 200 行为，
    # 按票面停机规则该点未改（见报告），此处不立引导性 raise 钉子。

    def test_delete_invoice_body_is_guiding_raise_only(self, db):
        import asyncio
        from routers.invoices import delete_invoice
        with pytest.raises(BusinessError) as caught:
            asyncio.run(delete_invoice(999999, db=db, account_id=1, operator="user"))
        self._assert_guiding_raise(caught, "冲红")

    def test_update_opening_balance_body_is_guiding_raise_only(self, db):
        from routers.opening_balances import update_opening_balance
        from schemas import OpeningBalanceUpdate
        with pytest.raises(BusinessError) as caught:
            update_opening_balance(999999, data=OpeningBalanceUpdate(),
                                   account_id=1, operator="user", db=db)
        self._assert_guiding_raise(caught, "/api/opening-balances")

    def test_delete_opening_balance_body_is_guiding_raise_only(self, db):
        from routers.opening_balances import delete_opening_balance
        with pytest.raises(BusinessError) as caught:
            delete_opening_balance(999999, account_id=1, operator="user", db=db)
        self._assert_guiding_raise(caught, "/api/opening-balances")


class TestCashFlowReverseClosed:
    """手工现金冲红未开放：HTTP 入口回业务拒绝回执，不落半条冲红。

    流水用直接插库布景（新建入口同样未开放）；闸在命令层最前面，
    原单不会被标记已冲红。
    """

    def test_reverse_closed_is_business_rejection(self, client, db):
        from datetime import datetime
        from decimal import Decimal

        from enums import FlowCategory
        from models import CashFlowTransaction

        tx = CashFlowTransaction(
            account_id=get_account_id(), type="inflow", amount_l1=Decimal("100.00"),
            flow_category_l2=FlowCategory.FINANCING, is_reversed=False,
            transaction_date_l1=datetime(2026, 7, 10),
            description="冲红入口关闭钉子",
        )
        db.add(tx)
        db.flush()
        tx_id = tx.id
        db.commit()

        rev = client.post(f"/api/cash-flows/transactions/{tx_id}/reverse", headers=HEADERS)
        assert rev.status_code == 422, rev.text
        err = _unwrap_error(rev)
        assert err["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "冲红未开放" in err["message"] and "未记账" in err["message"]
        assert "STOP_RETRYING" in err["ai_instruction"]

        db.expire_all()
        row = db.get(CashFlowTransaction, tx_id)
        assert row is not None and row.is_reversed is False and row.reversed_at is None


class TestJournalMoveNotFound:
    """S-11：凭证不存在用 404 语义码，不再用 VALIDATION_ERROR/422 顶替。"""

    def test_missing_move_returns_404_semantic_code(self, client):
        resp = client.get("/api/finance/journal/moves/999999", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.JOURNAL_MOVE_NOT_FOUND.value
        assert "凭证不存在" in err["message"], err

    def test_no_ledger_move_returns_404_semantic_code(self, client, db):
        """账套还没有总账（ledger 不存在）时同样按「凭证不存在」404 语义码表达。"""
        from models_finance import Ledger
        db.query(Ledger).delete(synchronize_session=False)
        db.commit()
        resp = client.get("/api/finance/journal/moves/1", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.JOURNAL_MOVE_NOT_FOUND.value


class TestImportBadShape422:
    """P-9：导入对账单的坏形状给 422 + 可读原因，不再裸 KeyError/JSONDecodeError 500。"""

    @pytest.mark.parametrize("line, expected_substrings", [
        pytest.param({"amount": 10, "description": "缺交易日期"},
                     ["transaction_date"], id="missing-date"),
        pytest.param({"transaction_date": "2026/06/05", "amount": 10},
                     ["transaction_date", "2026/06/05"], id="bad-date-format"),
        pytest.param({"transaction_date": "2026-06-05", "description": "缺金额行"},
                     ["缺少金额", "amount"], id="missing-amount"),
        pytest.param({"transaction_date": "2026-06-05", "amount": "十元",
                      "description": "非数字金额行"},
                     ["不是有效金额", "十元"], id="non-numeric-amount"),
    ])
    def test_command_line_bad_statement_line_is_validation_error(
            self, db, line, expected_substrings):
        """导入对账单的坏行形状给 422 + 可读原因，不再裸 KeyError/JSONDecodeError 500。

        四个坏形状各跑一次：缺交易日期、日期格式错、缺金额、金额非数字。
        缺金额按 0 入账会把「没对上账」伪装成「平账」（0 是金额值不是空值，AP-7.3），
        所以缺金额与缺日期同款显式拒绝；HTTP 层 amount 必填拦在 pydantic，
        这条钉的是命令层（MCP/内部调用直达）。
        """
        import models
        from commands.base import dispatch
        from commands.bank_reconcile import ImportBankStatement

        bank = models.BankAccount(account_id=1, bank_name="命令层校验银行",
                                  account_number=f"CMD-ERRFIX-{_tag()}", balance_l4=0)
        db.add(bank)
        db.commit()
        with pytest.raises(BusinessError) as caught:
            dispatch(ImportBankStatement(
                account_id=1, operator="user",
                bank_account_id=bank.id,
                period_start="2026-06-01", period_end="2026-06-30",
                opening_balance=0, closing_balance=100,
                basis_source_type="system_query",
                basis_source_detail="用例构造的对账单原文数字",
                basis_confirmed=True,
                lines=[line]), db)
        err = caught.value
        assert err.code == ErrorCode.VALIDATION_ERROR, err.code
        for expected in expected_substrings:
            assert expected in err.data["details"], err.data

    def test_router_malformed_seed_json_is_422_not_500(self, client):
        resp = client.post("/api/bank/reconcile",
                           params={"period": "2026-01", "seed": "[{bad json"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "对账单 JSON 解析失败" in err["data"]["details"], err


class TestInvoiceIntegrityErrorMapping:
    """round2 V1/发现2（S4）钉子：发票写入的 IntegrityError 统一走共享映射函数，
    映射顺位 = 票号唯一 409 → 同商品重复 422 → 其余冲突 422 通用话术。

    行为级可达性：红字行 uix_invoice_item_original 冲突在 update 命令层先被
    INVOICE_LINE_EDIT_LOCKED 拦（round1 修复会话实测），HTTP 层造不出该冲突形状；
    这里按函数级钉映射规则本身，update 兜底改回「一切冲突报票号重复」时此处必红。
    """

    def _map(self, db, err_msg, items=None):
        from routers.invoices import _map_invoice_integrity_error
        _map_invoice_integrity_error(db, 1, err_msg, items,
                                     "MAPPING-PIN-1", "", "更新")

    @pytest.mark.parametrize("err_msg, expected_code", [
        pytest.param(
            "UNIQUE constraint failed: invoice_items.account_id, "
            "invoice_items.original_invoice_item_id",
            ErrorCode.VALIDATION_ERROR,
            id="红字行重复关联-422通用"),
        pytest.param(
            "UNIQUE constraint failed: invoices.account_id, invoices.invoice_no",
            ErrorCode.INVOICE_DUPLICATE_NUMBER,
            id="票号重复-409"),
        pytest.param(
            "UNIQUE constraint failed: invoice_items.invoice_id, "
            "invoice_items.product_id",
            ErrorCode.ORDER_DUPLICATE_PRODUCT,
            id="同商品重复-422"),
    ])
    def test_integrity_conflict_maps_to_expected_code(self, db, err_msg, expected_code):
        """三条唯一冲突各映射到自己的错误码：收窄 422 通用话术不得误伤另两条。

        三档的错误载荷形状各不相同（通用档 details、票号档 invoice_number 族、
        同商品档 product_ids），所以各档单独钉自己的载荷，不能共用一个键。
        """
        from types import SimpleNamespace

        items = ([SimpleNamespace(product_id=7), SimpleNamespace(product_id=7)]
                 if "invoice_items.invoice_id" in err_msg else None)
        with pytest.raises(BusinessError) as caught:
            self._map(db, err_msg, items=items)
        assert caught.value.code == expected_code, caught.value.code

        data = caught.value.data
        if expected_code is ErrorCode.VALIDATION_ERROR:
            assert "数据存在唯一性冲突" in data["details"], data
        elif expected_code is ErrorCode.INVOICE_DUPLICATE_NUMBER:
            assert "invoice_number" in data, data
            assert "existing_id" in data, data
        else:
            assert data["product_ids"] == [7], data


class TestBankStatementAmountPrecisionPin:
    """S-9 钉子：金额模型 float→Decimal 化前后，JSON 数字的解析与回读行为不变。

    既有基线（改型前实测）：0.1 / 123.45 精确保真；超 2 位小数输入（1.005）
    被列精度 Numeric(14,2) 截到 2 位落库——这是现状语义，改型不得改变它。
    改型后若出现 pydantic 拒收、舍入方向翻转（如 1.005 变 1.01）或精度伪差，按停机规则退出。
    """

    def test_import_accepts_json_number_amounts_and_roundtrips(self, client):
        bank_id = _bank_account(client)
        resp = client.post("/api/bank/statement", json={
            "bank_account_id": bank_id,
            "period_start": "2026-06-01", "period_end": "2026-06-30",
            "opening_balance": 0.1, "closing_balance": 123.46,
            "basis_source_type": "system_query",
            "basis_source_detail": "用例构造的对账单原文数字",
            "basis_confirmed": True,
            "lines": [
                {"transaction_date": "2026-06-05", "amount": 0.1, "description": "一位小数"},
                {"transaction_date": "2026-06-06", "amount": 123.45, "description": "两位小数"},
                {"transaction_date": "2026-06-07", "amount": 1.005, "description": "三位小数"},
            ],
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        stmt_id = _unwrap(resp.json())["id"]

        detail = client.get(f"/api/bank/statement/{stmt_id}", headers=HEADERS).json()
        assert Decimal(str(detail["opening_balance"])) == Decimal("0.1"), detail
        assert Decimal(str(detail["closing_balance"])) == Decimal("123.46"), detail
        amounts = [float(line["amount"]) for line in detail["lines"]]
        assert amounts == [0.1, 123.45, 1.0], amounts


class TestTaxMonthlyPeriodBoundsPin:
    """S-9 钉子：月界改由 utils/period 派生后，月报属期行为不变（含 12 月跨年）。"""

    @pytest.mark.parametrize("year,month,start,end", [
        (2026, 6, "2026-06-01", "2026-06-30"),
        (2026, 12, "2026-12-01", "2026-12-31"),
        (2025, 1, "2025-01-01", "2025-01-31"),
    ])
    def test_monthly_report_period_bounds(self, client, year, month, start, end):
        resp = client.get("/api/tax-report/monthly",
                          params={"year": year, "month": month}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = _unwrap(resp.json())
        assert body["period_start"] == start, body
        assert body["period_end"] == end, body
