"""应收应付核销与账龄回归（业务接口层）

背景：服务销售不含税 100 + 税 1 = 价税 101，全额收款 101 后，
应收余额为 0 但客户账龄 0-30 天曾虚高为 202。

覆盖边界：全额、部分、多笔（先发生先核销 / 指定单据优先）、超额收款、
红冲退款、销售退货，以及应付账款同类场景。
"""
import uuid
from decimal import Decimal

from helpers import make_headers
from factories import api_create_customer, api_create_product, api_create_supplier

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")
AS_OF = "2026-06-30"
ZERO = Decimal("0")


def _tag():
    return uuid.uuid4().hex[:8]


def _customer(client, label):
    cid, _ = api_create_customer(client, HEADERS, name=f"虚构核销客户-{label}-{_tag()}")
    name = client.get(f"/api/customers/{cid}", headers=HEADERS).json()["name"]
    return cid, name


def _supplier(client, label):
    sid, _ = api_create_supplier(client, HEADERS, name=f"虚构核销供应商-{label}-{_tag()}")
    name = client.get(f"/api/suppliers/{sid}", headers=HEADERS).json()["name"]
    return sid, name


def _service(client, label):
    pid, _ = api_create_product(client, HEADERS, name=f"虚构服务-{label}-{_tag()}",
                                track_inventory=False)
    return pid


