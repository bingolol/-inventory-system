"""缺陷 SS-D02：小规模纳税人销项专用发票税率必须在创建时拦截（身份+方向+票种）。

验收口径：小规模销项专票 6% 曾返回 200 并生成销售单/发票/凭证/出库，
只到季度报表才 422，账套已被污染。修复后在创建落库前按业务日期身份段校验，
与申报侧共用 policy.vat_facts.validate_small_scale_invoice_rate。
普票口径（3% 放弃减税的适用条件）不在本缺陷范围，另案处理。
"""
from datetime import date
from decimal import Decimal

import models
from factories import ensure_test_product
from helpers import add_order_action, uniq
from services.taxpayer_history import record_type_change
from tests.helpers import headers


def _quick_out(invoice_no, rate, invoice_type="special", product_id=None):
    return {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": invoice_type,
        "amount_with_tax": "106.00",
        "tax_rate": rate,
        "tax_amount": "6.00",
        "counterparty_name": "虚构客户",
        "seller_name": "测试账本",
        "buyer_name": "虚构客户",
        "issue_date": "2026-09-05",
        "business_date": "2026-09-05",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": rate}],
    }


def test_small_scale_special_6pct_rejected_before_any_posting(client, db):
    """小规模销项专票 6%：创建即 422，发票/销售单/库存流水都不得生成。"""
    product_id = ensure_test_product(1)
    invoice_no = uniq("OUT-SP-6PCT")
    moves_before = db.query(models.StockMove).count()

    response = client.post("/api/invoices/quick", json=_quick_out(
        invoice_no, "0.06", product_id=product_id), headers=headers())

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VAT_INVOICE_RATE_UNSUPPORTED"
    assert db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).count() == 0
    assert db.query(models.SaleOrder).count() == 0
    assert db.query(models.StockMove).count() == moves_before, "拒绝的发票不得产生出库流水"


def test_small_scale_special_1pct_still_accepted(client, db):
    """回归：小规模专票 1% 是合法主体路径，不得误伤。"""
    invoice_no = uniq("OUT-SP-1PCT")
    response = client.post("/api/invoices", json=add_order_action({
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "special",
        "tax_rate": "0.01",
        "amount_without_tax": "100.00",
        "tax_amount": "1.00",
        "amount_with_tax": "101.00",
        "counterparty_name": "虚构客户",
        "issue_date": "2026-09-05T00:00:00",
    }), headers=headers())

    assert response.status_code == 200, response.text
    assert db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).count() == 1


def test_general_identity_special_6pct_accepted(client, db):
    """方向外的身份维度：一般纳税人销项专票 6% 合法，不得被小规模规则误拦。

    只断 200 时，落库税率被改成别的值也能绿；补回读税率与落库计数（与上一条同档）。
    """
    account = db.query(models.Account).filter(models.Account.id == 1).one()
    record_type_change(db, account, "general",
                       effective_date=date(2026, 6, 1), basis="一般纳税人登记通知书")
    db.commit()

    invoice_no = uniq("OUT-SP-GEN6")
    response = client.post("/api/invoices", json=add_order_action({
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "special",
        "tax_rate": "0.06",
        "amount_without_tax": "1000.00",
        "tax_amount": "60.00",
        "amount_with_tax": "1060.00",
        "counterparty_name": "虚构客户",
        "issue_date": "2026-09-05T00:00:00",
    }), headers=headers())

    assert response.status_code == 200, response.text
    db.expire_all()
    saved = db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).one()
    assert Decimal(str(saved.tax_rate_l1)) == Decimal("0.06"), saved.tax_rate_l1
    assert Decimal(str(saved.tax_amount_l1)) == Decimal("60.00"), saved.tax_amount_l1


def test_update_small_scale_special_to_6pct_rejected(client, db):
    """审查整改：更新路径（PUT /api/invoices/{id}）同样不得把小规模专票改成 6%。"""
    invoice_no = uniq("OUT-SP-UPD6")
    created = client.post("/api/invoices", json=add_order_action({
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "special",
        "tax_rate": "0.01",
        "amount_without_tax": "100.00",
        "tax_amount": "1.00",
        "amount_with_tax": "101.00",
        "counterparty_name": "虚构客户",
        "issue_date": "2026-09-05T00:00:00",
    }), headers=headers())
    assert created.status_code == 200, created.text
    invoice = db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).one()

    url = f"/api/invoices/{invoice.id}"
    locked = client.put(url, json={"tax_rate": "0.06"}, headers=headers())
    assert locked.status_code == 409, locked.text
    assert locked.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    # 未挂单的存量票仍要独立验证专票税率。
    db.load_history((invoice, {"related_order_id": None, "related_order_type": None}))
    response = client.put(url, json={"tax_rate": "0.06"}, headers=headers())

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VAT_INVOICE_RATE_UNSUPPORTED"
    db.refresh(invoice)
    assert Decimal(str(invoice.tax_rate_l1)) == Decimal("0.01")


def test_small_scale_inbound_special_6pct_accepted(client, db):
    """方向维度：进项专票 6% 与销项规则无关，小规模采购不得被误拦。"""
    invoice_no = uniq("IN-SP-6PCT")
    response = client.post("/api/invoices", json=add_order_action({
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "special",
        "tax_rate": "0.06",
        "amount_without_tax": "1000.00",
        "tax_amount": "60.00",
        "amount_with_tax": "1060.00",
        "counterparty_name": "虚构供应商",
        "seller_name": "虚构供应商",
        "issue_date": "2026-09-05T00:00:00",
    }), headers=headers())

    assert response.status_code == 200, response.text
    db.expire_all()
    saved = db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).one()
    assert saved.direction == "in"
    assert Decimal(str(saved.tax_rate_l1)) == Decimal("0.06")
    assert Decimal(str(saved.amount_without_tax_l1)) == Decimal("1000.00")
    assert Decimal(str(saved.tax_amount_l1)) == Decimal("60.00")
    assert Decimal(str(saved.amount_with_tax_l1)) == Decimal("1060.00")
