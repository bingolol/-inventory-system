"""无票采购后补发票差额显式登记（#316 P0-2）

口径：link_existing 只建立关联不做账务；发票含税合计与采购单含税总额不一致时
落差额登记行（difference = 发票 − 采购）并自动派生业务待办，金额一致不登记；
同一（发票, 采购单）重复触发登记路径幂等，不出第二条行；处理走待办决定机制
resolve_invoice_discrepancy——差异行置 resolved 后待办消失并留双重审计
（TodoDecision + OperationLog），处理动作本身走调整凭证或红冲重录等既有命令，
系统不自动调账。

附带项（#316 验收发现）：auto_create 守卫的候选供应商取 counterparty_name 与
confirmed_business['partner_id'] 两条解析的并集——自动生单在 confirmed_business
存在时用 partner_id 当供应商，只按票面名称匹配会漏掉 partner 侧的无票采购单。

用例统一用税额 0 的普通发票：不含税=含税，入库成本无价税分离歧义。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.orders import CreateInvoice
from errors import BusinessError, ErrorCode
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from test_support.auth import TEST_ADMIN_USERNAME
from test_support.command_session import signed_in
from models import Inventory, Invoice, OperationLog, PurchaseInvoiceDiscrepancy, PurchaseOrder
from models_finance import AccountMove
from models_todos import TodoDecision

def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _key():
    return f"no-invoice-{uuid.uuid4().hex[:12]}"


def _post_no_invoice(client, **overrides):
    payload = {
        "supplier_id": overrides.pop("supplier_id"),
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": overrides.pop("items"),
        "idempotency_key": overrides.pop("idempotency_key", _key()),
    }
    payload.update(overrides)
    return client.post("/api/purchases/no-invoice", json=payload, headers=_headers())


def _supplier(client):
    supplier_id, supplier = api_create_supplier(client, _headers())
    # 响应是 OperationResult 包装：{success, entity_id, data: {name, ...}}
    name = supplier["data"]["name"] if "data" in supplier else supplier["name"]
    return supplier_id, name


def _product(client):
    product_id, _ = api_create_product(client, _headers())
    return product_id


def _post_invoice_link_existing(client, *, counterparty_name, product_id, unit_price,
                                related_order_id, issue_date="2026-06-01"):
    """link_existing 关联既有采购单的进项发票（0 税、单行 10 件）。"""
    amount = (Decimal(unit_price) * 10).quantize(Decimal("0.01"))
    payload = {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-DISC-{uuid.uuid4().hex[:8]}",
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": str(amount),
        "tax_amount": "0.00",
        "tax_rate": "0.00",
        "counterparty_name": counterparty_name,
        "seller_name": counterparty_name,
        "buyer_name": "本账本",
        "issue_date": issue_date,
        "purchase_order_action": "link_existing",
        "related_order_id": related_order_id,
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": unit_price, "tax_rate": "0.00"}],
    }
    return client.post("/api/invoices/quick", json=payload, headers=_headers())


def _todos(client, as_of=None):
    day = as_of or date.today().isoformat()
    resp = client.get("/api/business-todos", params={"as_of": day}, headers=_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def _discrepancy_rows(db):
    return db.query(PurchaseInvoiceDiscrepancy).filter(
        PurchaseInvoiceDiscrepancy.account_id == get_account_id(),
    ).all()


class TestDiscrepancyRegistered:
    def test_mismatch_registers_row_todo_and_touches_nothing_else(self, client, db):
        """发票 1212 vs 采购 1000：差异行 + 待办出现，库存/凭证/采购金额全部不变。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]
        db.expire_all()
        move_count = db.query(AccountMove).count()

        resp2 = _post_invoice_link_existing(
            client, counterparty_name=supplier_name, product_id=product_id,
            unit_price="121.20", related_order_id=order_id)
        assert resp2.status_code == 200, resp2.text
        invoice_id = resp2.json()["entity_id"]

        db.expire_all()
        rows = _discrepancy_rows(db)
        assert len(rows) == 1
        row = rows[0]
        assert row.invoice_id == invoice_id
        assert row.purchase_order_id == order_id
        assert row.invoice_total_l1 == Decimal("1212.00")
        assert row.purchase_total_l1 == Decimal("1000.00")
        assert row.difference_l1 == Decimal("212.00")
        assert row.status == "pending"
        assert row.resolved_by is None
        assert row.resolved_at is None

        tasks = _todos(client)
        task = next(t for t in tasks if t["key"] == f"invoice_discrepancy:{row.id}")
        assert task["kind"] == "invoice_discrepancy"
        assert task["title"] == f"采购单 #{order_id} · 后补发票差额未处理"
        assert "1212.00" in task["reason"]
        assert "1000.00" in task["reason"]
        assert "212.00" in task["reason"]
        assert task["status"] == "pending_confirmation"
        assert task["source"]["discrepancy_id"] == row.id
        assert task["source"]["invoice_id"] == invoice_id
        assert task["source"]["purchase_order_id"] == order_id
        assert task["source"]["invoice_total"] == "1212.00"
        assert task["source"]["purchase_total"] == "1000.00"
        assert task["source"]["difference"] == "212.00"

        # 登记只记录差额：库存、凭证、采购金额全部不动
        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 10
        assert inventory.total_value_l4 == Decimal("1000.00")
        order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).one()
        assert order.total_price_l1 == Decimal("1000.00")
        assert db.query(AccountMove).count() == move_count


