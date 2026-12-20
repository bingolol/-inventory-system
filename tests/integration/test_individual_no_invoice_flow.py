"""小规模纳税人个体户：无票采购（有收据）+ 无票销售 + 有票销售 全链路验收

场景（虚构，金额单位元）：
  1. 无票采购 10 件 × 100（含收据说明）  → 库存 10 件 / 1,000.00，应付 1,000.00
  2. 有票采购 10 件 × 200（普票 1%）      → 库存 20 件 / 3,020.00（价税合计入成本）
  3. 无票销售 5 件 × 226（含税）          → 收入 1,118.81，销项 11.19，成本 505.00
  4. 有票销售 4 件 × 303（含税，1% 普票） → 收入 1,200.00，销项 12.00，成本 604.00

断言口径：
  - 库存数量与金额取 Inventory 缓存，并与 StockMove 流水合计互校；
  - 收入/成本取利润表（总账口径），毛利与净利由总账科目算出；
  - 增值税申报口径的销售额与销项税必须同时覆盖发票与无票销售；
  - 同一幂等键重复提交不新增订单、库存或凭证。
"""
import uuid
from decimal import Decimal


from services.report_statements import read_income_statement
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import SaleOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _no_invoice_purchase(client, supplier_id, product_id, quantity, price, evidence):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": price}],
        "idempotency_key": _key("buy"),
        "evidence": evidence,
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _invoice_purchase(client, product_id, quantity, unit_price, tax_rate, amount_with_tax, tax_amount):
    invoice_no = f"PO-{uuid.uuid4().hex[:10].upper()}"
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": amount_with_tax,
        "tax_amount": tax_amount,
        "tax_rate": tax_rate,
        "counterparty_name": "虚构有票供应商",
        "seller_name": "虚构有票供应商",
        "buyer_name": "本账本",
        "issue_date": "2026-06-02",
        "business_date": "2026-06-02",
        "purchase_order_action": "auto_create",
        "purpose": "resale",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": tax_rate}],
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _invoice_sale(client, product_id, customer_name, quantity, unit_price, tax_rate,
                  amount_with_tax, tax_amount):
    invoice_no = f"SO-{uuid.uuid4().hex[:10]}"
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": amount_with_tax,
        "tax_amount": tax_amount,
        "tax_rate": tax_rate,
        "counterparty_name": customer_name,
        "seller_name": "本账本",
        "buyer_name": customer_name,
        "issue_date": "2026-06-20",
        "business_date": "2026-06-20",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": tax_rate}],
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _no_invoice_sale(client, product_id, quantity, gross_price, customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": "2026-06-10",
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "gross_unit_price": gross_price}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据 2026-06-10",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    sale = resp.json()["data"]
    assert sale["payment_status"] == "unpaid"
    bank = client.post("/api/bank-accounts", json={
        "bank_name": "虚构公司微信", "account_number": "00000000000610", "balance": 0,
    }, headers=_h())
    assert bank.status_code == 200, bank.text
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale["sale_id"], "amount": sale["total_price"],
        "receipt_date": "2026-06-10", "receipt_method": "company",
        "bank_account_id": bank.json()["id"], "description": "微信收款截图 2026-06-10",
    }, headers=_h())
    assert receipt.status_code == 200, receipt.text
    return sale


def _inventory_row(client, product_id):
    resp = client.get("/api/inventory", params={"page": 1, "page_size": 500}, headers=_h())
    assert resp.status_code == 200, resp.text
    return next(item for item in resp.json()["items"] if item["product_id"] == product_id)


def _move_totals(db, product_id):
    """(数量合计, 带方向的价值合计)。

    StockMove.total_cost_l2 恒为绝对值，方向由 quantity_l1 的符号表达，
    所以净价值必须按符号还原，不能直接求和。
    """
    rows = db.query(StockMove).filter(StockMove.product_id == product_id).all()
    quantity = sum(row.quantity_l1 for row in rows)
    value = sum((Decimal(str(row.total_cost_l2)) * (1 if row.quantity_l1 > 0 else -1)
                 for row in rows), Decimal("0"))
    return quantity, value


