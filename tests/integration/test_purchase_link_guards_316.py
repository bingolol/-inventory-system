"""无票采购补票关联的两道门（#316 票面：校验同账本、供应商；round1 双轴审查 F1/F2/H1 回归）。

- F1：link_existing 补票的供应商必须与采购单供应商一致，错配 422 拒绝
  （修复前 A 供应商发票可 link 到 B 供应商的无票采购，HTTP 200）；
- F2：补账按采购单维度幂等，该采购单已有补票价税分离凭证时第二张票拒绝
  （修复前同采购可被两张票先后认证补账，产生两笔互相独立的差额调整）；
- H1：补票价税分离入账按发票业务日期加已关属期守卫（修复前无拦截）；
- round2 P2/发现6：update 路径供应商一致守卫按「名称或关联目标相对库内现值变化才重核」，
  主数据改名不误拒合法 PUT，只改名称的 PATCH 撞门；并集判据的 partner_id 通道补用例。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

import models
from commands.base import dispatch
from commands.orders import CreateInvoice
from errors import BusinessError, ErrorCode
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountPeriod, Ledger

NO_INVOICE_SUPPLEMENT = "purchase_invoice_supplement"


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _supplier(client):
    supplier_id, supplier = api_create_supplier(client, _headers())
    body = supplier.get("data", supplier)
    return supplier_id, body["name"]


def _product(client):
    product_id, _ = api_create_product(client, _headers())
    return product_id


def _no_invoice_purchase(db, client, *, supplier_id, product_id, total="1000.00"):
    """无票采购 10 件（行单价 = 总额/10）。"""
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-02-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": str(Decimal(total) / 10)}],
        "idempotency_key": f"linkguard-{uuid.uuid4().hex[:12]}",
    }, headers=_headers())
    assert response.status_code == 200, response.text
    db.expire_all()
    return db.query(models.PurchaseOrder).order_by(
        models.PurchaseOrder.id.desc()).first().id


def _link_invoice(client, *, supplier_name, product_id, total,
                  order_id, invoice_type="special", issue_date="2026-02-03"):
    """link_existing 进项发票（0 税率、单行 10 件，认证状态随请求体）。"""
    invoice_no = f"LG-{uuid.uuid4().hex[:10].upper()}"
    response = client.post("/api/invoices/quick", json={
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": invoice_type,
        "tax_rate": "0",
        "amount_with_tax": total,
        "tax_amount": "0",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "本账本",
        "issue_date": issue_date,
        "is_red_invoice": False,
        "certification_status": "n_a",
        "purchase_order_action": "link_existing",
        "related_order_id": order_id,
        "related_order_type": "purchase_order",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": str(Decimal(total) / 10), "tax_rate": "0"}],
    }, headers=_headers())
    return invoice_no, response


def _error_code(response):
    body = response.json()
    for container in ("error", "detail"):
        payload = body.get(container)
        if isinstance(payload, dict) and payload.get("code"):
            return payload["code"]
    entity = body.get("entity") or {}
    if isinstance(entity, dict) and (entity.get("error") or {}).get("code"):
        return entity["error"]["code"]
    return None


def _supplement_moves(db, product_id):
    """本商品的价值调整流水；类内共享库，计数必须按本用例的产物过滤。"""
    return db.query(models.StockMove).filter(
        models.StockMove.source_type == NO_INVOICE_SUPPLEMENT,
        models.StockMove.product_id == product_id).all()


def _supplement_vouchers(db, order_id):
    """挂在本采购单上的发票名下的补账凭证；类内共享库，计数按本用例的采购单过滤。"""
    invoice_ids = [row[0] for row in db.query(models.Invoice.id).filter(
        models.Invoice.related_order_type == "purchase_order",
        models.Invoice.related_order_id == order_id).all()]
    if not invoice_ids:
        return []
    return db.query(AccountMove).filter(
        AccountMove.source_type == NO_INVOICE_SUPPLEMENT,
        AccountMove.source_id.in_(invoice_ids)).all()


class TestSupplierMismatchGuard:
    """F1：link_existing 的供应商一致校验。"""

    def test_mismatched_supplier_link_rejected(self, client, db):
        supplier_b_id, supplier_b_name = _supplier(client)
        supplier_a_id, supplier_a_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_b_id,
                                        product_id=product_id)

        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_a_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert response.status_code == 422, response.text
        assert _error_code(response) == "INVOICE_LINK_SUPPLIER_MISMATCH"

        # 错配关联不落库：整事务回滚，发票不存在、无关联、无差额登记、无补账
        db.expire_all()
        assert db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice_no).count() == 0
        assert db.query(models.PurchaseInvoiceDiscrepancy).filter(
            models.PurchaseInvoiceDiscrepancy.purchase_order_id == order_id).count() == 0
        assert _supplement_vouchers(db, order_id) == []
        assert _supplement_moves(db, product_id) == []

    def test_unregistered_counterparty_rejected(self, client, db):
        """对方名称解析不出供应商且无 confirmed_business：无法确认一致，显式拒绝。"""
        supplier_id, _ = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)

        _, response = _link_invoice(
            client, supplier_name="未登记供应商名称", product_id=product_id,
            total="1000.00", order_id=order_id)
        assert response.status_code == 422, response.text
        assert _error_code(response) == "INVOICE_LINK_SUPPLIER_MISMATCH"

    def test_matching_supplier_link_still_ok(self, client, db):
        """同名供应商补票照常关联：校验不误伤合法链路。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)

        _, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1000.00", order_id=order_id)
        assert response.status_code == 200, response.text
        db.expire_all()
        invoice = db.query(models.Invoice).order_by(models.Invoice.id.desc()).first()
        assert invoice.related_order_id == order_id


