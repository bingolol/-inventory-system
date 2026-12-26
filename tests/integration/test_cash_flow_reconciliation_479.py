"""#479 现金流核对：逐笔确认缺凭证或金额不符，另列未分类流水。

验收覆盖：
1. 正常收付款逐笔凭证匹配，差额为 0，核对只读；
2. 收款冲销只冲流水未冲凭证（202 元错例）：逐笔查出缺凭证，差额可解释；
3. 凭证金额与流水不符：逐笔查出金额差异；
4. 未分类流水单独列出，不当作已确认分类；
5. 两笔反向漏记合计为零仍逐笔报警；
6. 非零差额不一律判成错账：期初货币资金、未分类带凭证的正常对照有解释；
7. 正常冲销收款双方凭证对应不误报；
8. 现金流期间参数只作用于现金流分项。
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
    Inventory,
    OpeningBalance,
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


def _key(prefix="cf"):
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


def _recon(client, **params):
    resp = client.get("/api/accounting/independent-reconciliation",
                      params=params or None, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "independent_reconciliation"
    assert data["read_only"] is True
    return data


def _cf_section(data):
    assert "cash_flow" in data["sections"], list(data["sections"])
    return data["sections"]["cash_flow"]


def _components(section):
    return {row["code"]: row for row in section["balance_diff"]["components"]}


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
        "bank_txns": db.query(BankTransaction).count(),
        "openings": db.query(OpeningBalance).count(),
        "receipts": db.query(Receipt).count(),
    }


class TestNormalCashFlowPassed:
    def test_正常收付款逐笔凭证匹配且核对只读(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(client, pid, 1, "113.00", customer_id=customer_id)
        _receipt(client, sale_id, bank_id, "113.00")
        _payment(client, purchase_id, bank_id, "100.00")

        before = _fingerprint(db)
        data = _recon(client)

        assert data["status"] == "passed", data["items"]
        cf = _cf_section(data)
        assert cf["status"] == "passed", cf["items"]
        assert cf["items"] == []
        assert cf["unclassified_flows"] == []
        assert cf["balance_diff"]["cash_balance_diff"] == "0.00"
        assert cf["balance_diff"]["explained"] is True
        assert cf["balance_diff"]["unexplained_amount"] == "0.00"
        assert cf["coverage"]["scanned"]["flows"] == 2
        assert cf["coverage"]["scanned"]["classified_flows"] == 2
        assert _fingerprint(db) == before


class TestMissingVoucherFoundPerFlow:
    def test_收款冲销只冲流水未冲凭证逐笔查出缺凭证(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        sale_id = _no_invoice_sale(client, pid, 1, "202.00")
        receipt_id = _receipt(client, sale_id, bank_id, "202.00")

        # 202 元错例：只冲银行流水、不反向原收款凭证（测试旁路）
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

        before = _fingerprint(db)
        data = _recon(client)

        assert data["status"] == "differences_found"
        cf = _cf_section(data)
        assert cf["status"] == "differences_found"
        missing = [i for i in cf["items"]
                   if i["category"] == "cash_flow_voucher_missing"]
        assert len(missing) == 1, cf["items"]
        item = missing[0]
        assert item["status"] == "difference"
        assert item["is_difference"] is True
        assert item["expected_value"] == "-202.00"
        assert item["actual_value"] is None
        assert item["actual_display"] == "未找到"
        assert item["missing_actual"] is True
        assert item["difference_direction"] == "overstated"
        assert item["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert item["source_document"]["id"] == mirror_tx.id
        assert item["source_document"]["route"] == "/bank-accounts"
        assert item["related_vouchers"] == []
        assert item["handling_entry"]["entries"], item["handling_entry"]
        assert item["evidence_identity"] == "independent"

        bd = cf["balance_diff"]
        assert bd["cash_balance_diff"] == "-202.00"
        assert bd["explained"] is True
        assert bd["unexplained_amount"] == "0.00"
        assert _components(cf)["flow_voucher_differences"]["amount"] == "-202.00"
        assert _fingerprint(db) == before


class TestVoucherAmountMismatchFound:
    def test_凭证金额与流水不符逐笔查出(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_id = _manual_bank_tx(client, bank_id, "inflow", "100.00",
                                "2026-06-15", "货款")
        _classify(client, tx_id, "CF01")
        # 凭证只记了 80（来源指向本流水），比流水少 20
        post_journal(db, get_account_id(), EntityType.CASH_FLOW.value, {
            "amount": Decimal("80.00"), "direction": "inflow",
            "flow_category": "operating",
            "counter_account": OTHER_PAYABLES, "date": "2026-06-15",
            "source_model": EntityType.BANK_ENTRY.value, "source_id": tx_id,
        })
        db.commit()

        data = _recon(client)
        cf = _cf_section(data)
        assert cf["status"] == "differences_found"
        mismatch = [i for i in cf["items"]
                    if i["category"] == "cash_flow_voucher_mismatch"]
        assert len(mismatch) == 1, cf["items"]
        item = mismatch[0]
        assert item["source_document"]["id"] == tx_id
        assert item["expected_value"] == "100.00"
        assert item["actual_value"] == "80.00"
        assert item["difference_amount"] == "20.00"
        assert item["difference_direction"] == "understated"
        assert len(item["related_vouchers"]) == 1
        assert item["related_vouchers"][0]["debit_total"] == "80.00"

        bd = cf["balance_diff"]
        assert bd["cash_balance_diff"] == "20.00"
        assert bd["explained"] is True
        assert _components(cf)["flow_voucher_differences"]["amount"] == "20.00"


class TestUnclassifiedFlowsListedSeparately:
    def test_未分类流水单独列出不当作已确认分类(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_id = _manual_bank_tx(client, bank_id, "inflow", "300.00",
                                "2026-06-19", "用途不明")

        data = _recon(client)
        cf = _cf_section(data)
        assert cf["status"] == "needs_review"
        assert cf["summary"]["differences"] == 0
        assert cf["summary"]["pending"] == 1
        assert cf["unclassified_flows"], cf
        row = cf["unclassified_flows"][0]
        assert row["flow_kind"] == EntityType.BANK_ENTRY.value
        assert row["id"] == tx_id
        assert row["date"] == "2026-06-19"
        assert row["direction"] == "inflow"
        assert row["amount"] == "300.00"
        assert row["description"] == "用途不明"
        assert row["has_voucher"] is False
        assert row["source_document"]["route"] == "/bank-accounts"

        assert [i["category"] for i in cf["items"]] == ["cash_flow_unclassified"]
        item = cf["items"][0]
        assert item["status"] == "pending_review"
        assert item["is_difference"] is False
        assert item["source_document"]["id"] == tx_id
        assert any("不当作已确认分类" in note for note in item["notes"])
        assert cf["balance_diff"]["cash_balance_diff"] == "0.00"


class TestOppositeMissingVouchersNetZeroStillReported:
    def test_两笔反向漏记合计为零仍逐笔报警(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_in = _manual_bank_tx(client, bank_id, "inflow", "100.00",
                                "2026-06-10", "收款")
        tx_out = _manual_bank_tx(client, bank_id, "outflow", "100.00",
                                 "2026-06-11", "付款")
        _classify(client, tx_in, "CF01")
        _classify(client, tx_out, "CF03")

        data = _recon(client)
        cf = _cf_section(data)
        assert cf["status"] == "differences_found"
        missing = [i for i in cf["items"]
                   if i["category"] == "cash_flow_voucher_missing"]
        assert len(missing) == 2, cf["items"]
        by_id = {i["source_document"]["id"]: i for i in missing}
        assert by_id[tx_in]["expected_value"] == "100.00"
        assert by_id[tx_in]["difference_direction"] == "understated"
        assert by_id[tx_in]["actual_display"] == "未找到"
        assert by_id[tx_out]["expected_value"] == "-100.00"
        assert by_id[tx_out]["difference_direction"] == "overstated"
        assert by_id[tx_out]["actual_display"] == "未找到"

        bd = cf["balance_diff"]
        assert bd["cash_balance_diff"] == "0.00"
        assert bd["explained"] is True
        assert bd["unexplained_amount"] == "0.00"
        assert _components(cf)["flow_voucher_differences"]["amount"] == "0.00"
        assert data["summary"]["by_direction"]["overstated"] >= 1
        assert data["summary"]["by_direction"]["understated"] >= 1


class TestNonZeroDiffNotAutomaticallyError:
    def test_期初货币资金在期间内形成的差额可解释不判错账(self, client, db):
        h = _h()
        api_create_bank_account(client, h)
        _opening(client, bank="1000", capital="1000", date_str="2026-01-01")

        data = _recon(client, start_date="2025-01-01", end_date="2026-06-30")
        cf = _cf_section(data)
        assert cf["period"] == {"start": "2025-01-01", "end": "2026-06-30"}
        bd = cf["balance_diff"]
        assert bd["cash_balance_diff"] == "-1000.00"
        assert bd["explained"] is True
        assert bd["unexplained_amount"] == "0.00"
        assert _components(cf)["opening_balance"]["amount"] == "-1000.00"
        assert cf["status"] == "passed", cf["items"]
        assert cf["items"] == []
        assert data["status"] == "passed", data["items"]

    def test_未分类流水带凭证的非零差额只列待核不判错账(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        tx_id = _manual_bank_tx(client, bank_id, "inflow", "300.00",
                                "2026-06-19", "往来款")
        # 有凭证但分类依据不足（对方科目 2241 不在确认映射内）
        post_journal(db, get_account_id(), EntityType.CASH_FLOW.value, {
            "amount": Decimal("300.00"), "direction": "inflow",
            "flow_category": "operating",
            "counter_account": OTHER_PAYABLES, "date": "2026-06-19",
            "source_model": EntityType.BANK_ENTRY.value, "source_id": tx_id,
        })
        db.commit()

        data = _recon(client)
        assert data["status"] == "needs_review", data["items"]
        assert data["summary"]["differences"] == 0
        cf = _cf_section(data)
        assert cf["status"] == "needs_review"
        assert [i["category"] for i in cf["items"]] == ["cash_flow_unclassified"]
        bd = cf["balance_diff"]
        assert bd["cash_balance_diff"] == "-300.00"
        assert bd["explained"] is True
        assert _components(cf)["unclassified_flows"]["amount"] == "-300.00"
        assert cf["unclassified_flows"][0]["has_voucher"] is True


class TestProperReversalNotFlagged:
    def test_正常冲销收款双方凭证对应不误报(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        sale_id = _no_invoice_sale(client, pid, 1, "113.00", customer_id=customer_id)
        receipt_id = _receipt(client, sale_id, bank_id, "113.00")
        reverse_single_receipt(db, get_account_id(), receipt_id)
        db.commit()

        data = _recon(client)
        cf = _cf_section(data)
        assert cf["status"] == "passed", cf["items"]
        assert cf["items"] == []
        assert cf["balance_diff"]["cash_balance_diff"] == "0.00"
        assert data["status"] == "passed", data["items"]


class TestCashFlowPeriodScope:
    def test_现金流期间参数只作用于现金流分项(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, inventory="200", capital="200", items=[(pid, 20, "10")])
        sale_june = _no_invoice_sale(client, pid, 2, "113.00",
                                     date_str="2026-06-10", customer_id=customer_id)
        _receipt(client, sale_june, bank_id, "226.00", date_str="2026-06-20")
        sale_july = _no_invoice_sale(client, pid, 1, "113.00",
                                     date_str="2026-07-05", customer_id=customer_id)
        _receipt(client, sale_july, bank_id, "113.00", date_str="2026-07-10")

        data = _recon(client, start_date="2026-06-01", end_date="2026-06-30")
        cf = _cf_section(data)
        assert cf["period"] == {"start": "2026-06-01", "end": "2026-06-30"}
        assert cf["coverage"]["scanned"]["bank_transactions"] == 1
        assert cf["balance_diff"]["cash_balance_diff"] == "0.00"
        assert cf["status"] == "passed", cf["items"]

        full = _cf_section(_recon(client))
        assert full["coverage"]["scanned"]["bank_transactions"] == 2
        assert full["balance_diff"]["cash_balance_diff"] == "0.00"
        assert full["status"] == "passed", full["items"]
