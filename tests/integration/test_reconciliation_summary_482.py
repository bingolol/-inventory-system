"""#482 报表与助手分项展示：核对结果集成验收。

验收场景：
1. 四行分项齐全：资产负债表等式（原字段保留、有边界说明、self_evident 不计入独立验证）、
   业务核对（四态之一）、银行对账（未建调节表显示未对账）、月结（能否结账与阻断原因）；
2. 有差异与待核同时存在，并带出覆盖范围与跳过原因；
3. 报表页接口、月结预览和助手（get_balance_sheet）读同一份核对结果；
4. 核对只读，不改报表原值。
"""
import uuid

import pytest

from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models import BankAccount, Inventory, StockMove
from models_finance import AccountMove, AccountMoveLine
from operation_result import EntityType

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="summary"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", items=None):
    payload = {
        "date": date_str,
        "cash_balance": "0", "bank_balance": bank, "accounts_receivable": "0",
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": "0",
        "force": False,
    }
    if items is not None:
        payload["items"] = [
            {"product_id": pid, "quantity": qty, "unit_cost": str(cost)}
            for pid, qty, cost in items
        ]
    resp = client.post("/api/opening-balances", json=payload, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _no_invoice_purchase(client, supplier_id, product_id, qty, unit_price,
                         date_str="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": date_str,
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price)}],
        "idempotency_key": _key("buy"),
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _no_invoice_sale(client, product_id, qty, gross_unit_price,
                     date_str="2026-06-10", customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": date_str,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": qty,
                   "gross_unit_price": str(gross_unit_price)}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _sale_return(client, sale_id, product_id, qty, date_str="2026-06-20"):
    resp = client.post(f"/api/sales/{sale_id}/return", headers=_h(), json={
        "return_date": date_str,
        "reason": "测试退货",
        "items": [{"product_id": product_id, "quantity": qty}],
    })
    assert resp.status_code == 200, resp.text
    return field(resp.json(), "entity_id") or resp.json()


def _receipt(client, sale_id, bank_id, amount, date_str="2026-06-20"):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": str(amount),
        "receipt_method": "company",
        "receipt_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _payment(client, purchase_id, bank_id, amount, date_str="2026-06-25"):
    resp = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _summary(client, date_str="2026-06-30"):
    resp = client.get("/api/accounting/reconciliation-summary",
                      params={"date": date_str}, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "reconciliation_summary"
    assert data["read_only"] is True
    return data


def _by_key(summary):
    return {row["key"]: row for row in summary["checks"]}


def _fingerprint(db):
    db.expire_all()
    return {
        "stock_moves": db.query(StockMove).count(),
        "moves": db.query(AccountMove).count(),
        "lines": db.query(AccountMoveLine).count(),
        "inventory": [
            (row.product_id, str(row.quantity_l4), str(row.total_value_l4))
            for row in db.query(Inventory).order_by(Inventory.id).all()
        ],
        "banks": [
            (row.id, str(row.balance_l4))
            for row in db.query(BankAccount).order_by(BankAccount.id).all()
        ],
    }


def _dup_move(db, orig_move, *, name_suffix="DUP"):
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == orig_move.id).all()
    dup = AccountMove(
        ledger_id=orig_move.ledger_id,
        journal_id=orig_move.journal_id,
        name=f"{orig_move.name or 'M'}-{name_suffix}-{uuid.uuid4().hex[:4]}",
        move_type=orig_move.move_type,
        date_l1=orig_move.date_l1,
        state="posted",
        ref=orig_move.ref,
        source_type=orig_move.source_type,
        source_id=orig_move.source_id,
        amount_total_l2=float(orig_move.amount_total_l2),
        amount_untaxed_l2=float(orig_move.amount_untaxed_l2),
        amount_tax_l2=float(orig_move.amount_tax_l2),
        is_reversal=False,
    )
    db.add(dup)
    db.flush()
    for line in lines:
        db.add(AccountMoveLine(
            move_id=dup.id,
            ledger_account_id=line.ledger_account_id,
            debit_l2=float(line.debit_l2),
            credit_l2=float(line.credit_l2),
            name=line.name,
            partner_id=line.partner_id,
            partner_type=line.partner_type,
        ))
    return dup


