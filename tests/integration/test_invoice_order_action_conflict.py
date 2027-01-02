"""原单选择与自动新单互斥：不能静默丢弃用户给出的原单。"""
import logging
from copy import deepcopy
from decimal import Decimal

import pytest

from helpers import get_account_id
from models import Invoice, PurchaseOrder, SaleOrder
from tests.integration.test_invoice_to_sale_order import (_business_rows, _next_inv_no, _post)
from tests.integration.test_purchase_invoice_discrepancy_316 import _post_no_invoice, _supplier, _product
from tests.integration.test_sale_invoice_coverage import _seed_no_invoice, _link

pytestmark = pytest.mark.integration
LOG = logging.getLogger(__name__)


def _actual_target(client, db, direction):
    if direction == "out":
        payload, oid = _seed_no_invoice(client, db)
        linked = _link(payload, oid, quantity=4, rate=Decimal("0.01"))
        return SaleOrder, oid, "sale_order_action", linked
    supplier, name = _supplier(client)
    pid = _product(client)
    source = _post_no_invoice(client, supplier_id=supplier,
                              items=[{"product_id": pid, "quantity": 10, "unit_price": "100.00"}])
    assert source.status_code == 200, source.text
    oid = source.json()["data"]["purchase_id"]
    return PurchaseOrder, oid, "purchase_order_action", {
        "certification_status": "n_a", "is_red_invoice": False, "invoice_no": _next_inv_no(),
        "direction": "in", "invoice_type": "ordinary", "amount_with_tax": "400.00",
        "tax_rate": "0.00", "tax_amount": "0.00", "counterparty_name": name,
        "seller_name": name, "buyer_name": "本账本", "partner_id": supplier,
        "issue_date": "2026-06-01", "business_date": "2026-06-01",
        "payment_method": "company", "purpose": "resale", "purchase_order_action": "link_existing",
        "related_order_type": "purchase_order", "related_order_id": oid,
        "items": [{"product_id": pid, "quantity": 4, "unit_price": "100.00",
                   "tax_rate": "0.00", "tax_amount": "0.00", "amount_with_tax": "400.00"}],
    }


@pytest.mark.parametrize("direction", ["out", "in"])
def test_auto_create_with_explicit_existing_order_is_rejected(client, db, fresh_tables, direction):
    model, oid, action, link = _actual_target(client, db, direction)
    before = _business_rows(db)
    inconsistent = deepcopy(link)
    inconsistent[action] = "auto_create"
    rejected = _post(client, inconsistent)
    db.expire_all()
    count = db.query(model).filter_by(account_id=get_account_id()).count()
    live = db.query(Invoice).filter_by(account_id=get_account_id(), invoice_no=inconsistent["invoice_no"]).all()
    LOG.info("conflicting %s: HTTP=%s, original=%s, order_count=%s, resulting_invoice_links=%s",
             direction, rejected.status_code, oid, count, [i.related_order_id for i in live])
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert rejected.json()["error"]["data"]["details"] == "真实父确认的原票、方向、业务日期或建单动作不匹配"
    assert _business_rows(db) == before
    assert not live
    # 正确动作与错误动作只差用户明确的选择。原单仍可真实补票。
    correct = _post(client, link)
    assert correct.status_code == 200, correct.text
    assert correct.json()["data"]["related_order_id"] == oid
