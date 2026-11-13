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
