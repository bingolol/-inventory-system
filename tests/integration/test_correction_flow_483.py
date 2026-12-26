"""#483 更正流程：只读清单 + 可追溯原单入口 + 更正前后影响预览 + 正式接口 + 更正后复核。

验收覆盖：
1. 清单只读，可追溯到原单、行、流水与凭证（缺失记录明确标未找到，不发假链接）；
2. 更正前后影响预览只读，列出受影响后续月份；
3. 真实更正经用户确认后走正式业务接口（凭证冲红），保留原凭证并写审计记录；
4. 已结账月份不直接回写，不自动改日期、不自动添加平账分录；
5. 更正后复核受影响的后续月份，清除后不再报该差异。
"""
import uuid
from datetime import date, timedelta

import pytest

from commands.reversal_ops import reverse_single_receipt
from test_support.journal_bypass import suppress_cash_journal_reversal
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import field, get_account_id, get_entity_id, make_headers
from models import (
    Account,
    BankAccount,
    BankTransaction,
    CashFlowTransaction,
    Inventory,
    OpeningBalance,
    OperationLog,
    Payment,
    Receipt,
    StockMove,
)
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, Ledger
from operation_result import EntityType

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _iso(value):
    if value is None:
        return None
    if hasattr(value, "date") and callable(value.date):
        return value.date().isoformat()
    return value.isoformat()


def _key(prefix="corr"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", retained="0", cash="0", ar="0", ap="0", items=None):
    payload = {
        "date": date_str,
        "cash_balance": cash, "bank_balance": bank, "accounts_receivable": ar,
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": ap, "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": retained,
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


def _manual_bank_tx(client, bank_id, direction, amount, date_str, description=""):
    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": direction,
        "amount": str(amount),
        "transaction_date": date_str,
        "description": description,
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return get_entity_id(resp.json())


def _classify(client, tx_id, code, basis="测试依据"):
    resp = client.post(
        f"/api/bank-transactions/{tx_id}/classify",
        json={"cash_flow_item_code": code, "basis": basis},
        headers=_h(),
    )
    assert resp.status_code == 200, resp.text


def _setup_202_error(client, db):
    """已知错例：202 元收款后冲销，只冲流水不冲原收款凭证。"""
    h = _h()
    pid, _ = api_create_product(client, h)
    customer_id, _ = api_create_customer(client, h)
    bank_id, _ = api_create_bank_account(client, h)
    _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
    sale_id = _no_invoice_sale(
        client, pid, 1, "202.00", date_str="2026-06-10", customer_id=customer_id)
    receipt_id = _receipt(client, sale_id, bank_id, "202.00", date_str="2026-06-20")
    with suppress_cash_journal_reversal():
        reverse_single_receipt(db, get_account_id(), receipt_id)
    db.commit()
    db.expire_all()
    reversal = db.query(Receipt).filter(
        Receipt.description == f"冲销收款 #{receipt_id}").one()
    mirror_tx = db.query(BankTransaction).filter(
        BankTransaction.source_type == EntityType.RECEIPT.value,
        BankTransaction.source_id == reversal.id,
    ).one()
    original_voucher = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id).first()
    assert original_voucher is not None
    return {
        "pid": pid,
        "customer_id": customer_id,
        "bank_id": bank_id,
        "sale_id": sale_id,
        "receipt_id": receipt_id,
        "reversal_id": reversal.id,
        "mirror_tx_id": mirror_tx.id,
        "voucher_id": original_voucher.id,
        "voucher_name": original_voucher.name,
        "voucher_date": _iso(original_voucher.date_l1),
    }


def _close_month(db, month_key):
    account = db.query(Account).filter(Account.id == get_account_id()).one()
    ledger = db.query(Ledger).filter(Ledger.code == account.code).one()
    year, month = (int(part) for part in month_key.split("-"))
    if month == 12:
        end = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    db.add(AccountPeriod(
        ledger_id=ledger.id,
        name=month_key,
        date_start=date(year, month, 1),
        date_end=end,
        state="closed",
    ))
    db.commit()
    db.expire_all()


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
        "openings": db.query(OpeningBalance).count(),
        "receipts": db.query(Receipt).count(),
        "payments": db.query(Payment).count(),
        "bank_transactions": db.query(BankTransaction).count(),
        "cash_flows": db.query(CashFlowTransaction).count(),
        "operation_logs": db.query(OperationLog).count(),
        "periods": db.query(AccountPeriod).count(),
    }


