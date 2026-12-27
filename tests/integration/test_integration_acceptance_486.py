"""#486 阶段 1~6 集成验收：跨阶段端到端验收。

验收口径（父票 #461 与方案 §五）：
1. 202 元错例：等式仍平衡，报表页、月结预览和执行都拦下并指向原收款记录；修正后可结；
2. 预览后新增错账也拦下、模拟提交前失败全部回滚（见 #485 用例）；
3. 允许自动撤销场景：逐笔冲销后取消与整单正确撤销的余额、凭证关联、净影响一致，
   完成后独立核对与月结预览放行；
4. 禁止自动撤销场景：拒绝前后业务记录一致，错误指向原单与处理入口；
5. 每条规则主动制造一个错误能检出，正常样例不误拦；
6. 网页与助手入口失败提示都指向原单：网页走 e2e 驱动；助手走真实 MCP stdio 进程验收
   （子进程启动 mcp_server.server，经 JSON-RPC 调工具），助手聊天界面本身未人工操作。
"""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import models
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import get_account_id, make_headers
from models import Inventory, SaleReturn, StockMove
from models_finance import AccountMove
from operation_result import EntityType
from services.observation_period import (
    CONDITION_DUPLICATE_ENTRY,
    CONDITION_MISSED_REVERSAL,
    CONDITION_OBJECT_MISMATCH,
    classify_item_condition,
)
from test_support.reconciliation_fixtures import (
    business_snapshot as _snapshot,
    dup_move as _dup_move,
    setup_202_error as _setup_202_error,
)
from tests.integration.test_cancel_cash_guard_462 import (
    _assert_error_payload,
    _setup_paid_purchase,
    _setup_paid_sale,
)
from tests.integration.test_cancel_cash_refund_476 import (
    _assert_balanced_sheet,
    _cash_signature,
    _new_paid_purchase,
    _new_paid_sale,
    _seed_opening,
)
from tests.integration.test_month_end_shared_check_485 import (
    _error,
    _post_close,
    _preview,
)
from tests.integration.test_observation_period_484 import (
    _by_key,
    _fingerprint,
    _no_invoice_purchase,
    _no_invoice_sale,
    _opening,
    _payment,
    _receipt,
    _sale_return,
    _summary,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _recon(client, **params):
    resp = client.get("/api/accounting/independent-reconciliation",
                      params=params or None, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "independent_reconciliation"
    assert data["read_only"] is True
    return data


def _items_by_category(section):
    return {item["category"]: item for item in section["items"]}


class Test202ErrorEndToEnd:
    def test_202错例_报表预览执行都拦下并指向原收款记录_修正后结账(self, client, db):
        ctx = _setup_202_error(client, db)
        receipt_id = ctx["receipt_id"]
        receipt_label = f"收款 #{receipt_id}"

        data = _summary(client)
        rows = _by_key(data)
        equation = rows["balance_sheet_equation"]
        assert equation["valid"] is True
        assert equation["state"] == "balanced"
        assert equation["identity"] == "self_evident"
        assert equation["independent"] is False

        business = rows["business_reconciliation"]
        assert business["state"] == "differences_found"
        confirmed = [row for row in business["confirmed_errors"]
                     if row["category"] == "receipt_voucher"]
        assert len(confirmed) == 1
        assert confirmed[0]["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert confirmed[0]["source_document"]["kind"] == EntityType.RECEIPT.value
        assert confirmed[0]["source_document"]["id"] == receipt_id
        assert confirmed[0]["source_document"]["no"] == receipt_label
        assert confirmed[0]["source_document"]["route"] == "/funds/transactions"

        bank = rows["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["state_label"] == "未对账"
        assert bank["blocking"] is False

        month_end_row = rows["month_end"]
        assert month_end_row["state"] == "blocked"
        assert month_end_row["state_label"] == "暂不能结账"
        assert receipt_label in month_end_row["note"]

        release = data["release_conditions"]
        assert release["blocking_enabled"] is True
        assert release["ready"] is False
        missed = [b for b in release["blockers"]
                  if b["condition"] == CONDITION_MISSED_REVERSAL]
        assert len(missed) == 1
        assert receipt_label in missed[0]["message"]
        assert "原收款凭证仍生效" in missed[0]["message"]
        assert missed[0]["enforced"] is True
        doc = missed[0]["items"][0]["source_document"]
        assert doc["kind"] == EntityType.RECEIPT.value
        assert doc["id"] == receipt_id
        assert doc["no"] == receipt_label
        assert doc["route"] == "/funds/transactions"

        preview = _preview(client)
        assert preview["can_close"] is False
        preview_missed = [b for b in preview["blockers"]
                          if b.get("condition") == CONDITION_MISSED_REVERSAL]
        assert len(preview_missed) == 1
        preview_doc = preview_missed[0]["items"][0]["source_document"]
        assert preview_doc["id"] == receipt_id
        assert preview_doc["no"] == receipt_label

        before = _fingerprint(db)
        blocked = _post_close(client)
        assert blocked.status_code == 422, blocked.text
        error = _error(blocked)
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["stage"] == "pre_check"
        assert receipt_label in error["data"]["details"]
        blocker = next(b for b in error["data"]["blockers"]
                       if b["condition"] == CONDITION_MISSED_REVERSAL)
        assert blocker["items"][0]["source_document"]["id"] == receipt_id
        assert _fingerprint(db) == before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0

        # 修正：走正式接口冲红原收款凭证
        fix = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse", headers=_h())
        assert fix.status_code == 200, fix.text
        after_fix = _summary(client)
        assert after_fix["release_conditions"]["ready"] is True
        assert _by_key(after_fix)["month_end"]["state"] == "ready"
        fixed_preview = _preview(client)
        assert fixed_preview["can_close"] is True, fixed_preview["blockers"]
        assert fixed_preview["blockers"] == []

        closed = _post_close(client)
        assert closed.status_code == 200, closed.text
        result = closed.json()
        assert result["status"] == "ok"
        assert result["closed_state"]["closed"] is True

        after_close = _summary(client)
        closed_row = _by_key(after_close)["month_end"]
        assert closed_row["state"] == "closed"
        assert closed_row["state_label"] == "已月结"
        assert closed_row["closed"] is True
        assert after_close["release_conditions"]["ready"] is True


class TestWebAndAssistantLocateSource:
    @pytest.fixture
    def mcp(self, client, db):
        from mcp_server import account_context, tools

        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account({"account_id": get_account_id(),
                                   "instance_id": identity["instance_id"]})
        try:
            yield tools
        finally:
            account_context._current_account_id = 0

    def test_网页与助手读同一份核对结果_失败提示指向原收款记录(
            self, client, db, mcp):
        ctx = _setup_202_error(client, db)
        receipt_id = ctx["receipt_id"]
        receipt_label = f"收款 #{receipt_id}"

        web = _summary(client)
        preview = _preview(client)
        assert preview["reconciliation"] == web

        assistant = mcp.TOOL_HANDLERS["get_balance_sheet"](
            {"date": "2026-06-30", "reconcile": False, "summary_only": True})
        assert assistant["ok"] is True
        assert assistant["checks"] == web

        business = _by_key(assistant["checks"])["business_reconciliation"]
        confirmed = [row for row in business["confirmed_errors"]
                     if row["category"] == "receipt_voucher"]
        assert len(confirmed) == 1
        assert confirmed[0]["source_document"]["id"] == receipt_id
        assert confirmed[0]["source_document"]["no"] == receipt_label

        month_end_row = _by_key(assistant["checks"])["month_end"]
        assert month_end_row["state"] == "blocked"
        blocker = next(b for b in month_end_row["blockers"]
                       if b.get("condition") == CONDITION_MISSED_REVERSAL)
        assert receipt_label in blocker["message"]
        assert blocker["items"][0]["source_document"]["id"] == receipt_id

        # 助手执行月结被同一放行闸拦下，错误写明原因与原单
        from commands.base import dispatch
        from commands.month_end import MonthEndClose
        from errors import BusinessError

        with pytest.raises(BusinessError) as caught:
            dispatch(MonthEndClose(
                account_id=get_account_id(), operator="user",
                period="2026-06", require_confirm=False), db)
        assert caught.value.code.value == "VALIDATION_ERROR"
        assert receipt_label in caught.value.message
        data = caught.value.to_dict()["error"]["data"]
        assert data["stage"] == "pre_check"
        assert data["blockers"][0]["items"][0]["source_document"]["id"] == receipt_id


@asynccontextmanager
async def _mcp_stdio_session(db, tmp_path):
    """启动真实 MCP stdio 子进程，指向本用例隔离数据库。"""
    path = db.get_bind().url.database
    assert Path(path).name.startswith("test_integration_")
    boot = (
        "import asyncio, sys; sys.path.insert(0, 'backend'); import workspace; "
        "workspace.get_db_path = lambda: sys.argv[1]; "
        "from mcp_server import server; asyncio.run(server.main())"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-c", boot, path],
        cwd=str(Path(__file__).resolve().parents[2]),
        env={"INVENTORY_WORKSPACE": str(tmp_path), "PYTHONUTF8": "1"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(tool_name, **arguments):
                reply = await session.call_tool(tool_name, arguments)
                body = json.loads(reply.content[0].text)
                return reply, body

            yield call


class TestAssistantRealStdioProcess:
    def test_真实MCP进程_读同一份核对结果_月结失败指向原收款(self, client, db, tmp_path):
        ctx = _setup_202_error(client, db)
        receipt_id = ctx["receipt_id"]
        receipt_label = f"收款 #{receipt_id}"
        web = _summary(client)
        before = _fingerprint(db)

        async def scenario():
            async with _mcp_stdio_session(db, tmp_path) as call:
                reply, context = await call("get_connection_context")
                assert reply.isError is False
                identity = context["identity"]

                reply, selected = await call(
                    "set_current_account",
                    account_id=get_account_id(), instance_id=identity["instance_id"])
                assert reply.isError is False and "error" not in selected

                # 助手读到的核对结果与网页同一份，已证实错误指向原收款单
                reply, assistant = await call(
                    "get_balance_sheet",
                    date="2026-06-30", reconcile=False, summary_only=True)
                assert reply.isError is False and assistant["ok"] is True
                assert assistant["checks"] == web
                business = _by_key(assistant["checks"])["business_reconciliation"]
                confirmed = [row for row in business["confirmed_errors"]
                             if row["category"] == "receipt_voucher"]
                assert len(confirmed) == 1
                assert confirmed[0]["source_document"]["id"] == receipt_id
                assert confirmed[0]["source_document"]["no"] == receipt_label
                assert confirmed[0]["source_document"]["route"] == "/funds/transactions"

                # 月结预演：阻断项与网页月结预览同源
                reply, preview = await call(
                    "month_end_close", period="2026-06", dry_run=True)
                assert reply.isError is False and preview["dry_run"] is True
                assert preview["preview"]["can_close"] is False
                assert preview["preview"]["reconciliation"] == web
                preview_blocker = next(
                    b for b in preview["preview"]["blockers"]
                    if b.get("condition") == CONDITION_MISSED_REVERSAL)
                assert receipt_label in preview_blocker["message"]
                assert preview_blocker["items"][0]["source_document"]["id"] == receipt_id

                # 正式执行：真实 MCP 调用被同一放行闸拦下，错误指向原收款单与处理入口
                reply, error_body = await call(
                    "month_end_close", period="2026-06",
                    require_confirm=False, dry_run=False)
                assert reply.isError is True
                assert error_body["ok"] is False
                err = error_body["error"]
                assert err["code"] == "VALIDATION_ERROR"
                assert receipt_label in err["message"]
                assert err["data"]["stage"] == "pre_check"
                blocker = next(
                    b for b in err["data"]["blockers"]
                    if b.get("condition") == CONDITION_MISSED_REVERSAL)
                assert blocker["items"][0]["source_document"]["id"] == receipt_id
                assert blocker["items"][0]["source_document"]["no"] == receipt_label
                assert blocker["items"][0]["source_document"]["route"] == "/funds/transactions"

        asyncio.run(scenario())
        assert _fingerprint(db) == before


class TestAllowedAutoReversalPathsAgreeEndToEnd:
    def test_销售单_两条取消路径一致_且独立核对与月结预览放行(self, client, db):
        product_a, _ = api_create_product(client, _h())
        product_b, _ = api_create_product(client, _h())
        bank_id = _seed_opening(client, items=[
            {"product_id": product_a, "quantity": 100, "unit_cost": "50.00"},
            {"product_id": product_b, "quantity": 100, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, _h())

        # 路径 A：先逐笔冲销收款，再取消
        sale_a, receipt_a, _ = _new_paid_sale(
            client, product_id=product_a, customer_id=customer_id, bank_id=bank_id)
        reverse_a = client.post(f"/api/receipts/{receipt_a}/reverse", headers=_h())
        assert reverse_a.status_code == 200, reverse_a.text
        cancel_a = client.post(f"/api/sales/{sale_a}/cancel", headers=_h())
        assert cancel_a.status_code == 200, cancel_a.text

        # 路径 B：整单取消并显式声明已实际退款
        sale_b, receipt_b, _ = _new_paid_sale(
            client, product_id=product_b, customer_id=customer_id, bank_id=bank_id)
        cancel_b = client.post(
            f"/api/sales/{sale_b}/cancel?cash_handling=refund", headers=_h())
        assert cancel_b.status_code == 200, cancel_b.text

        sig_a = _cash_signature(db, order_id=sale_a, cash_id=receipt_a, kind="receipt")
        sig_b = _cash_signature(db, order_id=sale_b, cash_id=receipt_b, kind="receipt")
        assert sig_a == sig_b, f"两条路径签名不一致: A={sig_a} B={sig_b}"
        assert sig_b["mirror_amounts"] == [Decimal("-202.00")]
        assert sig_b["order_reversal_moves"] == 1
        assert sig_b["cash_original_moves"] == 1
        assert sig_b["cash_reversal_moves"] == 1
        assert sig_b["reversal_tx_count"] == 1
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="10000.00",
            receivable="0", payable="0")

        recon = _recon(client)
        assert recon["status"] == "passed", recon["items"]
        summary = _summary(client)
        assert _by_key(summary)["business_reconciliation"]["state"] == "verified_in_scope"
        assert summary["release_conditions"]["ready"] is True
        preview = _preview(client)
        assert preview["can_close"] is True, preview["blockers"]
        assert preview["blockers"] == []

    def test_采购单_两条取消路径一致_且独立核对与月结预览放行(self, client, db):
        bank_id = _seed_opening(client)
        supplier_id, _ = api_create_supplier(client, _h())
        product_a, _ = api_create_product(client, _h())
        product_b, _ = api_create_product(client, _h())

        # 路径 A：先逐笔冲销付款，再取消
        purchase_a, payment_a, _ = _new_paid_purchase(
            client, product_id=product_a, supplier_id=supplier_id, bank_id=bank_id)
        reverse_a = client.post(f"/api/payments/{payment_a}/reverse", headers=_h())
        assert reverse_a.status_code == 200, reverse_a.text
        cancel_a = client.post(f"/api/purchases/{purchase_a}/cancel", headers=_h())
        assert cancel_a.status_code == 200, cancel_a.text

        # 路径 B：整单取消并显式声明已实际退款
        purchase_b, payment_b, _ = _new_paid_purchase(
            client, product_id=product_b, supplier_id=supplier_id, bank_id=bank_id)
        cancel_b = client.post(
            f"/api/purchases/{purchase_b}/cancel?cash_handling=refund", headers=_h())
        assert cancel_b.status_code == 200, cancel_b.text

        sig_a = _cash_signature(db, order_id=purchase_a, cash_id=payment_a, kind="payment")
        sig_b = _cash_signature(db, order_id=purchase_b, cash_id=payment_b, kind="payment")
        assert sig_a == sig_b, f"两条路径签名不一致: A={sig_a} B={sig_b}"
        assert sig_b["mirror_amounts"] == [Decimal("-100.00")]
        assert sig_b["order_reversal_moves"] == 1
        assert sig_b["cash_original_moves"] == 1
        assert sig_b["cash_reversal_moves"] == 1
        assert sig_b["reversal_tx_count"] == 1
        _assert_balanced_sheet(
            client, monetary="1000.00", inventory="0",
            receivable="0", payable="0")

        recon = _recon(client)
        assert recon["status"] == "passed", recon["items"]
        summary = _summary(client, date_str="2026-12-31")
        assert _by_key(summary)["business_reconciliation"]["state"] == "verified_in_scope"
        assert summary["release_conditions"]["ready"] is True
        preview = _preview(client)
        assert preview["can_close"] is True, preview["blockers"]
        assert preview["blockers"] == []


class TestForbiddenAutoReversalRefusalEndToEnd:
    def test_带有效收款销售单取消被拒_错误指向原单与处理入口且记录不变(
            self, client, db):
        ctx = _setup_paid_sale(client)
        sid, rid = ctx["sale_id"], ctx["receipt_id"]
        db.expire_all()
        order_no = db.get(models.SaleOrder, sid).order_no
        before = _snapshot(db)

        expected = dict(
            kind_label="收款", related_id=rid, amount="202.00",
            ui_entry="资金流水页 → 收款记录 → 冲销", mcp_tool="reverse_receipt",
        )
        resp = client.post(f"/api/sales/{sid}/cancel", headers=_h())
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        _assert_error_payload(error, **expected)
        assert error["data"]["order_type"] == "销售单"
        assert error["data"]["order_id"] == sid
        assert error["data"]["order_no"] == order_no
        assert order_no in error["message"]

        put = client.put(f"/api/sales/{sid}", headers=_h(),
                         json={"status": "cancelled"})
        assert put.status_code == 409, put.text
        put_error = put.json()["error"]
        _assert_error_payload(put_error, **expected)
        assert put_error["data"]["order_no"] == order_no

        assert _snapshot(db) == before

    def test_带有效付款采购单取消被拒_错误指向原单与处理入口且记录不变(
            self, client, db):
        ctx = _setup_paid_purchase(client)
        pid, pay_id = ctx["purchase_id"], ctx["payment_id"]
        db.expire_all()
        order_no = db.get(models.PurchaseOrder, pid).order_no
        before = _snapshot(db)

        expected = dict(
            kind_label="付款", related_id=pay_id, amount="100.00",
            ui_entry="资金流水页 → 付款记录 → 冲销", mcp_tool="reverse_payment",
        )
        resp = client.post(f"/api/purchases/{pid}/cancel", headers=_h())
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        _assert_error_payload(error, **expected)
        assert error["data"]["order_type"] == "采购单"
        assert error["data"]["order_id"] == pid
        assert error["data"]["order_no"] == order_no
        assert order_no in error["message"]
        assert _snapshot(db) == before

    def test_已有有效退货的销售单取消被拒_错误指向退货记录且记录不变(
            self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        _opening(client, inventory="500", capital="500", items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 2, "113.00", date_str="2026-06-10", customer_id=customer_id)
        return_id = _sale_return(client, sale_id, pid, 1)
        db.expire_all()
        order_no = db.get(models.SaleOrder, sale_id).order_no
        before = (_fingerprint(db), db.query(SaleReturn).count())

        resp = client.post(f"/api/sales/{sale_id}/cancel", headers=h)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "ORDER_CANCEL_HAS_PARTIAL_RETURNS"
        data = error["data"]
        assert data["order_type"] == "销售单"
        assert data["order_id"] == sale_id
        assert data["order_no"] == order_no
        assert data["original_quantity"] == 2
        assert data["returned_quantity"] == 1
        assert data["remaining_quantity"] == 1
        assert data["mcp_tool"] == "return_sale_order"
        assert data["return_entry"]
        assert data["return_summary"]
        assert data["returns"][0]["kind"] == "sale_return"
        assert data["returns"][0]["id"] == return_id
        assert order_no in error["message"]
        assert (_fingerprint(db), db.query(SaleReturn).count()) == before

        # 全部退货后提示不能再整单取消
        _sale_return(client, sale_id, pid, 1)
        resp2 = client.post(f"/api/sales/{sale_id}/cancel", headers=h)
        assert resp2.status_code == 409, resp2.text
        error2 = resp2.json()["error"]
        assert error2["code"] == "ORDER_CANCEL_FULLY_RETURNED"
        assert error2["data"]["remaining_quantity"] == 0
        assert len(error2["data"]["returns"]) == 2

    def test_已月结月份取消被拒_记录不变(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        _opening(client, inventory="500", capital="500", items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
        closed = _post_close(client)
        assert closed.status_code == 200, closed.text
        before = _fingerprint(db)

        resp = client.post(f"/api/sales/{sale_id}/cancel", headers=h)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["action"] == "取消订单"
        assert "已月结" in error["message"]
        assert _fingerprint(db) == before
        db.expire_all()
        assert db.get(models.SaleOrder, sale_id).status == "completed"


class TestEachRuleCatchesErrorCleanPasses:
    def test_四类独立核对与现金流_干净样例不误拦(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(client, pid, 1, "113.00", customer_id=customer_id)
        _sale_return(client, sale_id, pid, 1)
        _receipt(client, sale_id, bank_id, "113.00")
        _payment(client, purchase_id, bank_id, "100.00")

        data = _recon(client)
        assert data["status"] == "passed", data["items"]
        for key in ("orders", "inventory_cost", "funds_counterparties",
                    "cash_flow", "opening_report"):
            assert data["sections"][key]["status"] == "passed", data["sections"][key]
        assert data["items"] == []
        summary = _summary(client)
        assert _by_key(summary)["business_reconciliation"]["state"] == "verified_in_scope"
        assert _preview(client)["can_close"] is True

    def test_规则_销售采购退货_重复凭证能检出并指向原单(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        _opening(client, inventory="500", capital="500", items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
        assert _recon(client)["status"] == "passed"

        db.expire_all()
        orig = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.SALE_ORDER.value,
            AccountMove.source_id == sale_id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        _dup_move(db, orig)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        orders = data["sections"]["orders"]
        amt_item = _items_by_category(orders)["order_voucher_amount"]
        assert amt_item["source_document"]["kind"] == EntityType.SALE_ORDER.value
        assert amt_item["source_document"]["id"] == sale_id
        assert amt_item["expected_value"] == "113.00"
        assert amt_item["actual_value"] == "226.00"
        assert amt_item["difference_direction"] == "overstated"
        assert classify_item_condition(amt_item) == CONDITION_DUPLICATE_ENTRY
        summary = _summary(client)
        assert _by_key(summary)["business_reconciliation"]["state"] == "differences_found"
        assert summary["release_conditions"]["ready"] is False
        assert _preview(client)["can_close"] is False

    def test_规则_库存成本_库存与总账同时重复仍从原单查出(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        assert _recon(client)["status"] == "passed"

        db.expire_all()
        move = db.query(StockMove).filter(
            StockMove.source_type == EntityType.PURCHASE_ORDER.value,
            StockMove.source_id == purchase_id,
        ).one()
        db.add(StockMove(
            account_id=move.account_id, product_id=pid,
            quantity_l1=move.quantity_l1, unit_cost_l2=move.unit_cost_l2,
            total_cost_l2=move.total_cost_l2,
            source_type=EntityType.PURCHASE_ORDER.value,
            source_id=purchase_id, move_date_l1=move.move_date_l1,
        ))
        inv = db.query(Inventory).filter_by(
            account_id=get_account_id(), product_id=pid).one()
        inv.quantity_l4 = 4
        inv.total_value_l4 = 200.0
        inv.average_cost_l4 = 50.0
        orig_move = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PURCHASE_ORDER.value,
            AccountMove.source_id == purchase_id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        _dup_move(db, orig_move)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        orders = data["sections"]["orders"]
        qty_item = _items_by_category(orders)["purchase_quantity"]
        assert qty_item["source_document"]["kind"] == EntityType.PURCHASE_ORDER.value
        assert qty_item["source_document"]["id"] == purchase_id
        assert qty_item["expected_value"] == "2"
        assert qty_item["actual_value"] == "4"
        amt_item = _items_by_category(orders)["order_voucher_amount"]
        assert amt_item["source_document"]["id"] == purchase_id
        assert amt_item["expected_value"] == "100.00"
        assert amt_item["actual_value"] == "200.00"
        inventory = data["sections"]["inventory_cost"]
        cats = _items_by_category(inventory)
        assert cats["inventory_cache_value"]["expected_value"] == "100.00"
        assert cats["inventory_cache_value"]["actual_value"] == "200.00"
        assert cats["inventory_gl_value"]["expected_value"] == "100.00"
        assert cats["inventory_gl_value"]["actual_value"] == "200.00"

    def test_规则_资金往来_收款冲销原凭证仍生效能检出并指向收款(self, client, db):
        ctx = _setup_202_error(client, db)
        receipt_id = ctx["receipt_id"]
        data = _recon(client)
        assert data["status"] == "differences_found"
        funds = data["sections"]["funds_counterparties"]
        assert funds["status"] == "differences_found"
        voucher_items = [i for i in funds["items"] if i["category"] == "receipt_voucher"]
        assert len(voucher_items) == 1
        item = voucher_items[0]
        assert item["source_document"]["kind"] == EntityType.RECEIPT.value
        assert item["source_document"]["id"] == receipt_id
        assert item["source_document"]["no"] == f"收款 #{receipt_id}"
        assert item["expected_value"] == "0.00"
        assert item["actual_value"] == "202.00"
        assert item["difference_direction"] == "overstated"
        assert classify_item_condition(item) == CONDITION_MISSED_REVERSAL

        cf = data["sections"]["cash_flow"]
        missing = [i for i in cf["items"]
                   if i["category"] == "cash_flow_voucher_missing"]
        assert len(missing) == 1
        assert missing[0]["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert missing[0]["expected_value"] == "-202.00"
        assert missing[0]["actual_value"] is None
        assert missing[0]["missing_actual"] is True

    def test_规则_期初与报表_重复期初凭证能检出_仅金额期初待核不误拦(
            self, client, db):
        _opening(client, inventory="300", capital="300", items=None)
        clean = _recon(client)
        assert clean["status"] == "needs_review"
        assert clean["summary"]["differences"] == 0
        assert clean["summary"]["pending"] == 1

        db.expire_all()
        orig = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.OPENING_BALANCE.value,
            AccountMove.is_reversal == False,  # noqa: E712
        ).first()
        assert orig is not None
        _dup_move(db, orig)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        opening = data["sections"]["opening_report"]
        cats = _items_by_category(opening)
        assert "opening_voucher_line" in cats
        assert "opening_report_explanation" in cats
        summary = _summary(client)
        business = _by_key(summary)["business_reconciliation"]
        assert business["state"] == "differences_found"
        duplicate = [row for row in business["confirmed_errors"]
                     if row["blocking_condition"] == CONDITION_DUPLICATE_ENTRY]
        assert duplicate
        assert summary["release_conditions"]["ready"] is False
        assert _preview(client)["can_close"] is False

    def test_规则_放行条件_对象错配阻断月结_正常样例不误拦(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_a, _ = api_create_customer(client, h)
        customer_b, _ = api_create_customer(client, h)
        _opening(client, inventory="500", capital="500", items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_a)

        # 正常样例：业务核对相符、月结预览放行
        clean = _summary(client)
        assert _by_key(clean)["business_reconciliation"]["state"] == "verified_in_scope"
        assert _preview(client)["can_close"] is True

        # 制造对象错配：把销售单客户改成另一个客户，业务对象与凭证挂账对象不一致
        db.expire_all()
        order = db.query(models.SaleOrder).filter(models.SaleOrder.id == sale_id).one()
        db.load_history((order, {"customer_id": customer_b}))

        data = _summary(client)
        business = _by_key(data)["business_reconciliation"]
        assert business["state"] == "differences_found"
        mismatch = [row for row in business["confirmed_errors"]
                    if row["blocking_condition"] == CONDITION_OBJECT_MISMATCH]
        assert mismatch, business["confirmed_errors"]
        assert any(row["source_document"]["kind"] == EntityType.CUSTOMER.value
                   for row in mismatch)
        release = data["release_conditions"]
        assert release["ready"] is False
        assert any(b["condition"] == CONDITION_OBJECT_MISMATCH
                   for b in release["blockers"])
        preview = _preview(client)
        assert preview["can_close"] is False
        assert any(b.get("condition") == CONDITION_OBJECT_MISMATCH
                   for b in preview["blockers"])
        blocked = _post_close(client)
        assert blocked.status_code == 422, blocked.text
        assert any(b["condition"] == CONDITION_OBJECT_MISMATCH
                   for b in _error(blocked)["data"]["blockers"])
