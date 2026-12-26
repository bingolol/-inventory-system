"""#480 历史只读清单：按月份回放，区分当期新增、历史结转和已更正。

验收覆盖：
1. 隔离账本按月份回放：已知错例（202 元收款后取消）能检出，正常对照不误报；
2. 差异按原单定位首次异常，区分当期新增、历史结转、已更正；
3. 每月比较期初、发生额和期末；不把下月退款或更正倒算到上月；
4. 只读清单不修改任何业务数据。
"""
import uuid
from decimal import Decimal

import pytest

from account_codes import OTHER_PAYABLES
from commands.reversal_ops import reverse_single_receipt
from test_support.journal_bypass import suppress_cash_journal_reversal
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from finance_integration import post_journal
from helpers import field, get_account_id, get_entity_id, make_headers
from models import (
    BankAccount,
    BankTransaction,
    CashFlowTransaction,
    Inventory,
    OpeningBalance,
    Payment,
    Receipt,
    StockMove,
)
from models_finance import AccountMove, AccountMoveLine
from operation_result import EntityType

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="hist"):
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


def _history(client, **params):
    resp = client.get("/api/accounting/history-replay",
                      params=params or None, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "history_replay"
    assert data["read_only"] is True
    assert data["writes"] == []
    return data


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
    }


def _balance(month, key):
    rows = {row["key"]: row for row in month["balances"]}
    assert key in rows, month["balances"]
    return rows[key]


def _item_by_category(items, category):
    matched = [item for item in items if item["category"] == category]
    assert len(matched) == 1, items
    return matched[0]


def _anomaly_by_key(anomalies, key):
    matched = [item for item in anomalies if item["key"] == key]
    assert len(matched) == 1, anomalies
    return matched[0]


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
    return {
        "pid": pid,
        "customer_id": customer_id,
        "bank_id": bank_id,
        "sale_id": sale_id,
        "receipt_id": receipt_id,
        "reversal_id": reversal.id,
        "mirror_tx_id": mirror_tx.id,
    }