class TestSecondSupplementGuard:
    """F2：同一无票采购只允许一次补账。"""

    def test_second_link_after_supplement_rejected(self, client, db):
        """首张票已认证补账后，第二张票 link 同一采购单被拒（verify round1 复现形状）。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)

        invoice1_no, response1 = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert response1.status_code == 200, response1.text
        cert1 = client.post(f"/api/invoices/{_invoice_id(db, invoice1_no)}/certify",
                            json={"certification_date": "2026-02-03"}, headers=_headers())
        assert cert1.status_code == 200, cert1.text
        db.expire_all()
        assert len(_supplement_vouchers(db, order_id)) == 1

        invoice2_no, response2 = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="950.00", order_id=order_id)
        assert response2.status_code == 422, response2.text
        assert _error_code(response2) == "PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED"

        # 第二张票整体回滚：不落库、不产生第二笔补账凭证与价值调整流水
        db.expire_all()
        assert db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice2_no).count() == 0
        assert len(_supplement_vouchers(db, order_id)) == 1
        moves = _supplement_moves(db, product_id)
        assert len(moves) == 1
        assert Decimal(str(moves[0].total_cost_l2)) == Decimal("100.00")

    def test_second_certify_after_both_linked_rejected(self, client, db):
        """两张票都在补账前关联：首张认证补账后，第二张认证被兜底检查拦下。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)

        invoice1_no, response1 = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert response1.status_code == 200, response1.text
        invoice2_no, response2 = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1050.00", order_id=order_id)
        assert response2.status_code == 200, response2.text

        cert1 = client.post(f"/api/invoices/{_invoice_id(db, invoice1_no)}/certify",
                            json={"certification_date": "2026-02-03"}, headers=_headers())
        assert cert1.status_code == 200, cert1.text

        cert2 = client.post(f"/api/invoices/{_invoice_id(db, invoice2_no)}/certify",
                            json={"certification_date": "2026-02-04"}, headers=_headers())
        assert cert2.status_code == 422, cert2.text
        assert _error_code(cert2) == "PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED"

        db.expire_all()
        assert len(_supplement_vouchers(db, order_id)) == 1
        assert len(_supplement_moves(db, product_id)) == 1
        # 第二张票的认证在事务里被回滚，认证状态不落库
        invoice2 = db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice2_no).one()
        assert invoice2.certification_status_l3 != "certified"


class TestClosedPeriodSupplementGuard:
    """H1：补票价税分离入账的已关属期守卫。"""

    def test_supplement_in_closed_period_rejected(self, client, db):
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)

        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert response.status_code == 200, response.text

        # 构造已月结属期：发票业务日期 2026-02-03 落在 2026-02
        ledger = db.query(Ledger).first()
        db.add(AccountPeriod(
            ledger_id=ledger.id, name="2026-02",
            date_start=date(2026, 2, 1), date_end=date(2026, 2, 28),
            state="closed",
        ))
        db.commit()

        cert = client.post(f"/api/invoices/{_invoice_id(db, invoice_no)}/certify",
                           json={"certification_date": "2026-02-03"}, headers=_headers())
        assert cert.status_code == 409, cert.text
        assert _error_code(cert) == "PERIOD_CLOSED"

        # 认证事务整体回滚：无认证状态、无补账凭证、无价值调整流水
        db.expire_all()
        invoice = db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice_no).one()
        assert invoice.certification_status_l3 != "certified"
        assert _supplement_vouchers(db, order_id) == []
        assert _supplement_moves(db, product_id) == []


