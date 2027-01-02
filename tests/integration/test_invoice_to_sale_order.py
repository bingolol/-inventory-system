"""实际发票入口：自动建销/采购、双向真实来源、关联原单及拒绝零写。"""
import uuid
from copy import deepcopy
from decimal import Decimal

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, PurchaseOrder, SaleOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_red_invoice_lines import _business_rows
from tests.integration.test_sale_items_edit import _seed_stock


pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolated_scenarios(fresh_tables):
    """Each independent scenario starts in a fresh authenticated synthetic book."""
    yield


def _h(account_id=None):
    return make_headers(operator="user", account_id=account_id if account_id is not None else get_account_id())


def _next_inv_no():
    return f"INV-OUT-{uuid.uuid4().hex[:12].upper()}"


def _base_out_invoice_payload(client):
    """真实库存购入和客商创建；保留原票10×100、3%与1030的已知票面事实。"""
    pid = _seed_stock(client, quantity=100, unit_price="50.00")
    buyer, _ = api_create_customer(client, _h(), name="测试买方公司")
    return {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": _next_inv_no(),
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "1030.00", "tax_rate": "0.03", "tax_amount": "30.00",
        "counterparty_name": "测试买方公司", "seller_name": "本公司", "buyer_name": "测试买方公司",
        "partner_id": buyer, "issue_date": "2026-06-15", "business_date": "2026-06-15",
        "items": [{
            "product_id": pid, "quantity": 10, "unit_price": "100.00",
            "tax_rate": "0.03", "tax_amount": "30.00", "amount_with_tax": "1030.00",
        }],
        "sale_order_action": "auto_create",
    }


def _post(client, payload, *, account_id=None):
    return client.post("/api/invoices/quick", json=payload, headers=_h(account_id))


def _invoice(db, aid, payload):
    db.expire_all()
    return db.query(Invoice).filter_by(account_id=aid, invoice_no=payload["invoice_no"]).one()


def _sale_order(db, aid, invoice, payload):
    assert invoice.related_order_type == "sale_order" and invoice.related_order_id is not None
    order = db.query(SaleOrder).filter_by(account_id=aid, id=invoice.related_order_id).one()
    assert order.source_invoice_id == invoice.id
    assert order.auto_generated_from == invoice.invoice_no
    assert order.customer_id == payload["partner_id"]
    assert order.has_invoice_l1 is True
    return order


def _posted_voucher(db, aid, kind, source_id):
    move = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, aid),
        source_type=kind, source_id=source_id, state="posted", is_reversal=False).one()
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    assert all(account.ledger_id == move.ledger_id for _, account in lines)
    result = {account.code: (line.debit_l2, line.credit_l2) for line, account in lines}
    assert sum(line.debit_l2 for line, _ in lines) == sum(line.credit_l2 for line, _ in lines)
    return result


def _except_new_invoice_evidence(db):
    """关联只追加发票原件/行及真实审计；任何其他实际物理表保持原样。"""
    return tuple((name, rows) for name, rows in _business_rows(db)
                 if name not in {"invoices", "invoice_items", "audit_logs"})