class TestEqualAmountNoRegistration:
    def test_equal_amount_no_row_no_todo(self, client, db):
        """发票 1000 = 采购 1000：不落差异行，待办不出现该项。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        resp2 = _post_invoice_link_existing(
            client, counterparty_name=supplier_name, product_id=product_id,
            unit_price="100.00", related_order_id=order_id)
        assert resp2.status_code == 200, resp2.text

        db.expire_all()
        assert _discrepancy_rows(db) == []
        assert not any(t["kind"] == "invoice_discrepancy" for t in _todos(client))


class TestRegistrationIdempotent:
    def test_repeat_trigger_keeps_single_row(self, client, db):
        """同一发票与采购单重复触发登记路径（更新重申关联）：不出第二条行。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        resp2 = _post_invoice_link_existing(
            client, counterparty_name=supplier_name, product_id=product_id,
            unit_price="121.20", related_order_id=order_id)
        assert resp2.status_code == 200, resp2.text
        invoice_id = resp2.json()["entity_id"]

        # 再次应用同一关联（UpdateInvoice 的 related_order_id 应用点）
        update = client.put(f"/api/invoices/{invoice_id}",
                            json={"related_order_id": order_id}, headers=_headers())
        assert update.status_code == 409, update.text
        assert update.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"

        db.expire_all()
        rows = _discrepancy_rows(db)
        assert len(rows) == 1, "重复触发登记路径不得产生第二条差异行"
        assert rows[0].difference_l1 == Decimal("212.00")

