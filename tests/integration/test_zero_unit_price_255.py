"""#255 0 单价行显式拒绝：建单/开票必须被拒，0.01 必须通过，红冲不被误伤。

口径（bigboss 2026-11-05 拍板）：公司无赠品/无偿赠送业务，不接视同销售能力，
0 单价从「放行」改成「显式拒绝」。红字发票行是原单单价的正数复制（实测确认），
所以 gt=0 不会把红冲一起拦死——本文件钉住这一点。

入口说明：`POST /api/sales` 已停用，销售单一律由销项发票驱动（`/api/invoices/quick`
的 `sale_order_action=auto_create`），所以「销售单 0 单价」这一档也走发票入口。
"""
import uuid
from decimal import Decimal

from helpers import get_entity_id, make_headers
from factories import api_create_customer, api_create_product
from models import Invoice, SaleOrder

USER = make_headers(operator="user")


def _customer(client):
    """返回 (客户ID, 客户名)。工厂返回 (id, json)，名字自己生成后原样传进去。"""
    name = f"零价客户-{uuid.uuid4().hex[:6]}"
    cid, _ = api_create_customer(client, USER, name=name)
    return cid, name


def _product(client):
    """返回商品ID。"""
    return api_create_product(client, USER, name=f"零价商品-{uuid.uuid4().hex[:6]}",
                              track_inventory=False)[0]


def _invoice_payload(customer_name, product_id, unit_price, *, red=False,
                     original_id=None, original_item_id=None):
    """销项发票 payload。tax_rate=0 只为绕开 BR-27（税率>0 时必须显式填税额），
    与本票射程无关。"""
    body = {
        "certification_status": "n_a",
        "is_red_invoice": red,
        "invoice_no": f"ZP-{uuid.uuid4().hex[:8]}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": unit_price, "tax_rate": "0", "tax_amount": "0",
        "counterparty_name": customer_name,
        "seller_name": "本公司", "buyer_name": customer_name,
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": unit_price, "tax_rate": "0"}],
    }
    if red:
        # 红字发票整票金额必须为负数（INVOICE_FACE_INVALID），但行单价仍是正数原值——
        # 这正是本票要钉住的形状：gt=0 只看单价，红冲不被拦。
        body["amount_with_tax"] = f"-{unit_price}"
        body["related_original_invoice_id"] = original_id
        body["change_type"] = "return"
        body["change_date"] = "2026-06-20"
        # 红字行必须显式关联原蓝票行（RED_INVOICE_LINE_LINK_REQUIRED）：
        # 系统不按商品/金额自动匹配，这是既有口径，与本票无关。
        if original_item_id is not None:
            body["items"][0]["original_invoice_item_id"] = original_item_id
        # 红字行还必须显式填票面不含税与含税金额（INVOICE_FACE_INVALID），
        # 金额为负、但 unit_price 仍是正数原值。
        body["items"][0]["amount_without_tax"] = f"-{unit_price}"
        body["items"][0]["amount_with_tax"] = f"-{unit_price}"
        body["items"][0]["tax_amount"] = "0"
        body["amount_without_tax"] = f"-{unit_price}"
    return body


class Test零单价建单开票必须被拒:
    def test_销项发票零单价被拒且报错带字段名(self, client, db):
        cid, cname = _customer(client)
        pid = _product(client)

        resp = client.post("/api/invoices/quick",
                           json=_invoice_payload(cname, pid, "0"), headers=USER)
        assert resp.status_code == 422, resp.text
        assert "单价" in resp.text, f"报错没有带字段名：{resp.text[:300]}"
        assert "必须大于 0" in resp.text, f"报错没有说明下界：{resp.text[:300]}"
        # 拒绝后不得落库（发票与销售单都不该出现）
        assert db.query(Invoice).count() == 0
        assert db.query(SaleOrder).count() == 0

    def test_销项发票零点零一单价必须通过(self, client, db):
        cid, cname = _customer(client)
        pid = _product(client)

        resp = client.post("/api/invoices/quick",
                           json=_invoice_payload(cname, pid, "0.01"), headers=USER)
        assert resp.status_code in (200, 201), resp.text
        invoice_id = get_entity_id(resp.json())
        inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
        assert inv is not None
        assert Decimal(str(inv.items[0].unit_price_l1)) == Decimal("0.01")
        # 发票驱动的销售单同样落库
        assert db.query(SaleOrder).count() == 1


class Test红冲不被零单价拒绝误伤:
    """红字发票行的 unit_price 是原单单价的正数复制（实测确认），不是 0。"""

    def test_红字发票用原单价可正常冲红(self, client, db):
        cid, cname = _customer(client)
        pid = _product(client)

        original = client.post("/api/invoices/quick",
                               json=_invoice_payload(cname, pid, "100.00"),
                               headers=USER)
        assert original.status_code in (200, 201), original.text
        original_id = get_entity_id(original.json())

        original_inv = db.query(Invoice).filter(Invoice.id == original_id).first()
        red = client.post("/api/invoices/quick", json=_invoice_payload(
            cname, pid, "100.00", red=True, original_id=original_id,
            original_item_id=original_inv.items[0].id), headers=USER)
        assert red.status_code in (200, 201), red.text
        red_id = get_entity_id(red.json())

        # 红字行的单价仍是正数原值，不是 0——gt=0 不会拦死红冲路径
        red_inv = db.query(Invoice).filter(Invoice.id == red_id).first()
        assert red_inv is not None
        assert db.query(SaleOrder).count() == 1
        assert Decimal(str(red_inv.items[0].unit_price_l1)) == Decimal("100.00"), \
            "红字行单价被改写成 0，gt=0 会拦死红冲路径"

        reverse = client.post(f"/api/invoices/{original_id}/reverse",
                              json={"red_invoice_id": red_id, "reason": "零价回归红冲"},
                              headers=USER)
        assert reverse.status_code in (200, 201), reverse.text