class TestMonthlyReplayDetectsKnownError:
    def test_202收款后取消按月回放检出并定位原单且只读(self, client, db):
        ctx = _setup_202_error(client, db)
        before = _fingerprint(db)

        data = _history(client, start_month="2026-06", end_month="2026-06")

        assert data["status"] == "differences_found"
        assert data["period"] == {
            "start_month": "2026-06",
            "end_month": "2026-06",
            "months": ["2026-06"],
            "replayed_from_month": "2026-01",
            "replayed_through_month": "2026-06",
        }
        assert len(data["months"]) == 1
        june = data["months"][0]
        assert june["month"] == "2026-06"
        assert june["period"] == {"start": "2026-06-01", "end": "2026-06-30"}
        assert june["status"] == "differences_found"
        assert june["summary"]["new"] >= 1
        assert june["summary"]["carried_over"] == 0
        assert june["summary"]["corrected"] == 0

        missing = _item_by_category(june["items"], "cash_flow_voucher_missing")
        assert missing["lifecycle"] == "new"
        assert missing["lifecycle_label"] == "当期新增"
        assert missing["first_anomaly_month"] == "2026-06"
        assert missing["first_anomaly_date"] == "2026-06-20"
        assert missing["previous_difference_amount"] is None
        assert missing["difference_changed"] is False
        assert missing["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert missing["source_document"]["id"] == ctx["mirror_tx_id"]
        assert missing["expected_value"] == "-202.00"
        assert missing["actual_value"] is None
        assert missing["actual_display"] == "未找到"
        assert missing["difference_direction"] == "overstated"

        receipt_voucher = _item_by_category(june["items"], "receipt_voucher")
        assert receipt_voucher["expected_value"] == "0.00"
        assert receipt_voucher["actual_value"] == "202.00"
        assert receipt_voucher["difference_amount"] == "202.00"
        assert receipt_voucher["source_document"]["id"] == ctx["receipt_id"]

        anom = _anomaly_by_key(data["anomalies"], missing["key"])
        assert anom["first_anomaly_month"] == "2026-06"
        assert anom["first_anomaly_date"] == "2026-06-20"
        assert anom["source_document"]["id"] == ctx["mirror_tx_id"]
        assert anom["status"] == "active"
        assert anom["corrected_in_month"] is None
        assert anom["first_anomaly"]["expected_value"] == "-202.00"
        assert anom["first_anomaly"]["difference_direction"] == "overstated"
        assert [row["lifecycle"] for row in anom["months"]] == ["new"]

        # 6 月三要素：银行期末多 202，应收期末少 202
        bank = _balance(june, "bank")
        assert bank["label"] == "银行存款"
        assert bank["opening"] == "0.00"
        assert bank["debit"] == "202.00"
        assert bank["credit"] == "0.00"
        assert bank["movement"] == "202.00"
        assert bank["closing"] == "202.00"
        assert bank["expected_opening"] == "0.00"
        assert bank["expected_movement"] == "0.00"
        assert bank["expected_closing"] == "0.00"
        assert bank["opening_difference"] == "0.00"
        assert bank["movement_difference"] == "202.00"
        assert bank["closing_difference"] == "202.00"
        assert bank["has_difference"] is True
        assert bank["difference_direction"] == "overstated"
        assert bank["difference_direction_label"] == "多计"
        assert bank["checked"] is True
        assert bank["check_skipped_reason"] is None
        assert bank["evidence_identity"] == "independent"
        assert bank["continuity"] == {
            "previous_closing": "0.00",
            "opening_equals_previous_closing": True,
            "closing_equals_opening_plus_movement": True,
            "evidence_identity": "self_evident",
        }

        ar = _balance(june, "receivable")
        assert ar["opening"] == "0.00"
        assert ar["debit"] == "202.00"
        assert ar["credit"] == "202.00"
        assert ar["movement"] == "0.00"
        assert ar["closing"] == "0.00"
        assert ar["expected_closing"] == "202.00"
        assert ar["closing_difference"] == "-202.00"
        assert ar["difference_direction"] == "understated"
        assert ar["has_difference"] is True

        # 只读：不改任何业务数据
        assert _fingerprint(db) == before


class TestNormalControlNotFlagged:
    def test_正常业务对照各月不误报且只读(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)

        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(
            client, supplier_id, pid, 2, "50", date_str="2026-06-01")
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
        _sale_return(client, sale_id, pid, 1, date_str="2026-06-20")
        _receipt(client, sale_id, bank_id, "113.00", date_str="2026-06-20")
        _payment(client, purchase_id, bank_id, "100.00", date_str="2026-06-25")

        before = _fingerprint(db)
        data = _history(client, start_month="2026-06", end_month="2026-07")

        assert data["status"] == "passed", data["anomalies"]
        assert data["period"]["months"] == ["2026-06", "2026-07"]
        assert data["summary"]["anomalies"] == 0
        assert data["summary"]["active_anomalies"] == 0
        assert data["summary"]["corrected_anomalies"] == 0
        assert data["summary"]["new"] == 0
        assert data["summary"]["carried_over"] == 0
        assert data["summary"]["corrected"] == 0
        assert data["anomalies"] == []
        for month in data["months"]:
            assert month["status"] == "passed", month
            assert month["items"] == []
            assert month["corrected_items"] == []
            assert month["pending_items"] == []
            assert month["summary"]["active_differences"] == 0
            assert month["summary"]["balance_differences"] == 0
            assert month["summary"]["pending"] == 0
            for row in month["balances"]:
                assert row["checked"] is True, row
                assert row["has_difference"] is False, row
                assert row["closing_difference"] == "0.00"
                assert row["opening_difference"] == "0.00"
                assert row["movement_difference"] == "0.00"
                assert row["continuity"]["opening_equals_previous_closing"] is True
                assert row["continuity"]["closing_equals_opening_plus_movement"] is True

        assert _fingerprint(db) == before


class TestLifecycleNewCarriedOverCorrected:
    def test_错误持续到下月为历史结转首次异常仍在上月(self, client, db):
        _setup_202_error(client, db)

        data = _history(client, start_month="2026-06", end_month="2026-07")

        assert data["status"] == "differences_found"
        assert len(data["months"]) == 2
        june, july = data["months"]
        assert june["month"] == "2026-06"
        assert july["month"] == "2026-07"

        june_missing = _item_by_category(june["items"], "cash_flow_voucher_missing")
        july_missing = _item_by_category(july["items"], "cash_flow_voucher_missing")
        assert june_missing["lifecycle"] == "new"
        assert july_missing["lifecycle"] == "carried_over"
        assert july_missing["lifecycle_label"] == "历史结转"
        assert july_missing["first_anomaly_month"] == "2026-06"
        assert july_missing["first_anomaly_date"] == "2026-06-20"
        assert july_missing["key"] == june_missing["key"]
        assert july_missing["difference_changed"] is False

        june_rv = _item_by_category(june["items"], "receipt_voucher")
        july_rv = _item_by_category(july["items"], "receipt_voucher")
        assert july_rv["lifecycle"] == "carried_over"
        assert july_rv["previous_difference_amount"] == "202.00"
        assert july_rv["difference_amount"] == "202.00"
        assert june_rv["previous_difference_amount"] is None

        assert july["corrected_items"] == []
        assert july["summary"]["new"] == 0
        assert july["summary"]["carried_over"] >= 1
        assert june["summary"]["carried_over"] == 0
        assert june["summary"]["new"] >= 1
        assert data["summary"]["corrected"] == 0

        anom = _anomaly_by_key(data["anomalies"], june_missing["key"])
        assert anom["status"] == "active"
        assert anom["corrected_in_month"] is None
        assert anom["first_anomaly_month"] == "2026-06"
        assert anom["first_anomaly_date"] == "2026-06-20"
        assert [row["lifecycle"] for row in anom["months"]] == ["new", "carried_over"]

        july_bank = _balance(july, "bank")
        assert july_bank["opening"] == "202.00"
        assert july_bank["movement"] == "0.00"
        assert july_bank["closing"] == "202.00"
        assert july_bank["expected_closing"] == "0.00"
        assert july_bank["closing_difference"] == "202.00"
        assert july_bank["has_difference"] is True

    def test_下月补记凭证标已更正且不倒算上月(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_id = _manual_bank_tx(client, bank_id, "inflow", "100.00",
                                "2026-06-15", "货款")
        _classify(client, tx_id, "CF01")

        june_only = _history(client, start_month="2026-06", end_month="2026-06")
        june_initial = june_only["months"][0]
        missing_initial = _item_by_category(
            june_initial["items"], "cash_flow_voucher_missing")
        assert missing_initial["lifecycle"] == "new"
        assert missing_initial["expected_value"] == "100.00"
        assert missing_initial["difference_direction"] == "understated"
        assert june_initial["status"] == "differences_found"

        # 7 月补记凭证，日期落在 7 月：6 月当时仍缺凭证，不应被倒算
        post_journal(db, get_account_id(), EntityType.CASH_FLOW.value, {
            "amount": Decimal("100.00"), "direction": "inflow",
            "flow_category": "operating",
            "counter_account": OTHER_PAYABLES, "date": "2026-07-10",
            "source_model": EntityType.BANK_ENTRY.value, "source_id": tx_id,
        })
        db.commit()

        data = _history(client, start_month="2026-06", end_month="2026-07")

        assert data["status"] == "differences_found"
        june, july = data["months"]

        # 6 月仍按当时有效记录：缺凭证保留，不被 7 月补记倒算
        june_missing = _item_by_category(june["items"], "cash_flow_voucher_missing")
        assert june_missing["lifecycle"] == "new"
        assert june_missing["expected_value"] == "100.00"
        assert june["status"] == "differences_found"
        june_bank = _balance(june, "bank")
        assert june_bank["closing"] == "0.00"
        assert june_bank["expected_closing"] == "100.00"
        assert june_bank["closing_difference"] == "-100.00"
        assert june_bank["difference_direction"] == "understated"

        # 7 月：缺凭证消失，原差异列入已更正
        assert july["items"] == []
        assert july["status"] == "differences_found"
        assert july["summary"]["active_differences"] == 0
        assert july["summary"]["balance_differences"] >= 1
        assert july["summary"]["corrected"] >= 1

        corrected = _item_by_category(july["corrected_items"], "cash_flow_voucher_missing")
        assert corrected["lifecycle"] == "corrected"
        assert corrected["lifecycle_label"] == "已更正"
        assert corrected["corrected_in_month"] == "2026-07"
        assert corrected["last_seen_month"] == "2026-06"
        assert corrected["first_anomaly_month"] == "2026-06"
        assert corrected["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert corrected["source_document"]["id"] == tx_id
        assert corrected["expected_value"] == "100.00"

        # 7 月三要素：期初 0（当时账上没有凭证）、发生额 +100、期末 100 与应有一致
        july_bank = _balance(july, "bank")
        assert july_bank["opening"] == "0.00"
        assert july_bank["debit"] == "100.00"
        assert july_bank["credit"] == "0.00"
        assert july_bank["movement"] == "100.00"
        assert july_bank["closing"] == "100.00"
        assert july_bank["expected_opening"] == "100.00"
        assert july_bank["expected_movement"] == "0.00"
        assert july_bank["expected_closing"] == "100.00"
        assert july_bank["opening_difference"] == "-100.00"
        assert july_bank["movement_difference"] == "100.00"
        assert july_bank["closing_difference"] == "0.00"
        assert july_bank["has_difference"] is True
        assert july_bank["difference_direction"] == "overstated"
        assert july_bank["continuity"]["previous_closing"] == "0.00"
        assert july_bank["continuity"]["opening_equals_previous_closing"] is True

        anom = _anomaly_by_key(data["anomalies"], june_missing["key"])
        assert anom["status"] == "corrected"
        assert anom["corrected_in_month"] == "2026-07"
        assert anom["first_anomaly_month"] == "2026-06"
        assert anom["source_document"]["id"] == tx_id
        assert [row["lifecycle"] for row in anom["months"]] == ["new", "corrected"]
        assert data["summary"]["active_anomalies"] == 0
        assert data["summary"]["corrected_anomalies"] == len(data["anomalies"])
        assert data["summary"]["corrected_anomalies"] >= 1

    def test_回放起点晚于首次异常仍定位首次异常(self, client, db):
        ctx = _setup_202_error(client, db)

        data = _history(client, start_month="2026-07", end_month="2026-07")

        assert data["period"]["months"] == ["2026-07"]
        assert data["period"]["replayed_from_month"] == "2026-01"
        assert len(data["months"]) == 1
        july = data["months"][0]
        missing = _item_by_category(july["items"], "cash_flow_voucher_missing")
        assert missing["lifecycle"] == "carried_over"
        assert missing["first_anomaly_month"] == "2026-06"
        assert missing["first_anomaly_date"] == "2026-06-20"

        anom = _anomaly_by_key(data["anomalies"], missing["key"])
        assert anom["first_anomaly_month"] == "2026-06"
        assert anom["source_document"]["id"] == ctx["mirror_tx_id"]
        assert anom["status"] == "active"
        assert [row["lifecycle"] for row in anom["months"]] == ["carried_over"]


class TestMonthlyThreeElements:
    def test_下月收款不倒算上月_每月比较期初发生额期末(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
        _receipt(client, sale_id, bank_id, "113.00", date_str="2026-07-05")

        data = _history(client, start_month="2026-06", end_month="2026-07")

        assert data["status"] == "passed", data["anomalies"]
        june, july = data["months"]
        assert june["items"] == [] and july["items"] == []

        # 6 月：销售已发生、7 月收款尚未发生，不得把 7 月收款倒算进 6 月
        june_bank = _balance(june, "bank")
        assert (june_bank["opening"], june_bank["movement"], june_bank["closing"]) == (
            "1000.00", "0.00", "1000.00")
        assert june_bank["expected_movement"] == "0.00"
        assert june_bank["closing_difference"] == "0.00"

        june_ar = _balance(june, "receivable")
        assert (june_ar["opening"], june_ar["debit"], june_ar["credit"],
                june_ar["movement"], june_ar["closing"]) == (
            "0.00", "113.00", "0.00", "113.00", "113.00")
        assert june_ar["expected_opening"] == "0.00"
        assert june_ar["expected_movement"] == "113.00"
        assert june_ar["expected_closing"] == "113.00"
        assert june_ar["closing_difference"] == "0.00"
        assert june_ar["continuity"]["opening_equals_previous_closing"] is True

        # 7 月：期初承接 6 月期末，发生额为 7 月收款，期末归零
        july_bank = _balance(july, "bank")
        assert (july_bank["opening"], july_bank["debit"], july_bank["credit"],
                july_bank["movement"], july_bank["closing"]) == (
            "1000.00", "113.00", "0.00", "113.00", "1113.00")
        assert july_bank["expected_opening"] == "1000.00"
        assert july_bank["expected_movement"] == "113.00"
        assert july_bank["expected_closing"] == "1113.00"
        assert july_bank["closing_difference"] == "0.00"
        assert july_bank["continuity"]["previous_closing"] == "1000.00"
        assert july_bank["continuity"]["opening_equals_previous_closing"] is True

        july_ar = _balance(july, "receivable")
        assert (july_ar["opening"], july_ar["debit"], july_ar["credit"],
                july_ar["movement"], july_ar["closing"]) == (
            "113.00", "0.00", "113.00", "-113.00", "0.00")
        assert july_ar["expected_opening"] == "113.00"
        assert july_ar["expected_movement"] == "-113.00"
        assert july_ar["expected_closing"] == "0.00"
        assert july_ar["closing_difference"] == "0.00"
        assert july_ar["continuity"]["previous_closing"] == "113.00"
        assert july_ar["continuity"]["opening_equals_previous_closing"] is True


class TestDefaultRangeAndEmptyLedger:
    def test_无参数默认按最早到最晚业务月份回放(self, client):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
        _receipt(client, sale_id, bank_id, "113.00", date_str="2026-07-05")

        data = _history(client)

        assert data["period"]["start_month"] == "2026-01"
        assert data["period"]["end_month"] == "2026-07"
        assert data["period"]["months"] == [
            "2026-01", "2026-02", "2026-03", "2026-04",
            "2026-05", "2026-06", "2026-07",
        ]
        assert data["period"]["replayed_from_month"] == "2026-01"
        assert data["status"] == "passed", data["anomalies"]
        assert len(data["months"]) == 7
        for month in data["months"]:
            assert month["status"] == "passed"
            assert month["items"] == []
            assert month["corrected_items"] == []

    def test_空账本各月相符且余额为零(self, client):
        data = _history(client)

        assert data["status"] == "passed"
        assert len(data["months"]) == 1
        month = data["months"][0]
        assert month["status"] == "passed"
        assert month["items"] == []
        assert month["pending_items"] == []
        for row in month["balances"]:
            assert row["checked"] is True
            assert row["closing"] == "0.00"
            assert row["expected_closing"] == "0.00"
            assert row["closing_difference"] == "0.00"
            assert row["has_difference"] is False
            assert row["continuity"]["opening_equals_previous_closing"] is True


class TestValidation:
    def test_月份参数校验(self, client):
        resp = client.get("/api/accounting/history-replay",
                          params={"start_month": "2026-13"}, headers=_h())
        assert resp.status_code == 422, resp.text

        resp = client.get("/api/accounting/history-replay",
                          params={"start_month": "2026-07", "end_month": "2026-06"},
                          headers=_h())
        assert resp.status_code == 422, resp.text
        err = resp.json()["error"]
        assert err["code"] == "HISTORY_REPLAY_INVALID"
        assert "开始月份不能晚于结束月份" in err["data"]["details"]