class TestFourRowsAndBoundedEquation:
    def test_四行分项齐全且等式提示有边界(self, client, db):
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

        before = _fingerprint(db)
        bs_before = client.get("/api/financial-reports/balance-sheet",
                               params={"date": "2026-06-30"}, headers=h)
        assert bs_before.status_code == 200, bs_before.text

        data = _summary(client)
        assert data["as_of"] == "2026-06-30"
        assert data["period"] == "2026-06"
        assert [row["key"] for row in data["checks"]] == [
            "balance_sheet_equation",
            "business_reconciliation",
            "bank_reconciliation",
            "month_end",
        ]
        rows = _by_key(data)

        equation = rows["balance_sheet_equation"]
        assert equation["state"] == "balanced"
        assert equation["state_label"] == "平衡"
        assert equation["valid"] is True
        assert equation["identity"] == "self_evident"
        assert equation["independent"] is False
        assert equation["missing_fields"] == []
        assert equation["result"]["total_assets"] is not None
        assert "复算一致" in equation["ai_instruction"]
        assert "不计入独立验证" in equation["ai_instruction"]
        assert "可以继续" not in equation["ai_instruction"]
        assert equation["boundary"] == equation["ai_instruction"]

        # 等式接口保留原判断与接口字段，只改提示
        check = client.get("/api/accounting/balance-sheet",
                           params={"date": "2026-06-30"}, headers=h)
        assert check.status_code == 200, check.text
        legacy = check.json()
        assert legacy["valid"] is True
        assert legacy["identity"] == "self_evident"
        assert legacy["missing_fields"] == []
        assert legacy["result"]["total_assets"] is not None
        assert legacy["rules"]
        assert "可以继续" not in legacy["ai_instruction"]
        assert "不计入独立验证" in legacy["ai_instruction"]

        business = rows["business_reconciliation"]
        assert business["state"] == "verified_in_scope"
        assert business["state_label"] == "本次已核范围相符"
        assert business["has_differences"] is False
        assert business["has_pending"] is False
        assert business["run"] is True
        assert business["coverage"]["sections"]
        assert business["verification"]["self_evident_counted_as_independent"] is False
        assert "不计入独立验证" in business["verification"]["note"]
        assert data["verification"]["self_evident"] == ["balance_sheet_equation"]
        assert data["verification"]["independent"] == ["business_reconciliation"]

        bank = rows["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["state_label"] == "未对账"
        assert bank["all_confirmed"] is False
        assert bank["blocking"] is False

        month_end = rows["month_end"]
        assert month_end["period"] == "2026-06"
        assert month_end["state"] in ("ready", "blocked", "closed")
        assert month_end["state_label"] in ("可结账", "暂不能结账", "已月结")
        assert isinstance(month_end["blockers"], list)

        bs_after = client.get("/api/financial-reports/balance-sheet",
                              params={"date": "2026-06-30"}, headers=h)
        assert bs_after.status_code == 200
        assert bs_after.json() == bs_before.json()
        assert _fingerprint(db) == before


class TestDifferencesAndPendingCoexist:
    def test_有差异与待核同时存在并带出覆盖范围与跳过原因(self, client, db):
        _opening(client, inventory="300", capital="300", items=None)
        db.expire_all()
        orig = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.OPENING_BALANCE.value,
            AccountMove.is_reversal == False,  # noqa: E712
        ).first()
        assert orig is not None
        _dup_move(db, orig)
        db.commit()

        data = _summary(client)
        business = _by_key(data)["business_reconciliation"]

        assert business["state"] == "differences_found"
        assert business["has_differences"] is True
        assert business["has_pending"] is True
        assert business["states"] == ["differences_found", "needs_review"]
        assert business["state_labels"] == ["有差异", "待核"]
        statuses = {item["status"] for item in business["items"]}
        assert {"difference", "pending_review"} <= statuses
        assert business["summary"]["differences"] >= 1
        assert business["summary"]["pending"] >= 1

        # 覆盖范围与跳过原因同时带出（按历史截止日核对时缓存不参与比较）
        assert business["coverage"]["sections"]
        skipped = business["coverage"]["skipped"]
        assert skipped
        assert any("未提供库存缓存快照" in row["reason"] for row in skipped)
        assert any("未提供银行账户余额快照" in row["reason"] for row in skipped)


class TestSharedSummaryAcrossEntrances:
    def test_报表页_月结预览_助手读同一份核对结果(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        _no_invoice_purchase(client, supplier_id, pid, 2, "50")

        web = _summary(client, "2026-06-30")

        preview_resp = client.get("/api/finance/month-close/preview",
                                  params={"period": "2026-06"}, headers=h)
        assert preview_resp.status_code == 200, preview_resp.text
        preview = preview_resp.json()
        assert "reconciliation" in preview
        assert preview["reconciliation"] == web

        from mcp_server import tools
        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account({
            "account_id": get_account_id(),
            "instance_id": identity["instance_id"],
        })
        assistant = tools.TOOL_HANDLERS["get_balance_sheet"](
            {"date": "2026-06-30", "reconcile": False, "summary_only": True})
        assert assistant["ok"] is True
        assert assistant["checks"] == web

        from mcp_server.resources import read_resource
        resource = read_resource(
            "accounting://report/balance-sheet?date=2026-06-30")
        assert resource["checks"] == web
