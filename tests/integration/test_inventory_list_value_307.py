"""#307 库存列表价值与采购已开票显示回归。

库存价值取 Inventory 缓存（成本引擎维护），不是 quantity × 主数据进价；
发票驱动的采购单在列表和详情都应显示 has_invoice=True。
"""
from decimal import Decimal
from uuid import uuid4

from factories import api_create_product
from helpers import get_account_id, make_headers


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _invoice_no(prefix):
    return f"{prefix}-{uuid4().hex[:10]}"


class TestInventoryListValueAndPurchaseInvoice:
    def test_inventory_list_returns_cache_value_and_purchase_has_invoice(self, client):
        headers = _headers()
        product_id, _ = api_create_product(client, headers)

        purchase = client.post("/api/invoices/quick", json={
            "is_red_invoice": False,
            "invoice_no": _invoice_no("INV-LIST-IN"),
            "direction": "in",
            "invoice_type": "ordinary",
            "amount_with_tax": "1010.00",
            "tax_rate": "0.01",
            "tax_amount": "10.00",
            "counterparty_name": "列表价值供应商",
            "seller_name": "列表价值供应商",
            "buyer_name": "本账本",
            "issue_date": "2026-06-01",
            "business_date": "2026-06-01",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{
                "product_id": product_id,
                "quantity": 10,
                "unit_price": "100.00",
                "tax_rate": "0.01",
                "tax_amount": "10.00",
            }],
        }, headers=headers)
        assert purchase.status_code == 200, purchase.text
        purchase_id = purchase.json()["data"]["related_order_id"]

        inventory = client.get("/api/inventory?page=1&page_size=50", headers=headers)
        assert inventory.status_code == 200, inventory.text
        row = next(item for item in inventory.json()["items"] if item["product_id"] == product_id)
        assert Decimal(str(row["average_cost"])) == Decimal("101.000000")
        assert Decimal(str(row["total_value"])) == Decimal("1010.00")

        purchase_list = client.get("/api/purchases?page=1&page_size=50", headers=headers)
        assert purchase_list.status_code == 200, purchase_list.text
        listed = next(item for item in purchase_list.json()["items"] if item["id"] == purchase_id)
        assert listed["has_invoice"] is True

        purchase_detail = client.get(f"/api/purchases/{purchase_id}", headers=headers)
        assert purchase_detail.status_code == 200, purchase_detail.text
        assert purchase_detail.json()["has_invoice"] is True

        sale = client.post("/api/invoices/quick", json={
            "is_red_invoice": False,
            "invoice_no": _invoice_no("INV-LIST-OUT"),
            "direction": "out",
            "invoice_type": "ordinary",
            "amount_with_tax": "1010.00",
            "tax_rate": "0.01",
            "tax_amount": "10.00",
            "counterparty_name": "列表价值客户",
            "seller_name": "本账本",
            "buyer_name": "列表价值客户",
            "issue_date": "2026-06-02",
            "business_date": "2026-06-02",
            "sale_order_action": "auto_create",
            "items": [{
                "product_id": product_id,
                "quantity": 5,
                "unit_price": "200.00",
                "tax_rate": "0.01",
                "tax_amount": "10.00",
            }],
        }, headers=headers)
        assert sale.status_code == 200, sale.text

        inventory = client.get("/api/inventory?page=1&page_size=50", headers=headers)
        row = next(item for item in inventory.json()["items"] if item["product_id"] == product_id)
        assert row["quantity"] == 5
        assert Decimal(str(row["average_cost"])) == Decimal("101.000000")
        assert Decimal(str(row["total_value"])) == Decimal("505.00")
