"""实际HTTP原单与合成历史快照：未知订单状态不可冒充完成或零。"""
from decimal import Decimal
from uuid import uuid4

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import make_headers, get_account_id
from models import PurchaseOrder, SaleOrder, Inventory, StockMove
from models_finance import AccountMove, AccountMoveLine
from services.pre_commit_checks import collect_violations
from rules.runtime_checks import enforce_pre_commit
from errors import BusinessError, ErrorCode
from enums import OrderStatus
from operation_result import EntityType


@pytest.mark.integration
def test_actual_order_history_unknown_state_is_pending_and_affected_guard_rejects(
        client, db, fresh_tables):
    aid = get_account_id()
    h = make_headers("user", account_id=aid)
    supplier, _ = api_create_supplier(client, h)
    customer, _ = api_create_customer(client, h)
    control_supplier, _ = api_create_supplier(client, h)
    control_customer, _ = api_create_customer(client, h)

    def purchase(product_id, *, suffix, supplier_id):
        response = client.post("/api/purchases/no-invoice", headers=h, json={
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid",
            "purpose": "resale", "items": [{"product_id": product_id,
                                             "quantity": 4, "unit_price": "25.00"}],
            "idempotency_key": f"g40-{suffix}-{uuid4().hex}",
            "evidence": "合成原始购入单据",
        })
        assert response.status_code == 200, response.text
        return response.json()["data"]["purchase_id"]

    p_unknown, _ = api_create_product(client, h)
    p_control, _ = api_create_product(client, h)
    p_pending, _ = api_create_product(client, h)
    p_cancel, _ = api_create_product(client, h)
    buy_id = purchase(p_unknown, suffix="unknown", supplier_id=supplier)
    control_id = purchase(p_control, suffix="complete", supplier_id=control_supplier)
    pending_id = purchase(p_pending, suffix=OrderStatus.PENDING, supplier_id=supplier)
    cancel_id = purchase(p_cancel, suffix="cancel", supplier_id=supplier)
    sale = client.post("/api/sales/no-invoice", headers=h, json={
        "customer_id": customer, "business_date": "2026-06-02",
        "payment_status": "unpaid", "items": [{"product_id": p_unknown, "quantity": 1,
                                              "gross_unit_price": "75.00"}],
        "idempotency_key": f"g40-sale-{uuid4().hex}", "evidence": "合成原销售单据",
    })
    assert sale.status_code == 200, sale.text
    sale_id = sale.json()["data"]["sale_id"]
    other_sale = client.post("/api/sales/no-invoice", headers=h, json={
        "customer_id": control_customer, "business_date": "2026-06-02",
        "payment_status": "unpaid", "items": [{"product_id": p_control, "quantity": 1,
                                              "gross_unit_price": "75.00"}],
        "idempotency_key": f"g40-control-sale-{uuid4().hex}", "evidence": "合成正常销售",
    })
    assert other_sale.status_code == 200, other_sale.text
    cancelled = client.post(f"/api/purchases/{cancel_id}/cancel", headers=h,
                            params={"cash_handling": "reject"})
    assert cancelled.status_code == 200, cancelled.text

    def read(*, current=False):
        response = client.get("/api/accounting/independent-reconciliation", headers=h,
                              params={} if current else {"as_of": "2026-06-30"})
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["read_only"] is True and data["writes"] == []
        return data

    def snapshot():
        db.rollback()
        result = {}
        for model in (PurchaseOrder, SaleOrder, Inventory, StockMove, AccountMove, AccountMoveLine):
            table = model.__table__
            result[table.name] = db.execute(table.select().order_by(*table.primary_key.columns)).all()
        db.rollback()
        return result

    def checked(purchases=(), sales=()):
        return {"account_id": aid, "purchase_orders": list(purchases), "sale_orders": list(sales)}

    db.expire_all()
    purchase_row = db.get(PurchaseOrder, buy_id)
    sale_row = db.get(SaleOrder, sale_id)
    control_row = db.get(PurchaseOrder, control_id)
    pending_row = db.get(PurchaseOrder, pending_id)
    cancelled_row = db.get(PurchaseOrder, cancel_id)
    assert purchase_row.status == sale_row.status == control_row.status == pending_row.status == OrderStatus.COMPLETED
    assert cancelled_row.status == OrderStatus.CANCELLED
    assert db.query(StockMove).filter_by(account_id=aid, source_type=EntityType.PURCHASE_ORDER.value, source_id=buy_id).one().quantity_l1 == Decimal("4")
    assert db.query(StockMove).filter_by(account_id=aid, source_type=EntityType.SALE_ORDER.value, source_id=sale_id).one().quantity_l1 == Decimal("-1")
    before_known = read()
    assert not before_known["sections"]["orders"]["items"], before_known["sections"]["orders"]
    assert "order_status_unverified" in before_known["coverage"]["checked_categories"]
    assert not collect_violations(db, checked([buy_id, control_id, pending_id, cancel_id], [sale_id]), snapshot={})

    # Historical import only: copy actual committed synthetic documents and all related
    # facts. Alter solely order status while preserving the original stock/journal facts.
    # No live row is mutated and no physical guard is removed.
    db.load_history((purchase_row, {"status": None}), (sale_row, {"status": ""}),
                    (pending_row, {"status": OrderStatus.PENDING}))
    db.expire_all()
    assert db.get(PurchaseOrder, buy_id).status is None
    assert db.get(SaleOrder, sale_id).status == ""
    assert db.get(PurchaseOrder, pending_id).status == OrderStatus.PENDING
    before = snapshot()

    findings = collect_violations(db, checked([buy_id, control_id, pending_id, cancel_id], [sale_id]),
                                  snapshot={})
    unknowns = {(v.detail["object_type"], v.detail["object_id"], v.detail["actual"])
                for v in findings if v.detail["category"] == "order_status_unverified"}
    data = read()
    section = data["sections"]["orders"]
    named = {(row["source_document"]["kind"], row["source_document"]["id"]):row
             for row in section["items"] if row["category"] == "order_status_unverified"}
    # 同时核对真实HTTP与正式预检输出，任一侧遗漏都不得隐藏。
    assert (unknowns, set(named)) == (
        {(EntityType.PURCHASE_ORDER.value, buy_id, None), (EntityType.SALE_ORDER.value, sale_id, "")},
        {(EntityType.PURCHASE_ORDER.value, buy_id), (EntityType.SALE_ORDER.value, sale_id)},
    ), {"pre_commit": [v.detail for v in findings], "http_items": section["items"],
        "http_skips": section["coverage"]["skipped"]}
    assert "order_status_unverified" in data["coverage"]["checked_categories"]
    # 正式检查入口真正拒绝受其影响的提交范围，不能仅靠报告提示。
    with pytest.raises(BusinessError) as blocked:
        enforce_pre_commit(db, checked([buy_id], [sale_id]), snapshot={})
    assert blocked.value.code == ErrorCode.RULE_VIOLATION
    assert any(v.detail["category"] == "order_quantity" and v.detail["object_id"] == pending_id for v in findings)
    assert not [v for v in findings if v.detail["object_id"] in (control_id, cancel_id)
                and v.detail["object_type"] == EntityType.PURCHASE_ORDER.value]
    assert not collect_violations(db, checked([control_id, cancel_id]), snapshot={})

    assert all(row["status"] == "pending_review" and row["expected_value"] is None
               and row["difference_amount"] is None for row in named.values())
    # 同账明确的pending错误仍核，已完成/取消的已证账务不被新待核全局盖掉。
    assert any(row["category"] == "purchase_quantity" and row["source_document"]["id"] == pending_id
               for row in section["items"])
    assert not [row for row in section["items"] if row["source_document"]["kind"] == EntityType.PURCHASE_ORDER.value
                and row["source_document"]["id"] in (control_id, cancel_id)]
    inventory = data["sections"]["inventory_cost"]["items"]
    funds = data["sections"]["funds_counterparties"]["items"]

    def pending(rows, category, kind, entity_id=None, actual=None):
        matching = [row for row in rows if row["category"] == category
                    and row["source_document"]["kind"] == kind
                    and (entity_id is None or row["source_document"]["id"] == entity_id)]
        assert len(matching) == 1, matching
        row = matching[0]
        assert row["status"] == "pending_review" and row["expected_value"] is None, row
        assert row["difference_amount"] is None, row
        if actual is not None:
            assert Decimal(row["actual_value"]) == Decimal(actual), row

    pending(inventory, "inventory_cache_value", EntityType.PRODUCT.value, p_unknown)
    assert next(row for row in inventory if row["category"] == "inventory_cache_value"
                and row["source_document"]["id"] == p_unknown)["actual_value"] is None
    current_inventory = read(current=True)["sections"]["inventory_cost"]["items"]
    pending(current_inventory, "inventory_cache_value", EntityType.PRODUCT.value, p_unknown, "75")
    pending(inventory, "inventory_gl_value", "ledger", actual="250")
    pending(funds, "gl_receivable_balance", "ledger", actual="150")
    pending(funds, "gl_payable_balance", "ledger", actual="300")
    pending(funds, "receivable_by_customer", EntityType.CUSTOMER.value, customer, "75")
    pending(funds, "payable_by_supplier", EntityType.SUPPLIER.value, supplier, "200")
    # Known, independent customer and supplier on unrelated orders can still be matched.
    evidence = data["object_results"]
    for category, kind, identity, actual in [
        ("receivable_by_customer", EntityType.CUSTOMER.value, control_customer, "75"),
        ("payable_by_supplier", EntityType.SUPPLIER.value, control_supplier, "100"),
    ]:
        row = next(row for row in evidence if row["category"] == category
                   and row["source_kind"] == kind and row["source_id"] == identity)
        assert row["outcome"] == "matched", row
        assert Decimal(row["expected"]) == Decimal(row["actual"]) == Decimal(actual)
    assert not [row for row in inventory if row["category"] == "inventory_cache_value"
                and row["source_document"]["id"] == p_control]
    assert snapshot() == before


@pytest.mark.integration
def test_order_activity_does_not_invent_status():
    from domain.order_activity import order_activity
    assert order_activity(OrderStatus.COMPLETED) is True
    for state in (OrderStatus.PENDING, OrderStatus.CANCELLED, OrderStatus.SUSPENDED):
        assert order_activity(state) is False
    for state in (None, "", "not_recorded", "COMPLETED"):
        assert order_activity(state) is None
