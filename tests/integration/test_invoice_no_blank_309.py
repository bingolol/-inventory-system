"""发票号码录入统一校验（#309）：空串与纯空格一律拒绝，首尾空白先去掉再落库；
「无票」是保留哨兵值，归一化后完全相等即显式拒绝，含前缀票号不误伤。

覆盖 quick 进/销两个方向、普通录入与更正入口；拒绝时必须是 422，
且不留下发票、销售单、采购单、库存流水任何残留。
"""
import uuid

import pytest

import models
from database import SessionLocal
from errors import BusinessError, ErrorCode
from factories import ensure_test_product
from helpers import add_order_action, get_account_id, make_headers
from schemas.invoice import normalize_invoice_no


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _uniq(prefix="BLANK"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}".upper()


def _quick_out_payload(product_id, invoice_no):
    return {
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "103.00",
        "tax_rate": "0.03",
        "tax_amount": "3.00",
        "counterparty_name": "测试买方公司",
        "seller_name": "本公司",
        "buyer_name": "测试买方公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "sale_order_action": "auto_create",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.03"}
        ],
    }


def _quick_in_payload(product_id, invoice_no):
    return {
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "113.00",
        "tax_rate": "0.13",
        "tax_amount": "13.00",
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}
        ],
    }


def _manual_payload(invoice_no):
    return add_order_action({
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "certification_status": "n_a",
        "is_red_invoice": False,
        "amount_without_tax": "100.00",
        "tax_amount": "13.00",
        "amount_with_tax": "113.00",
        "counterparty_name": "虚构供应商",
        "issue_date": "2026-06-15T00:00:00",
    })


def _residual_counts():
    db = SessionLocal()
    try:
        return {
            "invoice": db.query(models.Invoice).count(),
            "sale_order": db.query(models.SaleOrder).count(),
            "purchase_order": db.query(models.PurchaseOrder).count(),
            "stock_move": db.query(models.StockMove).count(),
        }
    finally:
        db.close()


def _assert_blank_rejected(response):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR", error
    assert "发票号码不能为空" in error["message"], error
    assert error["data"]["details"] == "发票号码不能为空"