class TestUpdatePathSupplierGuard:
    """round2 P2/发现6：update 路径的供应商一致守卫按「变化才重核」。

    修复前的两种错误：供应商主数据改名后，已合法关联发票携带 related_order_id 的任何
    PUT 都被 422 误拒；已 link 发票单独 PUT 改 counterparty_name 完全绕开重核，
    错配关系可经 PATCH 建立。
    """

    def test_put_with_same_link_before_rename_passes(self, client, db):
        """改名前 PUT(related_order_id 同值 + notes)：同值重传不是关联变更，放行。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1000.00", order_id=order_id)
        assert response.status_code == 200, response.text
        invoice_id = _invoice_id(db, invoice_no)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_id": order_id, "related_order_type": "purchase_order",
            "notes": "改名前对照更新",
        }, headers=_headers())
        assert put.status_code == 200, put.text

    def test_put_with_same_link_after_supplier_rename_passes(self, client, db):
        """改名后 PUT(related_order_id 同值) 放行：发票侧名称未变，不重核供应商一致。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1000.00", order_id=order_id)
        assert response.status_code == 200, response.text
        invoice_id = _invoice_id(db, invoice_no)

        rename = client.put(f"/api/suppliers/{supplier_id}",
                            json={"name": supplier_name + "改名"}, headers=_headers())
        assert rename.status_code == 200, rename.text

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_id": order_id, "related_order_type": "purchase_order",
            "notes": "改名后更新",
        }, headers=_headers())
        assert put.status_code == 200, put.text
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.related_order_id == order_id
        assert invoice.counterparty_name == supplier_name
        assert invoice.notes == "改名后更新"

    def test_put_counterparty_change_on_linked_invoice_rejected(self, client, db):
        """已 link 发票单独 PUT 改 counterparty_name 被拒：名称变了必须重核，
        错配关系不能经 PATCH 建立。"""
        supplier_id, supplier_name = _supplier(client)
        _, other_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1000.00", order_id=order_id)
        assert response.status_code == 200, response.text
        invoice_id = _invoice_id(db, invoice_no)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "counterparty_name": other_name,
        }, headers=_headers())
        assert put.status_code == 422, put.text
        assert _error_code(put) == "INVOICE_LINK_SUPPLIER_MISMATCH"

        # 拒绝整事务回滚：发票侧名称保持原值，关联不动
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.counterparty_name == supplier_name
        assert invoice.related_order_id == order_id