def _voucher(db, source_type, source_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,  # noqa: E712
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"{source_type}#{source_id} 未生成凭证"
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {code: (Decimal(str(d or 0)), Decimal(str(c or 0))) for code, d, c in rows}


class TestIndividualBusinessMixedScenario:
    def test_purchase_sales_profit_and_inventory(self, client, db):
        supplier_id, _ = api_create_supplier(client, _h())
        customer_id, _ = api_create_customer(client, _h())
        product_id, _ = api_create_product(client, _h())

        # ── 1. 无票采购 10 × 100（有收据） ──
        _no_invoice_purchase(client, supplier_id, product_id, 10, "100.00",
                             "手写收据 2026-06-01，供货人签字")
        db.expire_all()
        row = _inventory_row(client, product_id)
        assert row["quantity"] == 10
        assert Decimal(str(row["total_value"])) == Decimal("1000.00")
        assert _move_totals(db, product_id) == (10, Decimal("1000.00"))

        # ── 2. 有票采购 10 × 200 + 1% 普票（小规模不可抵扣，价税合计入成本） ──
        _invoice_purchase(client, product_id, 10, "200.00", "0.01",
                          amount_with_tax="2020.00", tax_amount="20.00")
        db.expire_all()
        row = _inventory_row(client, product_id)
        assert row["quantity"] == 20
        # 移动加权：(1000 + 2020) / 20 = 151.00
        assert Decimal(str(row["average_cost"])) == Decimal("151.000000")
        assert Decimal(str(row["total_value"])) == Decimal("3020.00")
        assert _move_totals(db, product_id) == (20, Decimal("3020.00"))

        # ── 3. 无票销售 5 × 226 含税（1% 减按 → 不含税 1118.81，销项 11.19） ──
        no_invoice_sale = _no_invoice_sale(client, product_id, 5, "226.00", customer_id)
        db.expire_all()
        order = db.query(SaleOrder).filter(
            SaleOrder.id == no_invoice_sale["sale_id"]).one()
        assert order.payment_status == "paid"
        assert order.total_price_l1 == Decimal("1130.00")
        assert order.tax_amount_l1 == Decimal("11.19")
        assert order.source_type == "no_invoice"
        assert order.evidence and "收据" in order.evidence

        # ── 4. 有票销售 4 × 303 含税（1% 普票 → 不含税 1200.00，销项 12.00） ──
        _invoice_sale(client, product_id, "虚构有票客户", 4, "300.00", "0.01",
                      amount_with_tax="1212.00", tax_amount="12.00")
        db.expire_all()

        # ── 库存：20 - 5 - 4 = 11；3020 - 755 - 604 = 1661 ──
        row = _inventory_row(client, product_id)
        assert row["quantity"] == 11
        assert Decimal(str(row["total_value"])) == Decimal("1661.00")
        quantity, net_value = _move_totals(db, product_id)
        assert quantity == 11
        assert net_value == Decimal("1661.00"), "流水净价值必须与库存缓存一致"

        # ── 利润表：收入 2318.81，成本 = 5×151 + 4×151 = 1359.00，毛利 959.81 ──
        # 成本按出库时锁定的移动加权 151.00/件，与 StockMove 流水同源。
        statement = read_income_statement(
            db, get_account_id(), "2026-06-01", "2026-06-30")
        assert Decimal(str(statement["revenue"])) == Decimal("2318.81")
        assert Decimal(str(statement["cost_of_goods_sold"])) == Decimal("1359.00")
        assert Decimal(str(statement["gross_profit"])) == Decimal("959.81")
        assert Decimal(str(statement["net_profit"])) == Decimal("959.81")

        # ── 凭证：无票销售 借 1122 / 贷 6001 + 222103 / 借 6401 贷 1405 ──
        amounts = _voucher(db, "sale_order", no_invoice_sale["sale_id"])
        assert amounts["1122"] == (Decimal("1130.00"), Decimal("0.00"))
        assert amounts["6001"] == (Decimal("0.00"), Decimal("1118.81"))
        assert amounts["222103"] == (Decimal("0.00"), Decimal("11.19"))
        assert amounts["6401"] == (Decimal("755.00"), Decimal("0.00"))
        assert amounts["1405"] == (Decimal("0.00"), Decimal("755.00"))

        # ── 增值税申报口径：发票销售额 + 未开票销售额 ──
        from commands.tax_declaration_commands import compute_vat_declaration_facts
        from services.vat_periods import resolve_vat_period
        account_id = get_account_id()
        period = "2026-Q2"
        facts = compute_vat_declaration_facts(
            db, account_id, period, resolve_vat_period(db, account_id, period))
        assert facts["agg"]["uninvoiced_revenue"] == Decimal("1118.81")
        assert facts["vat_result"].total_revenue_l1 == Decimal("2318.81")
        assert facts["agg"]["output_tax_l1"] == Decimal("23.19")
        assert facts["vat_result"].is_at_or_above_threshold is False
        assert facts["vat_result"].tax_payable == Decimal("0.00")

    def test_repeat_submission_does_not_duplicate(self, client, db):
        supplier_id, _ = api_create_supplier(client, _h())
        product_id, _ = api_create_product(client, _h())
        _no_invoice_purchase(client, supplier_id, product_id, 3, "50.00", "收据")
        db.expire_all()

        key = _key("dup")
        payload = {
            "business_date": "2026-06-10",
            "payment_status": "unpaid",
            "items": [{"product_id": product_id, "quantity": 1,
                       "gross_unit_price": "101.00"}],
            "idempotency_key": key,
        }
        first = client.post("/api/sales/no-invoice", json=payload, headers=_h())
        second = client.post("/api/sales/no-invoice", json=payload, headers=_h())
        assert first.status_code == second.status_code == 200
        assert first.json()["data"]["sale_id"] == second.json()["data"]["sale_id"]
        assert second.json()["data"]["idempotent_replay"] is True

        db.expire_all()
        assert db.query(SaleOrder).filter(
            SaleOrder.idempotency_key == key).count() == 1
        assert _inventory_row(client, product_id)["quantity"] == 2
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == first.json()["data"]["sale_id"],
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert len(moves) == 1