class TestUpdatePathRegisters:
    def test_relink_via_update_cannot_change_original_discrepancy(self, client, db):
        """已确认发票禁止改挂另一张采购单，保留原单差异，不能生成第二条差异。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp_a = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp_a.status_code == 200, resp_a.text
        order_a = resp_a.json()["data"]["purchase_id"]
        resp_b = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp_b.status_code == 200, resp_b.text
        order_b = resp_b.json()["data"]["purchase_id"]
        assert order_b != order_a

        resp2 = _post_invoice_link_existing(
            client, counterparty_name=supplier_name, product_id=product_id,
            unit_price="121.20", related_order_id=order_a)
        assert resp2.status_code == 200, resp2.text
        invoice_id = resp2.json()["entity_id"]

        db.expire_all()
        rows = _discrepancy_rows(db)
        assert [(r.purchase_order_id) for r in rows] == [order_a], "创建路径先登记 pair(invoice,A)"

        update = client.put(f"/api/invoices/{invoice_id}",
                            json={"related_order_id": order_b}, headers=_headers())
        assert update.status_code == 409, update.text
        assert update.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"

        db.expire_all()
        rows = _discrepancy_rows(db)
        assert [r.purchase_order_id for r in rows] == [order_a]
        assert all(r.invoice_id == invoice_id for r in rows)
        assert all(r.difference_l1 == Decimal("212.00") for r in rows)


class TestResolveViaTodoDecision:
    def test_resolve_marks_row_and_removes_todo_with_audit(self, client, db):
        """走待办决定机制标记已处理：行 resolved + 待办消失 + 决定与操作双重留痕。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        resp2 = _post_invoice_link_existing(
            client, counterparty_name=supplier_name, product_id=product_id,
            unit_price="121.20", related_order_id=order_id)
        assert resp2.status_code == 200, resp2.text

        db.expire_all()
        row = _discrepancy_rows(db)[0]
        task_key = f"invoice_discrepancy:{row.id}"
        as_of = row.created_at.date().isoformat()
        task = next(t for t in _todos(client, as_of) if t["key"] == task_key)

        saved = client.post("/api/business-todos/decision", json={
            "key": task_key, "as_of": as_of,
            "expected_fingerprint": task["fingerprint"],
            "expected_revision": task["decision_revision"],
            "action": "resolve_invoice_discrepancy",
            "reason": "差额已按调整凭证处理，成本口径已人工决定",
        }, headers=_headers())
        assert saved.status_code == 200, saved.text
        assert not any(t["key"] == task_key for t in saved.json()["items"])
        assert not any(t["key"] == task_key for t in _todos(client, as_of)), "标记已处理后待办不再出现"

        db.expire_all()
        resolved = db.query(PurchaseInvoiceDiscrepancy).filter(
            PurchaseInvoiceDiscrepancy.id == row.id).one()
        assert resolved.status == "resolved"
        assert resolved.resolved_by == TEST_ADMIN_USERNAME
        assert resolved.resolved_at is not None

        decision = db.query(TodoDecision).filter(
            TodoDecision.account_id == get_account_id(),
            TodoDecision.task_key == task_key,
        ).one()
        assert decision.payload["action"] == "resolve_invoice_discrepancy"

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == get_account_id(),
            OperationLog.entity_type == "purchase_invoice_discrepancy",
            OperationLog.entity_id == row.id,
            OperationLog.operation == "update",
        ).all()
        assert len(audit) == 1, "标记已处理必须留操作审计"
        assert "标记已处理" in audit[0].detail


class TestGuardConfirmedBusinessPartner:
    def test_partner_side_no_invoice_purchase_blocks_auto_create(self, client, db):
        """无票采购挂供应商 X，发票票面对手方 Y + confirmed_business.partner_id=X：
        守卫按并集匹配命中 X 的无票采购，拒绝 auto_create。"""
        supplier_x_id, _ = _supplier(client)
        _, counterparty_y_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_x_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]
        db.expire_all()

        cmd = CreateInvoice(
            account_id=get_account_id(), operator=TEST_ADMIN_USERNAME,
            invoice_no=f"INV-CB-{uuid.uuid4().hex[:8]}",
            direction="in", invoice_type="ordinary",
            tax_rate="0.00", amount_without_tax="1000.00",
            tax_amount="0.00", amount_with_tax="1000.00",
            counterparty_name=counterparty_y_name, seller_name=counterparty_y_name,
            buyer_name="本账本",
            issue_date="2026-06-01", business_date="2026-06-01",
            items=[{"product_id": product_id, "quantity": 10,
                    "unit_price": "100.00", "tax_rate": "0.00"}],
            purchase_order_action="auto_create",
            payment_method="company",
            confirmed_business={"partner_id": supplier_x_id, "purpose": "resale",
                                "tax_amount": "0.00", "input_tax_deducted": False},
            certification_status="n_a",
        )
        with signed_in(db, get_account_id()), pytest.raises(BusinessError) as excinfo:
            dispatch(cmd, db)
        assert excinfo.value.code == ErrorCode.PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH
        assert str(order_id) in excinfo.value.data["matched_order_ids"]

        db.rollback()
        db.expire_all()
        assert db.query(Invoice).count() == 0, "命中拒绝不得创建发票"
        assert db.query(PurchaseOrder).count() == 1, "命中拒绝不得新建采购单"
        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 10
        assert inventory.total_value_l4 == Decimal("1000.00")
