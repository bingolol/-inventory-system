"""P1 会计恒等式：真实业务入口完成后，资产 = 负债 + 权益。"""
from decimal import Decimal

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from tests.integration.test_ledger_identity import _physical_snapshot

ACCT_ID = 1
HEADERS = {"X-Account-ID": str(ACCT_ID)}
TODAY = "2026-06-24"


@pytest.fixture(autouse=True)
def _independent_accounting_case(fresh_tables):
    """各场景独立，HTTP 使用集成 fixture 的正式授权与物理观察会话。"""
    yield


def _opening(client):
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False, "date": "2026-06-01",
        "bank_balance": 50000, "paid_in_capital": 50000,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text


def _product(client, name, sku, purchase_price, sale_price):
    identifier, _ = api_create_product(
        client, HEADERS, name=name, sku=sku, purchase_price=purchase_price,
        sale_price=sale_price, track_inventory=True,
    )
    return identifier


def _purchase_payload(product, supplier, number, quantity, unit_price, total):
    # 合成零税额票面，而不是把所有小规模纳税人的税率设为零。
    return {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": number, "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": total, "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "测试供应商", "seller_name": "测试供应商",
        "buyer_name": "本公司", "partner_id": supplier, "issue_date": TODAY,
        "business_date": TODAY, "purchase_order_action": "auto_create",
        "payment_method": "company", "purpose": "resale",
        "items": [{"product_id": product, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0"}],
    }


def _sale_payload(product, customer, number, quantity, unit_price, total):
    return {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": number, "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": total, "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": "测试客户", "seller_name": "本公司",
        "buyer_name": "测试客户", "partner_id": customer, "issue_date": TODAY,
        "business_date": TODAY, "sale_order_action": "auto_create",
        "items": [{"product_id": product, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0"}],
    }


def _post_invoice(client, payload, *, order_kind, order_path, partner_field):
    response = client.post("/api/invoices/quick", json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["success"] is True and result["entity_type"] == "invoice"
    assert result["entity_id"] == result["data"]["id"]
    assert result["data"]["related_order_type"] == order_kind
    identifier = result["data"]["related_order_id"]
    assert isinstance(identifier, int) and identifier > 0
    order_response = client.get(f"/api/{order_path}/{identifier}", headers=HEADERS)
    assert order_response.status_code == 200, order_response.text
    order = order_response.json()
    assert order["id"] == identifier and order["has_invoice"] is True
    assert order["status"] == "completed" and order["source_type"] == "invoice"
    assert order[partner_field] == payload["partner_id"]
    assert Decimal(str(order["total_price"])) == Decimal(payload["amount_with_tax"])


def _reject_missing_fact(client, db, payload, field, expected_message, **replacement):
    # 往来方/用途是真实业务事实；不能通过缺省值入账。保留拒绝审计，业务整库零写。
    incomplete = dict(payload)
    del incomplete[field]
    incomplete.update(replacement)
    db.rollback()
    excluded = ("operation_logs", "auth_audit_logs", "user_tokens")
    before = _physical_snapshot(db.get_bind(), omit=excluded)
    response = client.post("/api/invoices/quick", json=incomplete, headers=HEADERS)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR" and expected_message in error["message"]
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=excluded) == before


def _expense(client, amount):
    response = client.post("/api/expenses", json={
        "functional_category": "管理费用", "payment_status": "unpaid",
        "expense_date": TODAY, "category": "办公用品", "amount": amount,
        "payment_method": "company",
    }, headers=HEADERS)
    assert response.status_code == 200, response.text


class TestAccountingEquation:
    """记账后按独立预期金额验收，不接受未写入业务时的空平衡。"""

    def _bs(self, client, *, assets, liabilities, equity, inventory, receivables):
        response = client.get(f"/api/financial-reports/balance-sheet?date={TODAY}", headers=HEADERS)
        assert response.status_code == 200, response.text
        bs = response.json()
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]
        assert Decimal(str(bs["total_assets"])) == Decimal(assets)
        assert Decimal(str(bs["total_liabilities"])) == Decimal(liabilities)
        assert Decimal(str(bs["total_equity"])) == Decimal(equity)
        assert Decimal(str(bs["total_assets"])) == Decimal(str(bs["total_liabilities"])) + Decimal(str(bs["total_equity"]))
        assert Decimal(str(bs["inventory"])) == Decimal(inventory)
        assert Decimal(str(bs["accounts_receivable"])) == Decimal(receivables)
        return bs

    def test_opening_balance_balanced(self, client):
        """期初：银行存款 50000 = 实收资本 50000。"""
        _opening(client)
        bs = self._bs(client, assets=50000, liabilities=0, equity=50000, inventory=0, receivables=0)
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]

    def test_purchase_keeps_balanced(self, client, db):
        """采购入库后仍平衡：库存↑100 + 应付↑100。"""
        _opening(client)
        pid = _product(client, "测试商品", "ACCT-001", 10, 20)
        supplier, _ = api_create_supplier(client, HEADERS, name="测试供应商")
        payload = _purchase_payload(pid, supplier, f"INV-IN-PUR-{pid}", 10, "10.00", "100.00")
        _reject_missing_fact(client, db, payload, "purpose", "自动采购须明确实际采购用途")
        # Without an explicit ID, the current backend resolves only a unique
        # exact same-ledger name. An unregistered or ambiguous name is not fact.
        _reject_missing_fact(client, db, payload, "partner_id", "真实往来方",
                             counterparty_name="未建档合成供应商", seller_name="未建档合成供应商")
        duplicate, _ = api_create_supplier(client, HEADERS, name="测试供应商")
        assert duplicate != supplier
        _reject_missing_fact(client, db, payload, "partner_id", "真实往来方")
        _post_invoice(client, payload, order_kind="purchase_order", order_path="purchases",
                      partner_field="supplier_id")
        bs = self._bs(client, assets=50100, liabilities=100, equity=50000, inventory=100, receivables=0)
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]

    def test_sale_keeps_balanced(self, client, db):
        """真实采购200后销售100，出库成本50，余额仍平衡。"""
        _opening(client)
        pid = _product(client, "测试商品", "ACCT-002", 10, 20)
        supplier, _ = api_create_supplier(client, HEADERS, name="测试供应商")
        customer, _ = api_create_customer(client, HEADERS, name="测试客户")
        _post_invoice(client, _purchase_payload(pid, supplier, f"INV-IN-SALE-{pid}", 20, "10.00", "200.00"),
                      order_kind="purchase_order", order_path="purchases", partner_field="supplier_id")
        self._bs(client, assets=50200, liabilities=200, equity=50000, inventory=200, receivables=0)
        payload = _sale_payload(pid, customer, f"INV-OUT-SALE-{pid}", 5, "20.00", "100.00")
        _reject_missing_fact(client, db, payload, "partner_id", "真实往来方",
                             counterparty_name="未建档合成客户", buyer_name="未建档合成客户")
        duplicate, _ = api_create_customer(client, HEADERS, name="测试客户")
        assert duplicate != customer
        _reject_missing_fact(client, db, payload, "partner_id", "真实往来方")
        _post_invoice(client, payload, order_kind="sale_order", order_path="sales", partner_field="customer_id")
        bs = self._bs(client, assets=50250, liabilities=200, equity=50050, inventory=150, receivables=100)
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]

    def test_expense_keeps_balanced(self, client):
        """未付费用500：其他应付↑、权益↓，资产不虚增。"""
        _opening(client)
        _expense(client, 500)
        bs = self._bs(client, assets=50000, liabilities=500, equity=49500, inventory=0, receivables=0)
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]

    def test_multi_transaction_balanced(self, client):
        """每笔均真正成功：采购100+250，销售60成本30，未付费用200。"""
        _opening(client)
        pid1 = _product(client, "商品A", "A-001", 10, 20)
        pid2 = _product(client, "商品B", "B-001", 50, 100)
        supplier, _ = api_create_supplier(client, HEADERS, name="测试供应商")
        customer, _ = api_create_customer(client, HEADERS, name="测试客户")
        _post_invoice(client, _purchase_payload(pid1, supplier, f"INV-IN-MULTI1-{pid1}", 10, "10.00", "100.00"),
                      order_kind="purchase_order", order_path="purchases", partner_field="supplier_id")
        _post_invoice(client, _purchase_payload(pid2, supplier, f"INV-IN-MULTI2-{pid2}", 5, "50.00", "250.00"),
                      order_kind="purchase_order", order_path="purchases", partner_field="supplier_id")
        self._bs(client, assets=50350, liabilities=350, equity=50000, inventory=350, receivables=0)
        _post_invoice(client, _sale_payload(pid1, customer, f"INV-OUT-MULTI-{pid1}", 3, "20.00", "60.00"),
                      order_kind="sale_order", order_path="sales", partner_field="customer_id")
        self._bs(client, assets=50380, liabilities=350, equity=50030, inventory=320, receivables=60)
        _expense(client, 200)
        bs = self._bs(client, assets=50380, liabilities=550, equity=49830, inventory=320, receivables=60)
        assert bs["total_assets"] == bs["total_liabilities_and_equity"]