class TestInvoiceAutoGenerateSaleOrder:

    def test_out_invoice_creates_sale_order(self, client, db):
        """Behavior 1: 销项发票带真实明细 → 自动生成且双向关联唯一原单。"""
        aid = get_account_id()
        payload = _base_out_invoice_payload(client)
        assert db.query(SaleOrder).filter_by(account_id=aid).count() == 0
        response = _post(client, payload)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["related_order_type"] == "sale_order"
        assert data["related_order_id"] is not None
        invoice = _invoice(db, aid, payload)
        assert invoice.related_order_id == data["related_order_id"]
        order = _sale_order(db, aid, invoice, payload)
        assert db.query(SaleOrder).filter_by(account_id=aid).count() == 1
        assert db.query(Invoice).filter_by(account_id=aid).count() == 1
        assert order.sale_date_l1.date().isoformat() == payload["business_date"]

    def test_out_invoice_sale_order_amounts_match(self, client, db):
        """Behavior 2/3: 原1030含税、30税额与真实过账凭证逐项一致。"""
        aid = get_account_id()
        payload = _base_out_invoice_payload(client)
        response = _post(client, payload)
        assert response.status_code == 200, response.text
        invoice = _invoice(db, aid, payload)
        order = _sale_order(db, aid, invoice, payload)
        assert Decimal(str(invoice.amount_with_tax_l1)) == Decimal("1030.00")
        assert Decimal(str(invoice.amount_without_tax_l1)) == Decimal("1000.00")
        assert Decimal(str(invoice.tax_amount_l1)) == Decimal("30.00")
        assert Decimal(str(order.total_price_l1)) == Decimal("1030.00")
        assert Decimal(str(order.tax_amount_l1)) == Decimal("30.00")
        assert _posted_voucher(db, aid, "sale_order", order.id) == {
            "1122": (Decimal("1030"), Decimal(0)),
            "6001": (Decimal(0), Decimal("1000")),
            "222103": (Decimal(0), Decimal("30")),
            "6401": (Decimal("500"), Decimal(0)),
            "1405": (Decimal(0), Decimal("500")),
        }

    def test_out_invoice_items_synced_to_sale_order(self, client, db):
        """Behavior 4: 确切商品及数量同步，实际出库一次且保留成本。"""
        aid = get_account_id()
        payload = _base_out_invoice_payload(client)
        response = _post(client, payload)
        assert response.status_code == 200, response.text
        invoice = _invoice(db, aid, payload)
        order = _sale_order(db, aid, invoice, payload)
        pid = payload["items"][0]["product_id"]
        assert len(order.items) == len(invoice.items) == 1
        item = order.items[0]
        assert item.product_id == pid and item.quantity_l1 == 10
        assert (item.unit_price_l1, item.tax_rate_l1, item.total_price_l1, item.unit_cost_l2) == (
            Decimal("100"), Decimal("0.03"), Decimal("1000"), Decimal("50"))
        line = invoice.items[0]
        assert line.product_id == pid and line.quantity_l1 == 10
        assert (line.tax_amount_l1, line.amount_with_tax_l1) == (Decimal("30"), Decimal("1030"))
        stock = db.query(Inventory).filter_by(account_id=aid, product_id=pid).one()
        movement = db.query(StockMove).filter_by(account_id=aid, product_id=pid,
            source_type="sale_order", source_id=order.id).one()
        assert (stock.quantity_l4, stock.total_value_l4) == (90, Decimal("4500"))
        assert (movement.quantity_l1, movement.total_cost_l2) == (-10, Decimal("500"))

    @pytest.mark.parametrize(
        "missing_field", ["items", "seller_name", "buyer_name", "sale_order_action"],
        ids=["items", "seller_name", "buyer_name", "sale_order_action"],
    )
    def test_out_invoice_missing_required_field_rejected(self, client, db, missing_field):
        """缺任一必填键精确422/原错误说明，且真实物理业务零写。"""
        payload = _base_out_invoice_payload(client)
        del payload[missing_field]
        before = _business_rows(db)
        response = _post(client, payload)
        assert response.status_code == 422, f"缺{missing_field}应返回422, 实际{response.status_code}: {response.text}"
        error = response.json()["error"]
        if missing_field == "sale_order_action":
            assert error["code"] == "INVOICE_ORDER_ACTION_REQUIRED", error
            assert "link_existing" in error["message"], error
        else:
            assert error["code"] == "VALIDATION_ERROR", error
            assert missing_field in str(error["data"]), error
        assert _business_rows(db) == before

    def test_in_invoice_no_sale_order(self, client, db):
        """Behavior 6: 进项实际采购、同账供应商及用途，不能产生销售单。"""
        aid = get_account_id()
        pid, _ = api_create_product(client, _h(), track_inventory=True)
        supplier, _ = api_create_supplier(client, _h(), name="测试供应商")
        payload = {
            "certification_status": "n_a", "is_red_invoice": False,
            "invoice_no": _next_inv_no().replace("OUT", "IN"),
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "1030.00", "tax_rate": "0.03", "tax_amount": "30.00",
            "counterparty_name": "测试供应商", "seller_name": "测试供应商", "buyer_name": "本公司",
            "partner_id": supplier, "issue_date": "2026-06-15", "business_date": "2026-06-15",
            "items": [{"product_id": pid, "quantity": 10, "unit_price": "100.00",
                       "tax_rate": "0.03", "tax_amount": "30.00", "amount_with_tax": "1030.00"}],
            "purchase_order_action": "auto_create", "payment_method": "company", "purpose": "resale",
        }
        response = _post(client, payload)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["related_order_type"] == "purchase_order"
        assert data["related_order_id"] is not None
        invoice = _invoice(db, aid, payload)
        order = db.query(PurchaseOrder).filter_by(account_id=aid, id=data["related_order_id"]).one()
        assert invoice.related_order_id == order.id and invoice.related_order_type == "purchase_order"
        assert order.source_invoice_id == invoice.id and order.supplier_id == supplier
        assert order.total_price_l1 == Decimal("1030") and order.tax_amount_l1 == Decimal("30")
        assert db.query(SaleOrder).filter_by(account_id=aid).count() == 0
        assert db.query(PurchaseOrder).filter_by(account_id=aid).count() == 1
        stock = db.query(Inventory).filter_by(account_id=aid, product_id=pid).one()
        assert (stock.quantity_l4, stock.total_value_l4) == (10, Decimal("1030"))
        assert _posted_voucher(db, aid, "purchase_order", order.id) == {
            "1405": (Decimal("1030"), Decimal(0)), "2202": (Decimal(0), Decimal("1030")),
        }

    def test_out_invoice_link_existing_no_new_sale_order(self, client, db):
        """Behavior 7: 足额原蓝票不接受重复超额票，原单/凭证/库存/原票全部不变。"""
        aid = get_account_id()
        first_payload = _base_out_invoice_payload(client)
        first = _post(client, first_payload)
        assert first.status_code == 200, first.text
        first_invoice = _invoice(db, aid, first_payload)
        original_invoice_id = first_invoice.id
        original_order = _sale_order(db, aid, first_invoice, first_payload)
        existing_sale_id = original_order.id
        assert existing_sale_id is not None
        # A second full-value blue invoice with a different number would
        # duplicate VAT source evidence even if no second order is posted.
        payload = deepcopy(first_payload)
        payload.update(invoice_no=_next_inv_no(), sale_order_action="link_existing",
                       related_order_id=existing_sale_id, related_order_type="sale_order")
        before = _business_rows(db)
        response = _post(client, payload)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert "累计蓝票价税合计" in response.json()["error"]["data"]["details"]
        assert _business_rows(db) == before
        original = db.query(SaleOrder).filter_by(account_id=aid, id=existing_sale_id).one()
        assert original.source_invoice_id == original_invoice_id
        assert original.total_price_l1 == Decimal("1030")
        assert db.query(SaleOrder).filter_by(account_id=aid).count() == 1
        assert db.query(Invoice).filter_by(account_id=aid, related_order_type="sale_order",
                                         related_order_id=existing_sale_id).count() == 1

    def test_out_invoice_link_existing_missing_related_order_id_rejected(self, client, db):
        """Behavior 9: 明确link_existing但缺原单ID，禁止入账且零写。"""
        payload = _base_out_invoice_payload(client)
        payload["sale_order_action"] = "link_existing"
        before = _business_rows(db)
        response = _post(client, payload)
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "related_order_id" in error["data"]["details"], error
        assert _business_rows(db) == before

    def test_link_actual_no_invoice_sale_preserves_original_and_rejects_wrong_buyers(self, client, db):
        """真正无票原单补票的正控、错客户与跨账原单拒绝，不能新建业务。"""
        aid = get_account_id()
        original_payload = _base_out_invoice_payload(client)
        pid = original_payload["items"][0]["product_id"]
        customer_id = original_payload["partner_id"]
        order_response = client.post("/api/sales/no-invoice", headers=_h(), json={
            "customer_id": customer_id, "business_date": "2026-06-15", "payment_status": "unpaid",
            "items": [{"product_id": pid, "quantity": 10, "gross_unit_price": "101.00"}],
            "idempotency_key": uuid.uuid4().hex,
        })
        assert order_response.status_code == 200, order_response.text
        order_id = order_response.json()["data"]["sale_id"]
        db.expire_all()
        order = db.query(SaleOrder).filter_by(account_id=aid, id=order_id).one()
        assert order.source_type == "no_invoice" and order.source_invoice_id is None
        assert (order.customer_id, order.total_price_l1, order.tax_amount_l1) == (
            customer_id, Decimal("1010"), Decimal("10"))
        assert db.query(Invoice).filter_by(account_id=aid).count() == 0
        payload = deepcopy(original_payload)
        payload.update(invoice_no=_next_inv_no(), sale_order_action="link_existing",
                       related_order_type="sale_order", related_order_id=order_id,
                       amount_with_tax="1010.00", tax_amount="10.00", tax_rate="0.01")
        payload["items"][0].update(tax_rate="0.01", tax_amount="10.00", amount_with_tax="1010.00")
        wrong_customer, _ = api_create_customer(client, _h(), name="不同的真实客户")
        wrong = {**payload, "partner_id": wrong_customer,
                 "counterparty_name": "不同的真实客户", "buyer_name": "不同的真实客户"}
        before = _business_rows(db)
        rejected = _post(client, wrong)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "VALIDATION_ERROR", rejected.text
        assert "原销售客户" in rejected.json()["error"]["data"]["details"]
        assert _business_rows(db) == before
        other_account = client.post("/api/accounts", headers=_h(), json={
            "name":"虚构异账", "code":"invoice-sale-foreign", "type":"company",
            "taxpayer_type":"small_scale", "urban_tax_rate_tier":"city",
        })
        assert other_account.status_code == 200, other_account.text
        other_id = other_account.json()["id"]
        other_customer, _ = api_create_customer(client, _h(other_id), name="异账真实客户")
        other_product, _ = api_create_product(client, _h(other_id), track_inventory=False)
        foreign_payload = deepcopy(payload)
        foreign_payload.update(partner_id=other_customer, counterparty_name="异账真实客户", buyer_name="异账真实客户")
        foreign_payload["items"][0]["product_id"] = other_product
        before = _business_rows(db)
        foreign = _post(client, foreign_payload, account_id=other_id)
        assert foreign.status_code == 422, foreign.text
        assert foreign.json()["error"]["code"] == "VALIDATION_ERROR", foreign.text
        assert "不属于当前账套" in foreign.json()["error"]["data"]["details"]
        assert _business_rows(db) == before
        steady = _except_new_invoice_evidence(db)
        linked = _post(client, payload)
        assert linked.status_code == 200, linked.text
        assert linked.json()["data"]["related_order_id"] == order_id
        invoice = _invoice(db, aid, payload)
        assert invoice.related_order_type == "sale_order" and invoice.related_order_id == order_id
        assert invoice.amount_with_tax_l1 == Decimal("1010") and invoice.tax_amount_l1 == Decimal("10")
        assert db.query(SaleOrder).filter_by(account_id=aid).count() == 1
        assert db.query(Invoice).filter_by(account_id=aid).count() == 1
        assert _except_new_invoice_evidence(db) == steady
