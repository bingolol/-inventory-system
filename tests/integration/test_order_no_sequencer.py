"""单号日期段补零与历史未补零单号的序号连续回归（#140）。

历史单号月/日未补零（CG2026—11-1-00:00-01）已落库，且打印单据与凭证摘要引用旧
单号，不回改。生成器改成补零后，序号统计必须同时命中新旧两种写法并把同一
（单据类型, 营业日）归入同一序列；否则 LIKE 匹配不到旧单号，当日新建会从
01 重新起号。
"""
from datetime import datetime

import models
from factories import api_create_product
from helpers import get_account_id, make_headers
from utils.sequencer import next_order_no

# 旧写法营业日：2026-11-01，历史单号里是 2026—11-1
LEGACY_DAY = datetime(2026, 11, 1)
LEGACY_ORDER_NOS = ("CG2026—11-1-00:00-01", "CG2026—11-1-09:05-02")


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _seed_legacy_purchase_orders(db, order_nos, business_date):
    """未补零的单号只能直接入库：生成器已不再产出这种写法。

    持久序列的迁移会把存量单号播种进 document_sequences；这里模拟同样结果。
    """
    account_id = get_account_id()
    for order_no in order_nos:
        db.add(models.PurchaseOrder(
            account_id=account_id, order_no=order_no,
            purchase_date_l1=business_date, total_price_l1="100.00",
        order_type='retail',
        payment_method='company',
        payment_status='unpaid',
        ))
    db.add(models.DocumentSequence(
        account_id=account_id, doc_type="CG", period_key="2026-11-01",
        last_number=len(order_nos),
    ))
    db.commit()


class TestOrderNoPaddedDate:
    def test_invoice_driven_purchase_pads_date_and_continues_legacy_sequence(self, client, db):
        """同营业日已有两条未补零采购单时，新建单据单号补零且序号接着排到 03"""
        _seed_legacy_purchase_orders(db, LEGACY_ORDER_NOS, LEGACY_DAY)
        product_id, _ = api_create_product(client, _headers(), name="虚构单号回归商品")

        response = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": "PANO-LEGACY-1",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "101.00", "tax_rate": "0.01", "tax_amount": "1.00",
            "counterparty_name": "虚构单号供应商", "seller_name": "虚构单号供应商",
            "buyer_name": "虚构单号公司", "issue_date": "2026-11-01",
            "business_date": "2026-11-01",
            "purchase_order_action": "auto_create", "payment_method": "company",
            "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 1,
                       "unit_price": "100.00", "tax_rate": "0.01"}],
        }, headers=_headers())
        assert response.status_code == 200, response.text

        order_id = response.json()["data"]["related_order_id"]
        order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == order_id).one()
        assert order.order_no == f"CG2026—11-01-{order.purchase_date_l1:%H:%M}-03"

        day_order_nos = [o.order_no for o in db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.order_no.like("CG2026—11-%")).all()]
        assert len(day_order_nos) == len(set(day_order_nos)), "同一营业日出现重复单号"

    def test_sequence_spans_minutes_of_same_day_and_stays_per_prefix(self, db):
        """旧格式跨分钟的同日单号并入同一序列，采购/销售前缀互不影响"""
        account_id = get_account_id()
        for order_no in ("XS2026—3-5-08:00-01", "XS2026—3-5-15:30-02"):
            db.add(models.SaleOrder(account_id=account_id, order_no=order_no,
                                    sale_date_l1=datetime(2026, 3, 5), total_price_l1="100.00", order_type='retail', payment_status='unpaid'))
        db.add(models.PurchaseOrder(account_id=account_id, order_no="CG2026—3-5-08:00-01",
                                    purchase_date_l1=datetime(2026, 3, 5), total_price_l1="100.00", order_type='retail', payment_method='company', payment_status='unpaid'))
        db.add(models.DocumentSequence(account_id=account_id, doc_type="XS",
                                       period_key="2026-03-05", last_number=2))
        db.add(models.DocumentSequence(account_id=account_id, doc_type="CG",
                                       period_key="2026-03-05", last_number=1))
        db.commit()

        assert next_order_no(db, account_id, "SO", datetime(2026, 3, 5, 9, 0)) == "XS2026—03-05-09:00-03"
        assert next_order_no(db, account_id, "PO", datetime(2026, 3, 5, 9, 0)) == "CG2026—03-05-09:00-02"
