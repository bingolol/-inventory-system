"""#488 应付核对按来源分项：无关费用不再让旧供应商错配变成「已更正」。

复验报告规格轴 2：
- 应付总账核对遇费用/资产等其他来源时整段跳过，供应商分户错配随之消失，
  历史回放把上期异常标成已更正；
- 口径：采购/退货/付款来源继续逐项核对，费用/资产等其他来源单列跳过清单（含原因）；
  覆盖不足时历史回放保留上期异常标「未复核」，只有同范围核对相符才消除。
"""
import uuid

import pytest

from factories import api_create_bank_account, api_create_product, api_create_supplier
from helpers import get_account_id, get_entity_id, make_headers
from models import PurchaseOrder

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="pay488"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, bank="1000"):
    resp = client.post("/api/opening-balances", json={
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": bank,
        "accounts_receivable": "0", "inventory_value": "0",
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": bank, "retained_earnings": "0", "force": False,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text


def _purchase(client, supplier_id, product_id, qty=2, unit_price="50.00",
              date_str="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": date_str,
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": unit_price}],
        "idempotency_key": _key("buy"),
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _inject_supplier_mismatch(db, purchase_id, wrong_supplier_id):
    """模拟旧数据：采购单改挂另一供应商，应付凭证分户仍留在原供应商名下。

    分录行受不可变触发器保护，不直接改凭证；改原单归属得到同样的分户错配形状
    （订单推导应有余额归 A，总账实际余额仍在 B）。
    """
    db.expire_all()
    order = db.get(PurchaseOrder, purchase_id)
    assert order is not None
    order.supplier_id = wrong_supplier_id
    db.commit()


def _expense(client, amount="30.00", date_str="2026-07-15"):
    resp = client.post("/api/expenses", json={
        "payment_status": "unpaid", "category": "办公用品",
        "functional_category": "管理费用", "amount": amount,
        "expense_date": date_str, "payment_method": "company",
        "description": "虚构办公费用",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return get_entity_id(resp.json())


def _pay_expense(client, expense_id, bank_id, amount, date_str="2026-07-20"):
    resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0, "payment_type": "expense",
        "related_entity_type": "expense", "related_entity_id": expense_id,
        "amount": amount, "payment_method": "company",
        "payment_date": date_str, "description": "虚构费用付款",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return get_entity_id(resp.json())


def _summary(client, date_str="2026-07-31"):
    resp = client.get("/api/accounting/reconciliation-summary",
                      params={"date": date_str}, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    business = next(row for row in data["checks"]
                    if row["key"] == "business_reconciliation")
    return data, business


def _history(client):
    resp = client.get("/api/accounting/history-replay", headers=_h(),
                      params={"start_month": "2026-06", "end_month": "2026-07"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _seed_mismatch(client, db):
    product_id, _ = api_create_product(client, _h())
    supplier_a, _ = api_create_supplier(client, _h(), name="虚构供应商甲")
    supplier_b, _ = api_create_supplier(client, _h(), name="虚构供应商乙")
    _opening(client)
    purchase_id = _purchase(client, supplier_b, product_id)
    _inject_supplier_mismatch(db, purchase_id, supplier_a)
    return supplier_a, supplier_b, purchase_id


class TestPayableSourceSplit:
    def test_新增无关费用后供应商分户错配仍报出且7月月结仍被阻断(self, client, db):
        supplier_a, supplier_b, purchase_id = _seed_mismatch(client, db)

        _, june_business = _summary(client, "2026-06-30")
        june_diffs = [
            row for row in june_business["confirmed_errors"]
            if row["category"] == "payable_by_supplier"
        ]
        assert {row["source_document"]["id"] for row in june_diffs} == {
            supplier_a, supplier_b}

        expense_id = _expense(client, "30.00", "2026-07-15")

        _, july_business = _summary(client, "2026-07-31")
        july_diffs = [
            row for row in july_business["confirmed_errors"]
            if row["category"] == "payable_by_supplier"
        ]
        assert {row["source_document"]["id"] for row in july_diffs} == {
            supplier_a, supplier_b}, july_business["confirmed_errors"]
        # 采购来源总账核对没有被整段跳过
        skipped_objects = {
            row["object"] for row in july_business["coverage"]["skipped"]}
        assert "应付账款总账核对" not in skipped_objects
        assert "应付账款分供应商核对" not in skipped_objects
        other_skip = next(
            row for row in july_business["coverage"]["skipped"]
            if row["object"] == "应付账款其他来源核对")
        assert "费用" in other_skip["reason"]
        assert "30.00" in other_skip["reason"]
        assert not other_skip.get("categories")

        preview = client.get("/api/finance/month-close/preview",
                             params={"period": "2026-07"}, headers=_h())
        assert preview.status_code == 200, preview.text
        assert preview.json()["can_close"] is False
        closed = client.post("/api/finance/month-close", headers=_h(),
                             json={"period": "2026-07", "require_confirm": True})
        assert closed.status_code == 422, closed.text
        assert "VALIDATION_ERROR" in closed.text
        assert expense_id is not None

    def test_费用付款也按其他来源列出且采购核对照常(self, client, db):
        h = _h()
        product_id, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h, name="虚构供应商丙")
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client)
        purchase_id = _purchase(client, supplier_id, product_id)
        pay = client.post("/api/payments", json={
            "withholding_tax_amount": 0, "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": purchase_id, "amount": "100.00",
            "payment_method": "company", "payment_date": "2026-07-10",
            "description": "虚构采购付款", "bank_account_id": bank_id,
        }, headers=h)
        assert pay.status_code in (200, 201), pay.text
        expense_id = _expense(client, "30.00", "2026-07-15")
        _pay_expense(client, expense_id, bank_id, "30.00", "2026-07-20")

        _, business = _summary(client, "2026-07-31")
        ap_diffs = [
            row for row in business["confirmed_errors"]
            if row["category"] in ("gl_payable_balance", "payable_by_supplier")
        ]
        assert ap_diffs == [], ap_diffs
        other_skip = next(
            row for row in business["coverage"]["skipped"]
            if row["object"] == "应付账款其他来源核对")
        assert "费用付款" in other_skip["reason"] or "费用单" in other_skip["reason"]


class TestReplayKeepsAnomalyWhenCheckSkipped:
    def test_新增无关费用后历史回放仍把供应商错配记为历史结转(self, client, db):
        supplier_a, supplier_b, purchase_id = _seed_mismatch(client, db)
        _expense(client, "30.00", "2026-07-15")

        data = _history(client)
        june, july = data["months"]
        july_supplier_items = [
            row for row in july["items"]
            if row["category"] == "payable_by_supplier"
        ]
        assert {row["source_document"]["id"] for row in july_supplier_items} == {
            supplier_a, supplier_b}
        assert all(
            row["lifecycle"] == "carried_over"
            for row in july_supplier_items
        )
        assert [
            row for row in july["corrected_items"]
            if row["category"] == "payable_by_supplier"
        ] == []
        assert july["summary"]["corrected"] == 0
        june_supplier_keys = {
            row["key"] for row in june["items"]
            if row["category"] == "payable_by_supplier"
        }
        assert june_supplier_keys == {row["key"] for row in july_supplier_items}
        assert data["summary"]["corrected_anomalies"] == 0
        assert data["summary"]["active_anomalies"] >= 2