class TestUpdatePathTypeFlipGuard:
    """round3 R3-1 / #331 条目4：update 重核判据补 related_order_type。

    修复前 type-only PUT（不传 related_order_id）绕开供应商一致门：sale_order 翻成
    purchase_order、id 沿用旧值撞号，错配采购关联零门建立（round3 A 档复现，
    脚本 .scratch/verify-round3/verify_r3_1_type_only.py）。收进 validate_link_target
    单一入口后，关联目标 = related_order_type + related_order_id 成对，type 翻转
    同属关联目标变化，必须重核供应商一致。
    """

    def _bare_in_invoice(self, client, supplier_name):
        """不带关联的裸进项发票（round3 复现脚本同形态）。"""
        invoice_no = f"R3TF-{uuid.uuid4().hex[:10].upper()}"
        response = client.post("/api/invoices", json={
            "certification_status": "n_a", "is_red_invoice": False,
            "invoice_no": invoice_no,
            "direction": "in", "invoice_type": "special",
            "tax_rate": "0.01", "amount_without_tax": "100.00",
            "tax_amount": "1.00", "amount_with_tax": "101.00",
            "counterparty_name": supplier_name,
            "issue_date": "2026-09-20",
        }, headers=_headers())
        assert response.status_code == 200, response.text
        return invoice_no

    def _link_as_sale_order(self, db, invoice_id, order_id):
        """撞号前提：库内发票已按 sale_order 关联到与采购单同号的 id（round3 蓝本：
        两表各自自增 id 撞号，type-only PUT 合成对 (purchase_order, 旧 sale id) 恰好
        指向真实采购单）。这里用 ORM 直设关联，不依赖自增序号的自然撞号。"""
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        invoice.related_order_type = "sale_order"
        invoice.related_order_id = order_id
        db.commit()

    def test_type_only_flip_to_mismatched_purchase_rejected(self, client, db):
        """只改 related_order_type 翻成采购单：关联目标变化必须重核供应商一致，
        错配（发票侧 S ≠ 采购单供应商 P）422 拒绝，事务回滚关联不变。"""
        supplier_p_id, supplier_p_name = _supplier(client)
        _, supplier_s_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_p_id,
                                        product_id=product_id)
        invoice_no = self._bare_in_invoice(client, supplier_s_name)
        invoice_id = _invoice_id(db, invoice_no)
        self._link_as_sale_order(db, invoice_id, order_id)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 422, put.text
        assert _error_code(put) == "INVOICE_LINK_SUPPLIER_MISMATCH"

        # 拒绝整事务回滚：type 翻转不落库，关联保持 sale_order 形状
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.related_order_type == "sale_order"
        assert invoice.related_order_id == order_id

    def test_type_only_flip_with_matching_supplier_passes(self, client, db):
        """type 翻转本身不是错：发票侧名称与采购单供应商一致时，翻转放行。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no = self._bare_in_invoice(client, supplier_name)
        invoice_id = _invoice_id(db, invoice_no)
        self._link_as_sale_order(db, invoice_id, order_id)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 200, put.text
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.related_order_type == "purchase_order"
        assert invoice.related_order_id == order_id

    def test_same_id_type_flip_to_mismatched_purchase_rejected(self, client, db):
        """同族变体（round3 源码推演 → 本钉子行为级钉死）：PUT 带同值 related_order_id
        + 新 related_order_type（sale_order/1 → purchase_order/1）——旧判据只比 id、
        id 同值不重核供应商一致；关联目标成对判据下 type 变化即重核，错配 422。"""
        supplier_p_id, supplier_p_name = _supplier(client)
        _, supplier_s_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_p_id,
                                        product_id=product_id)
        invoice_no = self._bare_in_invoice(client, supplier_s_name)
        invoice_id = _invoice_id(db, invoice_no)
        self._link_as_sale_order(db, invoice_id, order_id)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_id": order_id,
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 422, put.text
        assert _error_code(put) == "INVOICE_LINK_SUPPLIER_MISMATCH"

        # 拒绝整事务回滚：关联保持 sale_order 形状
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.related_order_type == "sale_order"
        assert invoice.related_order_id == order_id

    def test_type_only_flip_without_id_collision_blocked_by_target_check(self, client, db):
        """不撞号时（合成对指向不存在的采购单）先被目标存在性校验拦下：
        type-only 并非无条件畅通，撞号才是绕到供应商门的前提（round3 对照）。"""
        supplier_p_id, _ = _supplier(client)
        _, supplier_s_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_p_id,
                                        product_id=product_id)
        invoice_no = self._bare_in_invoice(client, supplier_s_name)
        invoice_id = _invoice_id(db, invoice_no)
        # 关联到采购单号 +1 的 id：采购表没有这个 id，合成对目标不存在
        self._link_as_sale_order(db, invoice_id, order_id + 1)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 404, put.text
        assert _error_code(put) == "ORDER_NOT_FOUND"
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert invoice.related_order_type == "sale_order"


class TestUpdatePathTypeFlipSupplementGate:
    """round4 发现1（A 档复现）：type 翻转即新建采购关联，单次补账门与差额登记
    必须与供应商一致门同跑——purchase_gates 只认 related_order_id 时，type-only
    PUT 绕开两道门：已补账采购单可被第二张补票关联（违背 F2 口径）、金额不一致
    不登记差额。修复后 purchase_gates 并入 related_target_changed。
    """

    def _sale_linked_bare_invoice(self, db, client, supplier_name, order_id):
        """不带关联的裸进项发票，ORM 直设 sale_order 关联到与采购单撞号的 id
        （round3 复现脚本同形态：两表各自自增，type-only PUT 合成对恰好指向真实采购单）。"""
        invoice_no = f"R4SG-{uuid.uuid4().hex[:10].upper()}"
        response = client.post("/api/invoices", json={
            "certification_status": "n_a", "is_red_invoice": False,
            "invoice_no": invoice_no,
            "direction": "in", "invoice_type": "special",
            "tax_rate": "0.01", "amount_without_tax": "100.00",
            "tax_amount": "1.00", "amount_with_tax": "101.00",
            "counterparty_name": supplier_name,
            "issue_date": "2026-09-20",
        }, headers=_headers())
        assert response.status_code == 200, response.text
        invoice_id = _invoice_id(db, invoice_no)
        db.expire_all()
        invoice = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        invoice.related_order_type = "sale_order"
        invoice.related_order_id = order_id
        db.commit()
        return invoice_id

    def test_type_only_flip_onto_supplemented_purchase_rejected(self, client, db):
        """type-only 翻转撞单次补账门：采购单已被首张票认证补账，第二张补票的
        关联（哪怕只翻 type 不带 id）422 PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        linked_no, linked_resp = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert linked_resp.status_code == 200, linked_resp.text
        cert = client.post(f"/api/invoices/{_invoice_id(db, linked_no)}/certify",
                           json={"certification_date": "2026-02-03"}, headers=_headers())
        assert cert.status_code == 200, cert.text
        invoice_id = self._sale_linked_bare_invoice(db, client, supplier_name, order_id)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 422, put.text
        assert _error_code(put) == "PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED"

    def test_type_only_flip_amount_mismatch_registers_discrepancy(self, client, db):
        """type-only 翻转且采购单未补账：门跑差额登记——发票 101 vs 采购 1000，
        pending 差额行必须落库（修复前 purchase_gates 被跳过，0 行）。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_id = self._sale_linked_bare_invoice(db, client, supplier_name, order_id)

        put = client.put(f"/api/invoices/{invoice_id}", json={
            "related_order_type": "purchase_order",
        }, headers=_headers())
        assert put.status_code == 200, put.text
        db.expire_all()
        row = db.query(models.PurchaseInvoiceDiscrepancy).filter(
            models.PurchaseInvoiceDiscrepancy.invoice_id == invoice_id,
            models.PurchaseInvoiceDiscrepancy.purchase_order_id == order_id,
        ).one()
        assert row.status == "pending"
        assert row.difference_l1 == Decimal("-899.00")


class TestSupplierMatchViaPartnerId:
    """round2 发现3：名称∪confirmed_business.partner_id 并集判据在 link_existing 的用例。

    confirmed_business 只在命令层可达（HTTP 发票入口不透传该字段），
    按命令级 dispatch 构造，与 test_purchase_invoice_discrepancy_316.py 的
    auto_create partner_id 用例同款。
    """

    def _link_cmd(self, *, invoice_no, counterparty_name, product_id, order_id,
                  partner_id):
        return CreateInvoice(
            account_id=get_account_id(), operator="user",
            invoice_no=invoice_no, direction="in", invoice_type="special",
            tax_rate=Decimal("0.00"), amount_without_tax=Decimal("1000.00"),
            tax_amount=Decimal("0.00"), amount_with_tax=Decimal("1000.00"),
            counterparty_name=counterparty_name, seller_name=counterparty_name,
            buyer_name="本账本", issue_date="2026-02-03",
            items=[{"product_id": product_id, "quantity": 10,
                    "unit_price": "100.00", "tax_rate": "0.00"}],
            purchase_order_action="link_existing",
            related_order_id=order_id, related_order_type="purchase_order",
            payment_method="company",
            confirmed_business={"partner_id": partner_id},
            certification_status="n_a",
        )

    def test_partner_id_matching_supplier_link_passes(self, client, db):
        """票面对手方解析不出采购单供应商，partner_id 指向正确供应商：并集命中放行。"""
        supplier_id, _ = _supplier(client)
        _, other_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no = f"LG-PID-{uuid.uuid4().hex[:10].upper()}"

        invoice = dispatch(self._link_cmd(
            invoice_no=invoice_no, counterparty_name=other_name,
            product_id=product_id, order_id=order_id, partner_id=supplier_id), db)
        assert invoice.related_order_id == order_id

    def test_partner_id_mismatched_supplier_link_rejected(self, client, db):
        """票面对手方与 partner_id 都解析不出采购单供应商：422 拒绝，不落关联。"""
        supplier_id, _ = _supplier(client)
        _, other_name = _supplier(client)
        third_id, _ = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no = f"LG-PID-{uuid.uuid4().hex[:10].upper()}"

        with pytest.raises(BusinessError) as excinfo:
            dispatch(self._link_cmd(
                invoice_no=invoice_no, counterparty_name=other_name,
                product_id=product_id, order_id=order_id, partner_id=third_id), db)
        assert excinfo.value.code == ErrorCode.INVOICE_LINK_SUPPLIER_MISMATCH

        db.rollback()
        db.expire_all()
        assert db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice_no).count() == 0


def _invoice_id(db, invoice_no: str) -> int:
    db.expire_all()
    invoice = db.query(models.Invoice).filter(
        models.Invoice.invoice_no == invoice_no).one()
    return invoice.id


class TestSupplementPurchaseRefDBGuard:
    """#331 条目3：补账凭证落采购单引用列，一单一补账由 DB 部分唯一索引兜底。

    应用层判据（supplement_voucher_invoice 的 query-then-insert）在并发交错时可能
    两边同时查空；purchase_order_ref + (source_type, purchase_order_ref) 部分唯一
    索引把第二笔拦在 DB 层。冲红凭证不带引用列，不受索引限制。
    """

    def _certified_supplement(self, client, db):
        """走真实链路造一张已补账凭证：无票采购 + 认证补票 → 价税分离入账。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        order_id = _no_invoice_purchase(db, client, supplier_id=supplier_id,
                                        product_id=product_id)
        invoice_no, response = _link_invoice(
            client, supplier_name=supplier_name, product_id=product_id,
            total="1100.00", order_id=order_id)
        assert response.status_code == 200, response.text
        cert = client.post(f"/api/invoices/{_invoice_id(db, invoice_no)}/certify",
                           json={"certification_date": "2026-02-03"}, headers=_headers())
        assert cert.status_code == 200, cert.text
        db.expire_all()
        return order_id, _supplement_vouchers(db, order_id)

    def test_supplement_voucher_stamps_purchase_order_ref(self, client, db):
        order_id, vouchers = self._certified_supplement(client, db)
        assert len(vouchers) == 1
        assert vouchers[0].purchase_order_ref == order_id
        # 引用列只落在补账凭证上：同库其他凭证（采购凭证等）保持 NULL
        stamped = db.query(AccountMove).filter(
            AccountMove.purchase_order_ref.isnot(None)).all()
        assert [m.id for m in stamped] == [vouchers[0].id]

    def test_second_supplement_ref_rejected_at_db_level(self, client, db):
        """顺序双写（绕过应用层 query-then-insert 的并发交错等价形状）：
        同 (source_type, purchase_order_ref) 第二行被部分唯一索引拒绝。"""
        order_id, vouchers = self._certified_supplement(client, db)
        assert len(vouchers) == 1
        first = vouchers[0]

        ghost = AccountMove(
            ledger_id=first.ledger_id, name="DB-兜底演练", move_type=first.move_type,
            date_l1=first.date_l1, state="posted",
            source_type=NO_INVOICE_SUPPLEMENT, source_id=first.source_id + 1000000,
            purchase_order_ref=order_id,
        )
        db.add(ghost)
        with pytest.raises(IntegrityError) as exc:
            db.flush()
        # SQLite 部分唯一索引报错不带索引名，按冲突列定位到本索引
        assert "UNIQUE constraint failed" in str(exc.value)
        assert ("account_moves.source_type, account_moves.purchase_order_ref"
                in str(exc.value))
        db.rollback()
        db.expire_all()
        assert len(_supplement_vouchers(db, order_id)) == 1

    def test_reversal_voucher_without_ref_allowed(self, client, db):
        """冲红凭证由 reverse_journal 自建 source、不带采购单引用：NULL 不受索引约束。"""
        _, vouchers = self._certified_supplement(client, db)
        first = vouchers[0]
        reversal = AccountMove(
            ledger_id=first.ledger_id, name="冲红演练", move_type=first.move_type,
            date_l1=first.date_l1, state="posted",
            source_type=NO_INVOICE_SUPPLEMENT, source_id=first.source_id,
            is_reversal=True,
        )
        db.add(reversal)
        db.flush()
        db.expire_all()
        row = db.query(AccountMove).filter(AccountMove.id == reversal.id).one()
        assert row.is_reversal is True
        assert row.purchase_order_ref is None
        db.rollback()