def _sale(client, customer_name, product_id, *, gross="101.00", tax="1.00",
          issue_date="2026-06-15", quantity=1, unit_price="100.00"):
    resp = client.post("/api/invoices/quick", json={
        "invoice_no": f"INV-AR-{_tag()}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": gross, "tax_rate": "0.01", "tax_amount": tax,
        "counterparty_name": customer_name,
        "seller_name": "本公司", "buyer_name": customer_name,
        "issue_date": issue_date,
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["sale_order_id"]


def _purchase(client, supplier_name, product_id, *, gross="101.00", tax="1.00",
              issue_date="2026-06-15", quantity=1, unit_price="100.00"):
    resp = client.post("/api/invoices/quick", json={
        "invoice_no": f"INV-AP-{_tag()}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": gross, "tax_rate": "0.01", "tax_amount": tax,
        "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "本公司",
        "issue_date": issue_date,
        "purchase_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["data"]["related_order_id"]


def _receipt(client, sale_id, amount, receipt_date="2026-06-15", bank_account_id=None):
    payload = {
        "sale_order_id": sale_id,
        "amount": str(amount),
        "receipt_date": f"{receipt_date}T00:00:00",
        "receipt_method": "company",
        "description": "虚构收款",
    }
    if bank_account_id is not None:
        payload["bank_account_id"] = bank_account_id
    resp = client.post("/api/receipts", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["entity_id"]


def _payment(client, purchase_id, amount, payment_date="2026-06-15", bank_account_id=None):
    payload = {
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{payment_date}T00:00:00",
        "description": "虚构付款",
    }
    if bank_account_id is not None:
        payload["bank_account_id"] = bank_account_id
    resp = client.post("/api/payments", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["entity"]["entity_id"]


def _bank_account(client, opening="5000.00"):
    """虚构银行账户并注入测试资金（只影响测试账本）"""
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "虚构银行", "account_number": f"TEST{_tag()}", "balance": 0,
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    bank_id = resp.json()["id"]

    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": opening,
        "transaction_date": "2026-01-01T00:00:00",
        "description": "虚构测试资金",
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return bank_id


def _aging(client, partner_id, partner_type="customer", as_of=AS_OF):
    resp = client.get(f"/api/finance/receivable/partner/{partner_id}", params={
        "partner_type": partner_type, "as_of_date": as_of,
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bucket(data, bucket):
    return Decimal(str(data["aging"][bucket]))


def _sum_aging(data):
    return sum(Decimal(str(v)) for v in data["aging"].values())


class TestCustomerAging:
    """客户应收：收款核销后账龄与余额一致"""

    def test_full_receipt_clears_aging(self, client):
        """不含税 100 + 税 1 = 101，全额收款 101 后账龄必须为 0（原缺陷为 202）"""
        cid, name = _customer(client, "全额")
        pid = _service(client, "全额")
        sale_id = _sale(client, name, pid)
        _receipt(client, sale_id, "101.00")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert all(_bucket(data, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        # 凭证详情可看到 1122 已核销、剩余额为 0（防止 residual 展示回退）
        moves = client.get("/api/finance/journal/moves", params={
            "move_type": "receipt", "page_size": 50,
        }, headers=HEADERS).json()["items"]
        receipt_move = moves[0]
        detail = client.get(f"/api/finance/journal/moves/{receipt_move['id']}",
                            headers=HEADERS).json()
        ar_line = next(ln for ln in detail["lines"] if ln["account_code"] == "1122")
        assert Decimal(str(ar_line["amount_residual"])) == ZERO
        assert ar_line["reconciled"] is True

    def test_partial_receipt_then_final(self, client):
        """部分收款只冲减对应金额，第二次收款后清零"""
        cid, name = _customer(client, "部分")
        pid = _service(client, "部分")
        sale_id = _sale(client, name, pid, issue_date="2026-06-01")
        _receipt(client, sale_id, "40.00", "2026-06-05")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("61.00")
        assert _bucket(data, "0-30") == Decimal("61.00")

        _receipt(client, sale_id, "61.00", "2026-06-06")
        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_receipt_settles_linked_invoice_first(self, client):
        """指定销售单的收款优先核销该单，不按先发生先核销抢老单"""
        cid, name = _customer(client, "指定优先")
        pid = _service(client, "指定优先")
        _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, issue_date="2026-06-20")
        _receipt(client, newer, "101.00", "2026-06-25")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == ZERO

    def test_multiple_invoices_fifo_after_priority(self, client):
        """优先单核销完毕后，剩余收款按先发生先核销冲老单"""
        cid, name = _customer(client, "多笔")
        pid = _service(client, "多笔")
        older = _sale(client, name, pid, issue_date="2026-05-01")
        _sale(client, name, pid, gross="202.00", tax="2.00", issue_date="2026-06-20",
              quantity=2, unit_price="100.00")

        # 150 = 老单 101 + 新单 49
        _receipt(client, older, "150.00", "2026-06-25")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("153.00")
        assert _bucket(data, "0-30") == Decimal("153.00")
        assert _bucket(data, "31-60") == ZERO

        _receipt(client, older, "153.00", "2026-06-26")
        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_linked_newer_invoice_settled_before_older_with_leftover(self, client):
        """关联新单先核销，余款再按业务日期冲旧单（业务入口）"""
        cid, name = _customer(client, "先新后旧")
        pid = _service(client, "先新后旧")
        _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, gross="202.00", tax="2.00",
                      issue_date="2026-06-20", quantity=2, unit_price="100.00")
        _receipt(client, newer, "250.00", "2026-06-25")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("53.00")
        assert _bucket(data, "31-60") == Decimal("53.00")
        assert _bucket(data, "0-30") == ZERO
        assert _sum_aging(data) == Decimal("53.00")

    def test_receipt_for_cancelled_sale_is_rejected(self, client):
        """已取消销售单不能收款，更不能静默冲抵其他未结发票"""
        cid, name = _customer(client, "取消单收款")
        pid = _service(client, "取消单收款")
        _sale(client, name, pid, issue_date="2026-05-01")
        cancelled = _sale(client, name, pid, issue_date="2026-06-15")
        resp = client.post(f"/api/sales/{cancelled}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        resp = client.post("/api/receipts", json={
            "sale_order_id": cancelled,
            "amount": "101.00",
            "receipt_date": "2026-06-20T00:00:00",
            "receipt_method": "company",
            "description": "虚构：给已取消销售单收款",
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert resp.json()["entity"]["error"]["code"] == "ORDER_INVALID_STATE"

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")

    def test_second_receipt_on_settled_linked_invoice_stays_unapplied(self, client):
        """关联单已结清时，新收款保留为未分摊预收，不改冲其他发票"""
        cid, name = _customer(client, "重复关联收款")
        pid = _service(client, "重复关联收款")
        _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, gross="202.00", tax="2.00",
                      issue_date="2026-06-20", quantity=2, unit_price="100.00")
        _receipt(client, newer, "202.00", "2026-06-21")
        _receipt(client, newer, "101.00", "2026-06-22")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("-101.00")
        assert _sum_aging(data) == ZERO

    def test_overpayment_keeps_aging_equal_balance(self, client):
        """超额收款形成预收：账龄合计必须等于余额（允许负数区间）"""
        cid, name = _customer(client, "超额")
        pid = _service(client, "超额")
        sale_id = _sale(client, name, pid)
        _receipt(client, sale_id, "150.00")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("-49.00")
        assert _sum_aging(data) == Decimal("-49.00")

    def test_refund_reopens_invoice(self, client):
        """红冲收款（退款）后发票恢复未结，账龄回到原帐龄区间"""
        cid, name = _customer(client, "退款")
        pid = _service(client, "退款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-06-15")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")

    def test_partial_refund_reopens_only_paid_part(self, client):
        cid, name = _customer(client, "部分退款")
        pid = _service(client, "部分退款")
        sale_id = _sale(client, name, pid)
        receipt_id = _receipt(client, sale_id, "40.00", "2026-06-15")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")

    def test_sale_return_offsets_invoice(self, client):
        """销售退货按退货金额冲减应收，不留下重复挂账"""
        cid, name = _customer(client, "退货")
        pid = _service(client, "退货")
        sale_id = _sale(client, name, pid, gross="202.00", tax="2.00",
                        quantity=2, unit_price="100.00")

        resp = client.post(f"/api/sales/{sale_id}/return", json={
            "return_date": "2026-06-20",
            "reason": "虚构部分退货",
            "items": [{"product_id": pid, "quantity": 1}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")

    def test_historical_as_of_keeps_pre_payment_aging(self, client):
        """3/14 应收 101、5/20 全额收款：3/31 的余额和账龄都必须是 101"""
        cid, name = _customer(client, "跨期")
        pid = _service(client, "跨期")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        _receipt(client, sale_id, "101.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-03-31")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        middle = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(middle["balance"])) == Decimal("101.00")
        assert _bucket(middle, "31-60") == Decimal("101.00")
        assert _sum_aging(middle) == Decimal("101.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_backdated_receipt_settles_later_invoice(self, client):
        """6/15 销售、收款业务日期 4/1（历史补录）：6/30 账龄不能一正一负挂着"""
        cid, name = _customer(client, "倒挂收款")
        pid = _service(client, "倒挂收款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, sale_id, "101.00", "2026-04-01")

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO
        assert all(_bucket(current, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == Decimal("-101.00")
        assert _bucket(before_invoice, "0-30") == Decimal("-101.00")
        assert _sum_aging(before_invoice) == Decimal("-101.00")

    def test_receipt_first_then_backfilled_invoice(self, client):
        """先录 5/20 收款，再补录 3/14 销售（收款先于销售入账）"""
        cid, name = _customer(client, "先收后卖")
        pid = _service(client, "先收后卖")

        # 业务接口要求收款必须关联销售单：先建 6/15 销售并撤销，留下 5/20 预收
        temporary = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, temporary, "101.00", "2026-05-20")
        resp = client.post(f"/api/sales/{temporary}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        _sale(client, name, pid, issue_date="2026-03-14")

        current = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO
        assert all(_bucket(current, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        before_receipt = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_receipt["balance"])) == Decimal("101.00")
        assert _bucket(before_receipt, "31-60") == Decimal("101.00")
        assert _sum_aging(before_receipt) == Decimal("101.00")

    def test_backdated_receipt_respects_linked_invoice(self, client):
        """倒挂收款必须优先冲关联单，不能按日期先抢老发票"""
        cid, name = _customer(client, "倒挂指定")
        pid = _service(client, "倒挂指定")
        _sale(client, name, pid, issue_date="2026-03-01")
        newer = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, newer, "101.00", "2026-04-01")

        data = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "90+") == Decimal("101.00")
        assert _bucket(data, "0-30") == ZERO
        assert _sum_aging(data) == Decimal("101.00")

    def test_backdated_partial_receipt(self, client):
        cid, name = _customer(client, "倒挂部分")
        pid = _service(client, "倒挂部分")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, sale_id, "40.00", "2026-04-01")

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == Decimal("61.00")
        assert _bucket(current, "0-30") == Decimal("61.00")
        assert _sum_aging(current) == Decimal("61.00")

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == Decimal("-40.00")
        assert _bucket(before_invoice, "0-30") == Decimal("-40.00")
        assert _sum_aging(before_invoice) == Decimal("-40.00")

    def test_backdated_receipt_refund_reopens_later_invoice(self, client):
        cid, name = _customer(client, "倒挂退款")
        pid = _service(client, "倒挂退款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-04-01")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == ZERO
        assert _sum_aging(before_invoice) == ZERO

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == Decimal("101.00")
        assert _bucket(current, "0-30") == Decimal("101.00")
        assert _sum_aging(current) == Decimal("101.00")

    def test_historical_as_of_with_partial_payments(self, client):
        cid, name = _customer(client, "跨期部分")
        pid = _service(client, "跨期部分")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        _receipt(client, sale_id, "40.00", "2026-04-10")
        _receipt(client, sale_id, "61.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-04-05")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")

        middle = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(middle["balance"])) == Decimal("61.00")
        assert _bucket(middle, "31-60") == Decimal("61.00")
        assert _sum_aging(middle) == Decimal("61.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_historical_as_of_with_refund(self, client):
        """红冲收款按原收款日期回溯，历史截止日前后都要与余额一致"""
        cid, name = _customer(client, "跨期退款")
        pid = _service(client, "跨期退款")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-05-20")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        before = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "31-60") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("101.00")
        assert _bucket(after, "61-90") == Decimal("101.00")
        assert _sum_aging(after) == Decimal("101.00")

    def test_historical_as_of_with_multiple_invoices(self, client):
        cid, name = _customer(client, "跨期多笔")
        pid = _service(client, "跨期多笔")
        older = _sale(client, name, pid, issue_date="2026-03-01")
        _sale(client, name, pid, gross="202.00", tax="2.00", issue_date="2026-04-15",
              quantity=2, unit_price="100.00")
        _receipt(client, older, "150.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(before["balance"])) == Decimal("303.00")
        assert _bucket(before, "31-60") == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("202.00")
        assert _sum_aging(before) == Decimal("303.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("153.00")
        assert _bucket(after, "31-60") == Decimal("153.00")
        assert _bucket(after, "0-30") == ZERO
        assert _sum_aging(after) == Decimal("153.00")

    def test_payment_does_not_cross_customers(self, client):
        """只核销同一往来对象的未结行，不影响其他客户"""
        cid_a, name_a = _customer(client, "隔离A")
        cid_b, name_b = _customer(client, "隔离B")
        pid = _service(client, "隔离")
        sale_a = _sale(client, name_a, pid)
        _sale(client, name_b, pid, gross="202.00", tax="2.00",
              quantity=2, unit_price="100.00")
        _receipt(client, sale_a, "101.00")

        data_a = _aging(client, cid_a)
        data_b = _aging(client, cid_b)
        assert Decimal(str(data_a["balance"])) == ZERO
        assert Decimal(str(data_b["balance"])) == Decimal("202.00")
        assert _bucket(data_b, "0-30") == Decimal("202.00")


class TestSupplierAging:
    """供应商应付：付款核销后账龄与余额一致（balance 为借-贷，到期为正数）"""

    def test_full_payment_clears_aging(self, client):
        sid, name = _supplier(client, "全额")
        pid = _service(client, "采购全额")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        _payment(client, purchase_id, "101.00", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == ZERO
        assert all(_bucket(data, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

    def test_partial_payment(self, client):
        sid, name = _supplier(client, "部分")
        pid = _service(client, "采购部分")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        _payment(client, purchase_id, "40.00", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-61.00")
        assert _bucket(data, "0-30") == Decimal("61.00")
        assert _sum_aging(data) == Decimal("61.00")

    def test_historical_as_of_keeps_pre_payment_payable(self, client):
        sid, name = _supplier(client, "跨期")
        pid = _service(client, "采购跨期")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-03-14")
        _payment(client, purchase_id, "101.00", "2026-05-20", bank_account_id=bank)

        before = _aging(client, sid, "supplier", as_of="2026-03-31")
        assert Decimal(str(before["balance"])) == Decimal("-101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        middle = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(middle["balance"])) == Decimal("-101.00")
        assert _bucket(middle, "31-60") == Decimal("101.00")

        after = _aging(client, sid, "supplier", as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_payment_first_then_backfilled_purchase(self, client):
        """先录 5/20 付款，再补录 3/14 采购（付款先于采购入账）"""
        sid, name = _supplier(client, "先付后买")
        pid = _service(client, "采购先付后买")
        bank = _bank_account(client)

        temporary = _purchase(client, name, pid, issue_date="2026-06-15")
        _payment(client, temporary, "101.00", "2026-05-20", bank_account_id=bank)
        resp = client.post(f"/api/purchases/{temporary}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        _purchase(client, name, pid, issue_date="2026-03-14")

        current = _aging(client, sid, "supplier", as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO
        assert all(_bucket(current, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        before_payment = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(before_payment["balance"])) == Decimal("-101.00")
        assert _bucket(before_payment, "31-60") == Decimal("101.00")
        assert _sum_aging(before_payment) == Decimal("101.00")

    def test_backdated_payment_settles_later_purchase(self, client):
        sid, name = _supplier(client, "倒挂付款")
        pid = _service(client, "采购倒挂付款")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-06-15")
        _payment(client, purchase_id, "101.00", "2026-04-01", bank_account_id=bank)

        current = _aging(client, sid, "supplier", as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO

        before_purchase = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(before_purchase["balance"])) == Decimal("101.00")
        assert _bucket(before_purchase, "0-30") == Decimal("-101.00")
        assert _sum_aging(before_purchase) == Decimal("-101.00")

    def test_historical_as_of_with_partial_payable_payment(self, client):
        sid, name = _supplier(client, "跨期部分")
        pid = _service(client, "采购跨期部分")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-03-14")
        _payment(client, purchase_id, "40.00", "2026-04-10", bank_account_id=bank)

        middle = _aging(client, sid, "supplier", as_of="2026-04-30")
        assert Decimal(str(middle["balance"])) == Decimal("-61.00")
        assert _bucket(middle, "31-60") == Decimal("61.00")
        assert _sum_aging(middle) == Decimal("61.00")

        after = _aging(client, sid, "supplier", as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("-61.00")
        assert _sum_aging(after) == Decimal("61.00")

    def test_multiple_purchases_fifo_and_priority(self, client):
        sid, name = _supplier(client, "多笔")
        pid = _service(client, "采购多笔")
        bank = _bank_account(client)
        older = _purchase(client, name, pid, issue_date="2026-05-01")
        _purchase(client, name, pid, gross="202.00", tax="2.00",
                  issue_date="2026-06-20", quantity=2)

        _payment(client, older, "150.00", "2026-06-25", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-153.00")
        assert _bucket(data, "0-30") == Decimal("153.00")
        assert _bucket(data, "31-60") == ZERO

        _payment(client, older, "153.00", "2026-06-26", bank_account_id=bank)
        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_payment_refund_reopens_payable(self, client):
        sid, name = _supplier(client, "退款")
        pid = _service(client, "采购退款")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        payment_id = _payment(client, purchase_id, "101.00", bank_account_id=bank)

        resp = client.post(f"/api/payments/{payment_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")

    def test_payment_does_not_cross_suppliers(self, client):
        sid_a, name_a = _supplier(client, "隔离A")
        sid_b, name_b = _supplier(client, "隔离B")
        pid = _service(client, "采购隔离")
        bank = _bank_account(client)
        purchase_a = _purchase(client, name_a, pid)
        _purchase(client, name_b, pid, gross="202.00", tax="2.00",
                  issue_date="2026-06-20", quantity=2)
        _payment(client, purchase_a, "101.00", bank_account_id=bank)

        data_a = _aging(client, sid_a, "supplier")
        data_b = _aging(client, sid_b, "supplier")
        assert Decimal(str(data_a["balance"])) == ZERO
        assert Decimal(str(data_b["balance"])) == Decimal("-202.00")
        assert _bucket(data_b, "0-30") == Decimal("202.00")

    def test_payment_for_cancelled_purchase_is_rejected(self, client):
        """已取消采购单不能付款，也不能静默冲抵其他未结应付"""
        sid, name = _supplier(client, "取消单付款")
        pid = _service(client, "采购取消单付款")
        bank = _bank_account(client)
        _purchase(client, name, pid, issue_date="2026-05-01")
        cancelled = _purchase(client, name, pid, issue_date="2026-06-15")
        resp = client.post(f"/api/purchases/{cancelled}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        resp = client.post("/api/payments", json={
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": cancelled,
            "amount": "101.00",
            "payment_date": "2026-06-20T00:00:00",
            "bank_account_id": bank,
            "description": "虚构：给已取消采购单付款",
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert resp.json()["entity"]["error"]["code"] == "ORDER_INVALID_STATE"

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")
