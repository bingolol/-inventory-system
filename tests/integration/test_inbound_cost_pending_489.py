"""#489 采购入库成本核对：按原单确定唯一应有金额，不拿实际成本反选预期。

复验报告规范轴 1：
- `_expected_inbound_cost` 返回候选列表，`_build_inventory` 用实际成本反选候选，
  少计 1 元（100 vs 101）仍相符；
- 口径：已抵扣 → 不含税；未抵扣 → 含税；抵扣状态未登记 → 明示待核，不反选。
"""
import uuid
from decimal import Decimal

import pytest

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import PurchaseOrder
from tests.integration.test_purchase_invoice_vat import _switch_to_general
from tests.integration.test_purchase_red_cascade_partial_return import (
    _purchase_with_certified_special,
)
from tests.integration.test_voucher_taxpayer_identity import (
    _create_intake, _run_intake_business)

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _purchase_ordinary(client, db, product_id, *, invoice_date="2026-06-15",
                       quantity=1, unit_price="100.00", tax_rate="0.01"):
    """普票采购（进项不抵扣）：净额 100、税额 1、含税 101，入库成本按含税 101。"""
    net_unit = Decimal(unit_price)
    rate = Decimal(tax_rate)
    gross_unit = (net_unit * (1 + rate)).quantize(Decimal("0.01"))
    line_tax = (gross_unit - net_unit).quantize(Decimal("0.01"))
    supplier_name = f"虚构供应商-{uuid.uuid4().hex[:6]}"
    supplier_id, _ = api_create_supplier(client, H, name=supplier_name)
    intake_id = _create_intake(
        client, direction="in", invoice_type="ordinary", counterparty=supplier_name,
        issue_date=invoice_date,
        amount_with_tax=str((gross_unit * quantity).quantize(Decimal("0.01"))),
        tax_amount=str((line_tax * quantity).quantize(Decimal("0.01"))),
        tax_rate=tax_rate)
    facts = {
        "business_kind": "purchase", "purpose": "resale",
        "actual_date": invoice_date, "delivery_completed": True,
        "partner_id": supplier_id,
        "amount_with_tax": str((gross_unit * quantity).quantize(Decimal("0.01"))),
        "tax_amount": str((line_tax * quantity).quantize(Decimal("0.01"))),
        "input_tax_deducted": False,
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": str(gross_unit), "tax_rate": tax_rate}],
        "settlement": "unpaid",
    }
    result = _run_intake_business(client, intake_id, facts)
    return result["business_id"]


def _reconcile(client, as_of=None):
    params = {"as_of": as_of} if as_of else {}
    resp = client.get("/api/accounting/independent-reconciliation",
                      params=params, headers=H)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body.get("data", body)


def _items_by_category(data, category):
    return [row for row in data["items"] if row["category"] == category]


def _set_deducted(db, order_id, value):
    db.expire_all()
    order = db.get(PurchaseOrder, order_id)
    db.load_history((order, {"input_tax_deducted_l1": value}))


class TestInboundCostNoCandidateMatching:
    def test_未登记抵扣状态明示待核_实际101不再按另一候选放行(self, client, db):
        product_id, _ = api_create_product(client, H)
        order_id = _purchase_ordinary(client, db, product_id)
        # 正常（未抵扣 → 含税 101）应相符
        clean = _reconcile(client)
        assert _items_by_category(clean, "inbound_cost") == []
        assert clean["status"] == "passed", clean["summary"]

        _set_deducted(db, order_id, None)
        data = _reconcile(client)
        inbound = _items_by_category(data, "inbound_cost")
        assert len(inbound) == 1, inbound
        assert inbound[0]["status"] == "pending_review", inbound[0]
        assert inbound[0]["root_cause"] == "inbound_cost_pending_review"
        assert "抵扣状态未登记" in inbound[0]["basis"]
        assert inbound[0]["difference_amount"] is None
        assert data["status"] == "needs_review", data["status"]
        # 库存剩余价值与总账存货余额同步标待核，不按实际数抹平
        assert _items_by_category(data, "inventory_cache_value")[0]["status"] == "pending_review"
        assert _items_by_category(data, "inventory_gl_value")[0]["status"] == "pending_review"

    def test_已抵扣却按含税入账_报差异1元不再反选通过(self, client, db):
        product_id, _ = api_create_product(client, H)
        order_id = _purchase_ordinary(client, db, product_id)
        _set_deducted(db, order_id, True)
        data = _reconcile(client)
        inbound = _items_by_category(data, "inbound_cost")
        assert len(inbound) == 1, inbound
        assert inbound[0]["status"] == "difference", inbound[0]
        assert Decimal(inbound[0]["expected_value"]) == Decimal("100.00")
        assert Decimal(inbound[0]["actual_value"]) == Decimal("101.00")
        assert Decimal(inbound[0]["difference_amount"]) == Decimal("1.00")
        assert data["status"] == "differences_found"

    def test_未抵扣却按不含税入账_报差异1元不再反选通过(self, client, db):
        _switch_to_general(client)
        product_id, _ = api_create_product(client, H)
        _invoice, order_id = _purchase_with_certified_special(
            client, db, product_id, invoice_date="2026-06-15", quantity=1,
            unit_price="100.00", tax_rate="0.01", deductible=True)
        # 正常：专票已抵扣 → 不含税 100，应相符
        clean = _reconcile(client)
        assert _items_by_category(clean, "inbound_cost") == []
        assert clean["status"] == "passed", clean["summary"]

        _set_deducted(db, order_id, False)
        data = _reconcile(client)
        inbound = _items_by_category(data, "inbound_cost")
        assert len(inbound) == 1, inbound
        assert inbound[0]["status"] == "difference", inbound[0]
        assert Decimal(inbound[0]["expected_value"]) == Decimal("101.00")
        assert Decimal(inbound[0]["actual_value"]) == Decimal("100.00")
        assert Decimal(inbound[0]["difference_amount"]) == Decimal("1.00")
        assert data["status"] == "differences_found"