def _list(client, **params):
    resp = client.get("/api/accounting/correction-list",
                      params=params or None, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "correction_list"
    assert data["check_label"] == "更正只读清单"
    assert data["read_only"] is True
    assert data["writes"] == []
    return data


def _item_by_category(items, category):
    matched = [item for item in items if item["category"] == category]
    assert len(matched) == 1, items
    return matched[0]


def _preview(client, **params):
    resp = client.get("/api/accounting/correction-preview",
                      params=params, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "correction_preview"
    assert data["check_label"] == "更正前后影响预览"
    assert data["read_only"] is True
    assert data["writes"] == []
    return data


def _recheck(client, **params):
    resp = client.get("/api/accounting/correction-recheck",
                      params=params, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "correction_recheck"
    assert data["check_label"] == "更正后复核"
    assert data["read_only"] is True
    assert data["writes"] == []
    return data


class TestCorrectionListReadOnlyTrace:
    def test_更正清单只读_可追溯到原单行流水与凭证(self, client, db):
        ctx = _setup_202_error(client, db)
        before = _fingerprint(db)

        data = _list(client, start_month="2026-06", end_month="2026-06")

        assert data["status"] == "differences_found"
        assert data["summary"]["active"] >= 2
        assert data["summary"]["corrected"] == 0
        assert data["period"]["months"] == ["2026-06"]

        receipt_item = _item_by_category(data["items"], "receipt_voucher")
        assert receipt_item["key"] == (
            f"{receipt_item['section']}:receipt_voucher:"
            f"{EntityType.RECEIPT.value}:{ctx['receipt_id']}")
        assert receipt_item["status"] == "active"
        assert receipt_item["first_anomaly_month"] == "2026-06"
        assert receipt_item["first_anomaly_date"] == "2026-06-20"
        assert receipt_item["first_anomaly_month_closed"] is False
        assert receipt_item["difference_amount"] == "202.00"
        assert receipt_item["difference_direction"] == "overstated"
        assert receipt_item["handling_entry"]["note"]

        trace = receipt_item["trace"]
        assert trace["source_document"]["found"] is True
        assert trace["source_document"]["kind"] == EntityType.RECEIPT.value
        assert trace["source_document"]["id"] == ctx["receipt_id"]
        assert trace["source_document"]["route"] == "/funds/transactions"
        assert trace["lines"] == {"items": [], "status": "not_applicable"}
        assert trace["transactions"] == {"items": [], "status": "not_recorded"}
        assert trace["vouchers"]["status"] == "found"
        voucher = trace["vouchers"]["items"][0]
        assert voucher["id"] == ctx["voucher_id"]
        assert voucher["found"] is True
        assert voucher["route"] == f"/finance/books?tab=journal&move_id={ctx['voucher_id']}"
        assert trace["missing"] == []
        assert trace["complete"] is True

        interfaces = receipt_item["formal_interfaces"]
        assert len(interfaces) == 1
        iface = interfaces[0]
        assert iface["available"] is True
        assert iface["kind"] == "voucher_reversal"
        assert iface["method"] == "POST"
        assert iface["path"] == "/api/finance/journal/moves/{move_id}/reverse"
        assert iface["resolved_path"] == (
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse")
        assert iface["target"]["id"] == ctx["voucher_id"]
        assert iface["date_rule"] == "original_document"
        assert iface["requires_confirmation"] is True
        assert iface["preserves_original"] is True
        assert iface["audit_logged"] is True

        missing_item = _item_by_category(data["items"], "cash_flow_voucher_missing")
        missing_trace = missing_item["trace"]
        assert missing_trace["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert missing_trace["source_document"]["id"] == ctx["mirror_tx_id"]
        assert missing_trace["transactions"]["status"] == "found"
        txn = missing_trace["transactions"]["items"][0]
        assert txn["id"] == ctx["mirror_tx_id"]
        assert txn["found"] is True
        assert txn["route"] == "/bank-accounts"
        assert missing_trace["vouchers"] == {"items": [], "status": "missing"}
        assert len(missing_trace["missing"]) == 1
        assert missing_trace["missing"][0]["kind"] == "voucher"
        assert missing_trace["missing"][0]["status"] == "未找到"
        assert "route" not in missing_trace["missing"][0]
        assert missing_trace["complete"] is False
        # 镜像流水缺凭证：正式接口同样指向补冲红原收款凭证
        missing_iface = missing_item["formal_interfaces"][0]
        assert missing_iface["available"] is True
        assert missing_iface["kind"] == "voucher_reversal"
        assert missing_iface["resolved_path"] == (
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse")

        assert _fingerprint(db) == before

    def test_正式接口路径均在应用路由中登记(self, client):
        from fastapi.routing import APIRoute
        from main import app

        registered = set()
        for route in app.routes:
            if isinstance(route, APIRoute):
                for method in route.methods:
                    registered.add((method, route.path))
        expected = {
            ("POST", "/api/finance/journal/moves/{move_id}/reverse"),
            ("POST", "/api/receipts/{receipt_id}/reverse"),
            ("POST", "/api/payments/{payment_id}/reverse"),
            ("POST", "/api/expenses/{expense_id}/reverse"),
            ("POST", "/api/invoices/{invoice_id}/reverse"),
            ("POST", "/api/sales/{sale_id}/cancel"),
            ("POST", "/api/sales/{sale_id}/return"),
            ("POST", "/api/purchases/{purchase_id}/cancel"),
            ("POST", "/api/purchases/{purchase_id}/return"),
            ("POST", "/api/bank-transactions/{bank_transaction_id}/reverse"),
            ("POST", "/api/bank-transactions/{bank_transaction_id}/recognize"),
            ("POST", "/api/cash-flows/transactions/{transaction_id}/reverse"),
            ("POST", "/api/opening-balances"),
            ("PUT", "/api/inventory/{product_id}"),
        }
        assert expected <= registered, expected - registered


class TestCorrectionPreview:
    def test_更正前后影响预览_开放月份可更正并列出受影响后续月份(self, client, db):
        ctx = _setup_202_error(client, db)
        items = _list(client, start_month="2026-06", end_month="2026-07")["items"]
        key = _item_by_category(items, "receipt_voucher")["key"]
        before = _fingerprint(db)

        data = _preview(
            client, anomaly_key=key, correction_date="2026-06-20",
            end_month="2026-07")

        assert data["anomaly_key"] == key
        assert data["allowed"] is True
        assert data["blocked"] is False
        assert data["blockers"] == []
        assert data["date_adjusted"] is False
        assert data["auto_balancing_entry"] is False
        assert data["requires_confirmation"] is True
        assert data["correction_date"] == "2026-06-20"
        assert data["posting_date"] == ctx["voucher_date"]
        assert data["posting_month"] == "2026-06"
        assert data["date_source"] == "original_document"
        assert data["affected_months"] == ["2026-06", "2026-07"]
        assert data["recheck_months"] == ["2026-06", "2026-07"]
        assert data["closed_months"] == []
        assert data["recheck"]["endpoint"] == "/api/accounting/correction-recheck"

        anomaly = data["before"]["anomaly"]
        assert anomaly["difference_amount"] == "202.00"
        assert anomaly["difference_direction"] == "overstated"
        assert anomaly["expected_value"] == "0.00"
        assert anomaly["actual_value"] == "202.00"
        assert anomaly["first_anomaly_month"] == "2026-06"
        assert anomaly["first_anomaly_date"] == "2026-06-20"

        months = {row["month"]: row for row in data["before"]["months"]}
        assert list(months) == ["2026-06", "2026-07"]
        june = months["2026-06"]
        assert june["closed"] is False
        assert june["status"] == "differences_found"
        assert june["anomaly_state"] == "active"
        assert june["lifecycle"] == "new"
        diff_rows = {row["key"]: row for row in june["difference_balances"]}
        assert diff_rows["bank"]["closing_difference"] == "202.00"
        assert diff_rows["bank"]["difference_direction"] == "overstated"
        assert diff_rows["receivable"]["closing_difference"] == "-202.00"
        assert diff_rows["receivable"]["difference_direction"] == "understated"
        july = months["2026-07"]
        assert july["anomaly_state"] == "active"
        assert july["lifecycle"] == "carried_over"
        assert july["closed"] is False

        after = data["after"]
        assert after["applicable"] is True
        assert after["anomaly_resolved"] is True
        assert after["expected_value"] == "0.00"
        assert after["actual_value_after"] == "0.00"
        assert after["difference_amount"] == "0.00"
        assert after["difference_direction"] is None
        after_months = {row["month"]: row for row in after["months"]}
        assert after_months["2026-06"]["changed"] is True
        assert after_months["2026-06"]["needs_recheck"] is True
        assert after_months["2026-06"]["anomaly_state_after"] == "cleared"
        assert after_months["2026-07"]["changed"] is True
        assert after_months["2026-07"]["needs_recheck"] is True

        iface = data["formal_interfaces"][0]
        assert iface["available"] is True
        assert iface["resolved_path"] == (
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse")

        assert _fingerprint(db) == before

    def test_省略更正日期时按原单日期给出预览(self, client, db):
        ctx = _setup_202_error(client, db)
        key = _item_by_category(
            _list(client, start_month="2026-06", end_month="2026-06")["items"],
            "receipt_voucher")["key"]

        data = _preview(client, anomaly_key=key)

        assert data["allowed"] is True
        assert data["correction_date"] is None
        assert data["posting_date"] == ctx["voucher_date"]
        assert data["posting_month"] == "2026-06"
        assert data["date_source"] == "original_document"

    def test_传入日期与正式接口原单日期不一致被拦且不改日期(self, client, db):
        ctx = _setup_202_error(client, db)
        key = _item_by_category(
            _list(client, start_month="2026-06", end_month="2026-06")["items"],
            "receipt_voucher")["key"]
        before = _fingerprint(db)

        data = _preview(
            client, anomaly_key=key, correction_date="2026-07-05",
            end_month="2026-07")

        assert data["allowed"] is False
        assert data["blocked"] is True
        assert data["date_adjusted"] is False
        assert data["auto_balancing_entry"] is False
        assert data["posting_date"] == ctx["voucher_date"]
        assert data["date_source"] == "original_document"
        assert data["after"]["applicable"] is False
        messages = "；".join(row["message"] for row in data["blockers"])
        assert "不自动改日期" in messages
        assert "原单日期" in messages
        assert _fingerprint(db) == before

    def test_未知差异键报校验错误(self, client):
        resp = client.get(
            "/api/accounting/correction-preview",
            params={"anomaly_key": "funds:not-exist:receipt:999"},
            headers=_h(),
        )
        assert resp.status_code == 422, resp.text
        err = resp.json()["error"]
        assert err["code"] == "CORRECTION_REQUEST_INVALID"
        assert "未找到差异项" in err["data"]["details"]

    def test_用户指定日期接口按所选日期预览_缺日期报校验错误(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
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
            AccountMove.is_reversal == False,
        ).one()
        _dup_move(db, orig_move)
        db.commit()
        db.expire_all()

        items = _list(client, start_month="2026-06", end_month="2026-06")["items"]
        item = _item_by_category(items, "purchase_quantity")
        assert item["source_document"]["kind"] == EntityType.PURCHASE_ORDER.value
        assert item["trace"]["lines"]["status"] == "found"
        assert [row["line_no"] for row in item["trace"]["lines"]["items"]] == [1]
        assert [row["kind"] for row in item["formal_interfaces"]] == [
            "purchases_cancel", "purchases_return"]
        before = _fingerprint(db)

        default_preview = _preview(
            client, anomaly_key=item["key"], end_month="2026-06")
        assert default_preview["allowed"] is True
        assert default_preview["formal_kind"] == "purchases_cancel"
        assert default_preview["posting_date"] == "2026-06-01"
        assert default_preview["date_source"] == "original_document"

        missing_date = client.get(
            "/api/accounting/correction-preview",
            params={"anomaly_key": item["key"], "formal_kind": "purchases_return"},
            headers=_h(),
        )
        assert missing_date.status_code == 422, missing_date.text
        err = missing_date.json()["error"]
        assert err["code"] == "CORRECTION_REQUEST_INVALID"
        assert "系统不自动选日期" in err["data"]["details"]

        unknown_kind = client.get(
            "/api/accounting/correction-preview",
            params={"anomaly_key": item["key"], "formal_kind": "not_exist"},
            headers=_h(),
        )
        assert unknown_kind.status_code == 422, unknown_kind.text
        assert "未登记该正式接口或当前不可用" in (
            unknown_kind.json()["error"]["data"]["details"])

        return_preview = _preview(
            client, anomaly_key=item["key"], formal_kind="purchases_return",
            correction_date="2026-06-25", end_month="2026-06")
        assert return_preview["allowed"] is True
        assert return_preview["formal_kind"] == "purchases_return"
        assert return_preview["posting_date"] == "2026-06-25"
        assert return_preview["posting_month"] == "2026-06"
        assert return_preview["date_source"] == "user_selected"
        assert return_preview["date_source_label"] == "用户指定日期"
        assert return_preview["date_adjusted"] is False
        assert return_preview["auto_balancing_entry"] is False
        assert return_preview["affected_months"] == ["2026-06"]
        assert return_preview["recheck_months"] == ["2026-06"]
        assert _fingerprint(db) == before

    def test_已更正差异不能重复更正(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_id = _manual_bank_tx(client, bank_id, "inflow", "100.00",
                                "2026-06-15", "货款")
        _classify(client, tx_id, "CF01")
        # 7 月补记凭证：6 月仍缺、7 月标已更正（沿用 #480 的已更正生命周期）
        from decimal import Decimal
        from account_codes import OTHER_PAYABLES
        from finance_integration import post_journal
        post_journal(db, get_account_id(), EntityType.CASH_FLOW.value, {
            "amount": Decimal("100.00"), "direction": "inflow",
            "flow_category": "operating",
            "counter_account": OTHER_PAYABLES, "date": "2026-07-10",
            "source_model": EntityType.BANK_ENTRY.value, "source_id": tx_id,
        })
        db.commit()
        db.expire_all()
        items = _list(client, start_month="2026-06", end_month="2026-07")["items"]
        item = _item_by_category(items, "cash_flow_voucher_missing")
        assert item["status"] == "corrected"
        assert item["corrected_in_month"] == "2026-07"
        before = _fingerprint(db)

        data = _preview(
            client, anomaly_key=item["key"], correction_date="2026-06-15",
            end_month="2026-07")

        assert data["allowed"] is False
        assert data["blocked"] is True
        messages = "；".join(row["message"] for row in data["blockers"])
        assert "已更正" in messages
        assert data["after"]["applicable"] is False
        assert _fingerprint(db) == before


class TestClosedMonthGuard:
    def test_已结账月份不直接回写_预览阻断且不改日期不加平账分录(self, client, db):
        ctx = _setup_202_error(client, db)
        key = _item_by_category(
            _list(client, start_month="2026-06", end_month="2026-07")["items"],
            "receipt_voucher")["key"]
        _close_month(db, "2026-06")
        before = _fingerprint(db)

        data = _preview(
            client, anomaly_key=key, correction_date="2026-06-20",
            end_month="2026-07")

        assert data["allowed"] is False
        assert data["blocked"] is True
        assert data["date_adjusted"] is False
        assert data["auto_balancing_entry"] is False
        assert data["posting_date"] == ctx["voucher_date"]
        assert data["closed_months"] == ["2026-06"]
        codes = [row["code"] for row in data["blockers"]]
        assert "PERIOD_CLOSED" in codes
        messages = "；".join(row["message"] for row in data["blockers"])
        assert "已结账月份不直接回写" in messages
        assert "不自动改日期" in messages
        assert "不自动添加平账分录" in messages
        before_months = {row["month"]: row for row in data["before"]["months"]}
        assert before_months["2026-06"]["closed"] is True
        assert data["after"]["applicable"] is False
        assert data["after"]["anomaly_resolved"] is True
        assert _fingerprint(db) == before

    def test_已结账月份正式凭证冲红接口被期间闸拦下(self, client, db):
        ctx = _setup_202_error(client, db)
        _close_month(db, "2026-06")
        before = _fingerprint(db)

        resp = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )

        assert resp.status_code == 409, resp.text
        err = resp.json()["error"]
        assert err["code"] == "PERIOD_CLOSED"
        assert err["data"]["period"] == "2026-06"
        assert "红冲凭证" in err["data"]["action"]
        assert _fingerprint(db) == before


class TestFormalCorrectionAndRecheck:
    def test_更正前复核仍报差异存在(self, client, db):
        ctx = _setup_202_error(client, db)
        key = _item_by_category(
            _list(client, start_month="2026-06", end_month="2026-07")["items"],
            "receipt_voucher")["key"]
        before = _fingerprint(db)

        recheck = _recheck(
            client, anomaly_key=key, correction_month="2026-06",
            end_month="2026-07")

        assert recheck["anomaly_status"] == "active"
        assert recheck["anomaly_status_label"] == "仍存在"
        assert recheck["anomaly_cleared"] is False
        assert recheck["status"] == "still_active"
        assert recheck["status_label"] == "差异仍存在"
        months = {row["month"]: row for row in recheck["recheck_months"]}
        assert list(months) == ["2026-06", "2026-07"]
        assert months["2026-06"]["anomaly_state"] == "active"
        assert months["2026-06"]["lifecycle"] == "new"
        assert months["2026-07"]["anomaly_state"] == "active"
        assert months["2026-07"]["lifecycle"] == "carried_over"
        assert key in recheck["remaining"]["active_keys"]
        assert recheck["remaining"]["active_differences"] > 0
        assert _fingerprint(db) == before

    def test_真实更正经正式凭证冲红接口_保留原凭证与审计_复核后续月份清除(self, client, db):
        ctx = _setup_202_error(client, db)
        items = _list(client, start_month="2026-06", end_month="2026-07")["items"]
        key = _item_by_category(items, "receipt_voucher")["key"]
        missing_key = _item_by_category(items, "cash_flow_voucher_missing")["key"]
        original = db.query(AccountMove).filter(AccountMove.id == ctx["voucher_id"]).one()
        original_lines_before = [
            (line.ledger_account_id, str(line.debit_l2), str(line.credit_l2))
            for line in db.query(AccountMoveLine).filter(
                AccountMoveLine.move_id == original.id).order_by(AccountMoveLine.id).all()
        ]
        logs_before = db.query(OperationLog).count()

        resp = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "reversed"
        assert body["original_move_id"] == ctx["voucher_id"]
        reversal_move_id = body["reversal_move_id"]
        assert reversal_move_id != ctx["voucher_id"]
        assert body["source_type"] == EntityType.RECEIPT.value
        assert body["source_id"] == ctx["receipt_id"]

        db.expire_all()
        kept = db.query(AccountMove).filter(AccountMove.id == ctx["voucher_id"]).one()
        assert kept.is_reversal is False
        assert kept.state == "posted"
        assert _iso(kept.date_l1) == ctx["voucher_date"]
        kept_lines = [
            (line.ledger_account_id, str(line.debit_l2), str(line.credit_l2))
            for line in db.query(AccountMoveLine).filter(
                AccountMoveLine.move_id == kept.id).order_by(AccountMoveLine.id).all()
        ]
        assert kept_lines == original_lines_before

        reversal = db.query(AccountMove).filter(AccountMove.id == reversal_move_id).one()
        assert reversal.is_reversal is True
        assert reversal.reversed_entry_id == ctx["voucher_id"]
        assert _iso(reversal.date_l1) == ctx["voucher_date"]
        reversal_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == reversal.id).all()
        reversal_pairs = sorted(
            (line.ledger_account_id, str(line.debit_l2), str(line.credit_l2))
            for line in reversal_lines
        )
        assert reversal_pairs == sorted(
            (acct, credit, debit) for acct, debit, credit in original_lines_before)
        assert db.query(OperationLog).count() == logs_before + 1
        log = db.query(OperationLog).order_by(OperationLog.id.desc()).first()
        assert log.operation == "reverse"
        assert log.entity_type == EntityType.RECEIPT.value
        assert log.entity_id == ctx["receipt_id"]
        assert log.operator == "test-admin"
        assert "冲红凭证" in log.detail

        recheck = _recheck(
            client, anomaly_key=key, correction_month="2026-06",
            end_month="2026-07")

        assert recheck["anomaly_key"] == key
        assert recheck["anomaly_status"] == "absent"
        assert recheck["anomaly_cleared"] is True
        assert recheck["status"] == "cleared"
        assert recheck["status_label"] == "已清除"
        assert recheck["correction_month"] == "2026-06"
        months = {row["month"]: row for row in recheck["recheck_months"]}
        assert list(months) == ["2026-06", "2026-07"]
        for row in months.values():
            assert row["needs_recheck"] is True
            assert row["anomaly_state"] == "absent"
            assert row["active_differences"] == 0
            assert row["closing_balance_differences"] == 0
            assert row["pending"] == 0
            assert row["status"] == "passed"
        assert recheck["remaining"] == {
            "month": "2026-07",
            "active_differences": 0,
            "closing_balance_differences": 0,
            "pending": 0,
            "active_keys": [],
        }

        missing_recheck = _recheck(
            client, anomaly_key=missing_key, correction_month="2026-06",
            end_month="2026-07")
        assert missing_recheck["anomaly_cleared"] is True
        assert missing_recheck["status"] == "cleared"

        after_list = _list(client, start_month="2026-06", end_month="2026-07")
        assert after_list["status"] == "passed"
        assert after_list["items"] == []
        assert after_list["summary"]["total"] == 0
        assert after_list["summary"]["active"] == 0

        again = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )
        assert again.status_code == 409, again.text
        assert again.json()["error"]["code"] == "REVERSAL_ALREADY_DONE"

        reversal_again = client.post(
            f"/api/finance/journal/moves/{reversal_move_id}/reverse",
            headers=_h(),
        )
        assert reversal_again.status_code == 422, reversal_again.text
        assert reversal_again.json()["error"]["code"] == "JOURNAL_REVERSAL_INVALID"

        missing_move = client.post(
            "/api/finance/journal/moves/999999/reverse", headers=_h())
        assert missing_move.status_code == 404, missing_move.text
        assert missing_move.json()["error"]["code"] == "JOURNAL_MOVE_NOT_FOUND"