@pytest.mark.integration
class TestQuickInvoiceNoBlank:
    """POST /api/invoices/quick 的空号码拦截与首尾空白归一"""

    @pytest.mark.parametrize("direction, blanks", [
        pytest.param("out", ("", "   "), id="销项"),
        pytest.param("in", ("", "\t\n "), id="进项"),
    ])
    def test_quick_rejects_blank_invoice_no(self, client, direction, blanks):
        """进销两个方向的空白票号都要拒，且不留残留数据。

        两档只有 payload 构造器（进/销）与空白串集合不同：
        销项用空格、进项用制表符与换行，都是 `strip()` 后为空。
        """
        product_id = ensure_test_product()
        build = _quick_out_payload if direction == "out" else _quick_in_payload
        before = _residual_counts()
        for blank in blanks:
            response = client.post("/api/invoices/quick",
                                   json=build(product_id, blank),
                                   headers=_headers())
            _assert_blank_rejected(response)
        assert _residual_counts() == before

    def test_quick_accepts_real_invoice_no(self, client):
        product_id = ensure_test_product()
        invoice_no = _uniq("QK-REAL")
        response = client.post("/api/invoices/quick",
                               json=_quick_in_payload(product_id, invoice_no),
                               headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no

    def test_quick_trims_surrounding_spaces(self, client):
        product_id = ensure_test_product()
        invoice_no = _uniq("QK-TRIM")
        response = client.post("/api/invoices/quick",
                               json=_quick_in_payload(product_id, f"  {invoice_no} \t"),
                               headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no

        db = SessionLocal()
        try:
            stored = db.query(models.Invoice).filter(
                models.Invoice.invoice_no == invoice_no).first()
            assert stored is not None
            untrimmed = [row.invoice_no for row in db.query(models.Invoice).all()
                         if row.invoice_no != row.invoice_no.strip()]
            assert untrimmed == []
        finally:
            db.close()


@pytest.mark.integration
class TestManualInvoiceNoBlank:
    """POST /api/invoices 与 PUT /api/invoices/{id} 的空号码拦截"""

    def test_manual_create_rejects_blank_invoice_no(self, client):
        # 建单动作要带明细行，先把测试商品与库存基线铺好，再拍「无残留」快照：
        # 否者快照会被夹具的库存初始化（商品/流水/凭证）污染。
        ensure_test_product()
        before = _residual_counts()
        for blank in ("", "  "):
            response = client.post("/api/invoices", json=_manual_payload(blank),
                                   headers=_headers())
            _assert_blank_rejected(response)
        assert _residual_counts() == before

    def test_manual_update_rejects_blank_invoice_no(self, client):
        invoice_no = _uniq("UPD-BASE")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        for blank in ("", "   "):
            response = client.put(f"/api/invoices/{invoice_id}",
                                  json={"invoice_no": blank}, headers=_headers())
            _assert_blank_rejected(response)

        db = SessionLocal()
        try:
            stored = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).first()
            assert stored.invoice_no == invoice_no
        finally:
            db.close()

    @pytest.mark.parametrize("put_body, expect_renamed", [
        pytest.param("trim", True, id="首尾空白被归一"),
        pytest.param("keep", False, id="未传票号保持原值"),
    ])
    def test_manual_update_invoice_no_semantics(self, client, put_body, expect_renamed):
        """PUT 更新票号的两条语义：给了就归一后写入，没给就保持原值。

        「给了」这一档的入参带首尾空白，验证 `strip()`；「没给」这一档只改 notes，
        验证缺省字段不被改写（PATCH 语义）。
        """
        invoice_no = _uniq("UPD-BASE")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        if expect_renamed:
            renamed = _uniq("UPD-TRIM")
            body = {"invoice_no": f" {renamed}  "}
            expected = renamed
        else:
            body = {"notes": "只改备注"}
            expected = invoice_no

        response = client.put(f"/api/invoices/{invoice_id}",
                              json=body, headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == expected


_SENTINEL_DETAILS = "发票号码不能为『无票』；无票业务请走正式无票采购入口"


class TestNormalizeInvoiceNoSentinel:
    """normalize_invoice_no 的「无票」哨兵契约（纯函数，不落库）。

    哨兵判断在归一化之后做：NFKC + 去所有空白 + 大写后与「无票」完全相等才拒绝，
    含前缀的票号（无票-2026-001）不受影响。
    """

    @pytest.mark.parametrize("value", [
        pytest.param("无票", id="完全相等"),
        pytest.param(" 无票 ", id="首尾空格"),
        pytest.param("无　票", id="全角空格夹心"),
        pytest.param("无票\t\n", id="制表换行尾随"),
    ])
    def test_rejects_sentinel_after_normalization(self, value):
        with pytest.raises(BusinessError) as exc_info:
            normalize_invoice_no(value)
        error = exc_info.value
        assert error.code == ErrorCode.VALIDATION_ERROR
        assert error.data["details"] == _SENTINEL_DETAILS
        assert "发票号码不能为『无票』" in error.message

    def test_accepts_sentinel_prefixed_invoice_no(self):
        assert normalize_invoice_no("无票-2026-001") == "无票-2026-001"

    def test_none_means_no_change(self):
        assert normalize_invoice_no(None) is None


@pytest.mark.integration
class TestQuickInvoiceNoSentinel:
    """POST /api/invoices/quick 与 PUT /api/invoices/{id} 对「无票」哨兵票号的显式拒绝"""

    def test_quick_rejects_sentinel_invoice_no(self, client):
        product_id = ensure_test_product()
        before = _residual_counts()
        for sentinel in ("无票", " 无票 "):
            response = client.post("/api/invoices/quick",
                                   json=_quick_in_payload(product_id, sentinel),
                                   headers=_headers())
            assert response.status_code == 422, response.text
            error = response.json()["error"]
            assert error["code"] == "VALIDATION_ERROR", error
            assert error["data"]["details"] == _SENTINEL_DETAILS
            assert "发票号码不能为『无票』" in error["message"], error
        assert _residual_counts() == before

    def test_quick_accepts_sentinel_prefixed_invoice_no(self, client):
        """含「无票」前缀的真实票号不被误伤，归一化后照常落库。

        票号带随机尾缀：发票号码在账本内唯一，固定值重复跑会撞唯一索引。
        """
        product_id = ensure_test_product()
        invoice_no = f"无票-{_uniq('WP')}"
        response = client.post("/api/invoices/quick",
                               json=_quick_in_payload(product_id, invoice_no),
                               headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no

    def test_manual_update_rejects_sentinel_invoice_no(self, client):
        """PUT 把票号改成「无票」被拒绝，原票号保持不变。"""
        invoice_no = _uniq("UPD-SENT")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        response = client.put(f"/api/invoices/{invoice_id}",
                              json={"invoice_no": "无票"}, headers=_headers())
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert error["data"]["details"] == _SENTINEL_DETAILS

        db = SessionLocal()
        try:
            stored = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).first()
            assert stored.invoice_no == invoice_no
        finally:
            db.close()
