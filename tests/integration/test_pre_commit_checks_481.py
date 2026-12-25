"""#481 写入提交前检查（同一事务内核对受影响对象，失败整笔回滚）。

验收：
1. 正常业务全链路（采购、销售、收款、退货）提交前核对通过，不误拦；
2. 受影响对象提交前被核对，失败整笔回滚并按现有机制记录拒绝原因；
3. 嵌套操作只在最外层提交前检查一次完整结果，内层不检查；
4. 只扫受影响单据及关联记录，不跑全账（无关历史坏数据不触发拦截）；
5. 直接走 uow 的旁路写入入口同样覆盖，外层失败时内层 dispatch 写入一并回滚。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.orders._no_invoice import CreateNoInvoicePurchase
from errors import BusinessError, ErrorCode
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models import Inventory, OperationLog, PurchaseOrder, StockMove
from models_finance import AccountMove
from schemas.order import NoInvoicePurchaseCreate, NoInvoicePurchaseItem
from uow import unit_of_work
from utils import to_decimal
from utils.audit import set_audit_context

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="pre"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", retained="0", cash="0", ar="0", ap="0", items=None):
    payload = {
        "date": date_str,
        "cash_balance": cash, "bank_balance": bank, "accounts_receivable": ar,
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": ap, "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": retained,
        "force": False,
    }
    if items is not None:
        payload["items"] = [
            {"product_id": pid, "quantity": qty, "unit_cost": str(cost)}
            for pid, qty, cost in items
        ]
    resp = client.post("/api/opening-balances", json=payload, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _no_invoice_purchase(client, supplier_id, product_id, qty, unit_price,
                         date_str="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": date_str,
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price)}],
        "idempotency_key": _key("buy"),
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _no_invoice_sale(client, product_id, qty, gross_unit_price,
                     date_str="2026-06-10", customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": date_str,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": qty,
                   "gross_unit_price": str(gross_unit_price)}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _sale_return(client, sale_id, product_id, qty, date_str="2026-06-20"):
    resp = client.post(f"/api/sales/{sale_id}/return", headers=_h(), json={
        "return_date": date_str,
        "reason": "测试退货",
        "items": [{"product_id": product_id, "quantity": qty}],
    })
    assert resp.status_code == 200, resp.text
    return field(resp.json(), "entity_id") or resp.json()


def _receipt(client, sale_id, bank_id, amount, date_str="2026-06-20"):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": str(amount),
        "receipt_method": "company",
        "receipt_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _purchase_return(client, purchase_id, product_id, qty, date_str="2026-06-22"):
    resp = client.post(f"/api/purchases/{purchase_id}/return", headers=_h(), json={
        "return_date": date_str,
        "reason": "测试退货",
        "items": [{"product_id": product_id, "quantity": qty}],
    })
    assert resp.status_code == 200, resp.text
    return field(resp.json(), "entity_id") or resp.json()


def _payment(client, purchase_id, bank_id, amount, date_str="2026-06-25"):
    resp = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _purchase_command(account_id, supplier_id, product_id, qty, unit_price):
    return CreateNoInvoicePurchase(
        account_id=account_id,
        operator="user",
        data=NoInvoicePurchaseCreate(
            supplier_id=supplier_id,
            business_date=date(2026, 6, 1),
            payment_method="company",
            payment_status="unpaid",
            purpose="resale",
            items=[NoInvoicePurchaseItem(
                product_id=product_id, quantity=qty, unit_price=Decimal(unit_price),
            )],
            idempotency_key=_key("dispatch"),
        ),
    )


def _inventory_of(db, account_id, product_id):
    db.expire_all()
    return db.query(Inventory).filter(
        Inventory.account_id == account_id,
        Inventory.product_id == product_id,
    ).one()


class TestPreCommitNormalFlow:
    def test_正常业务全链路提交前核对通过(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(
            client, bank="100", inventory="100", capital="200",
            items=[(pid, 20, "5")],
        )

        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 10, "8.00")
        sale_id = _no_invoice_sale(
            client, pid, 2, "12.00", customer_id=customer_id)
        receipt_id = _receipt(client, sale_id, bank_id, "24.00")
        payment_id = _payment(client, purchase_id, bank_id, "40.00")
        _sale_return(client, sale_id, pid, 1)
        _purchase_return(client, purchase_id, pid, 1)

        assert purchase_id and sale_id and receipt_id and payment_id
        inv = _inventory_of(db, get_account_id(), pid)
        assert to_decimal(inv.quantity_l4) == Decimal("28")
        assert to_decimal(inv.total_value_l4) == Decimal("166.00")


class TestPreCommitFailureRollsBack:
    def test_提交前检查失败整笔回滚并记录拒绝原因(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        account_id = get_account_id()
        set_audit_context(db, account_id=account_id, operator="user")

        with pytest.raises(BusinessError) as exc:
            with unit_of_work(db):
                inv = _inventory_of(db, account_id, pid)
                inv.total_value_l4 = to_decimal(inv.total_value_l4) + Decimal("50")
                db.flush()

        error = exc.value
        assert error.code == ErrorCode.RULE_VIOLATION
        assert error.data["stage"] == "pre_commit"
        assert pid in error.data["affected_scope"]["products"]
        assert any(v["rule_id"] == "AS-03" for v in error.data["violations"]), error.data["violations"]
        assert "写入提交前检查未通过" in error.data["details"]

        inv = _inventory_of(db, account_id, pid)
        assert to_decimal(inv.total_value_l4) == Decimal("100.00")
        assert to_decimal(inv.quantity_l4) == Decimal("20")

        log = db.query(OperationLog).filter(
            OperationLog.entity_type == "pre_commit_check",
        ).order_by(OperationLog.id.desc()).first()
        assert log is not None
        assert log.operation == "failed"
        assert "RULE_VIOLATION" in log.detail
        assert "AS-03" in log.detail
        assert f"products=[{pid}]" in log.detail

    def test_外层uow内dispatch写入后失败整笔回滚(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        account_id = get_account_id()
        set_audit_context(db, account_id=account_id, operator="user")

        with pytest.raises(BusinessError) as exc:
            with unit_of_work(db):
                dispatch(
                    _purchase_command(account_id, supplier_id, pid, 2, "8.00"), db)
                inv = _inventory_of(db, account_id, pid)
                inv.total_value_l4 = to_decimal(inv.total_value_l4) + Decimal("50")
                db.flush()

        assert exc.value.code == ErrorCode.RULE_VIOLATION
        db.expire_all()
        assert db.query(PurchaseOrder).count() == 0
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order").count() == 0
        assert db.query(StockMove).filter(
            StockMove.source_type == "purchase_order").count() == 0
        inv = _inventory_of(db, account_id, pid)
        assert to_decimal(inv.total_value_l4) == Decimal("100.00")
        assert to_decimal(inv.quantity_l4) == Decimal("20")


class TestNestedOnlyOutermost:
    def test_嵌套dispatch只在最外层检查一次并合并范围(self, client, db, monkeypatch):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        account_id = get_account_id()
        calls = []
        from commands import pre_commit_guard
        real_enforce = pre_commit_guard.enforce_pre_commit

        def spy(database, affected, snapshot=None):
            calls.append(affected)
            return real_enforce(database, affected, snapshot=snapshot)

        monkeypatch.setattr(pre_commit_guard, "enforce_pre_commit", spy)

        with unit_of_work(db):
            set_audit_context(db, account_id=account_id, operator="user")
            dispatch(
                _purchase_command(account_id, supplier_id, pid, 2, "8.00"), db)
            dispatch(
                _purchase_command(account_id, supplier_id, pid, 3, "8.00"), db)

        assert len(calls) == 1
        assert len(calls[0]["purchase_orders"]) == 2
        assert calls[0]["products"] == [pid]
        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2
        inv = _inventory_of(db, account_id, pid)
        assert to_decimal(inv.quantity_l4) == Decimal("25")


class TestOnlyAffectedScope:
    def test_无关历史坏数据不触发检查且不跑全账(self, client, db, monkeypatch):
        h = _h()
        pid_a, _ = api_create_product(client, h, name="坏数据商品")
        pid_b, _ = api_create_product(client, h, name="正常商品")
        supplier_id, _ = api_create_supplier(client, h)
        _opening(
            client, inventory="200", capital="200",
            items=[(pid_a, 20, "5"), (pid_b, 20, "5")],
        )
        account_id = get_account_id()
        inv_a = _inventory_of(db, account_id, pid_a)
        inv_a.total_value_l4 = to_decimal(inv_a.total_value_l4) + Decimal("30")
        db.commit()

        def _forbidden(*args, **kwargs):
            raise AssertionError("提交前检查不应跑全账独立核对")

        monkeypatch.setattr(
            "services.independent_reconciliation.reconcile", _forbidden)

        calls = []
        from commands import pre_commit_guard
        real_enforce = pre_commit_guard.enforce_pre_commit

        def spy(database, affected, snapshot=None):
            calls.append(affected)
            return real_enforce(database, affected, snapshot=snapshot)

        monkeypatch.setattr(pre_commit_guard, "enforce_pre_commit", spy)

        purchase_id = _no_invoice_purchase(client, supplier_id, pid_b, 2, "8.00")

        assert len(calls) == 1
        assert calls[0]["products"] == [pid_b]
        assert calls[0]["purchase_orders"] == [purchase_id]
        assert pid_a not in calls[0]["products"]
        assert to_decimal(_inventory_of(db, account_id, pid_b).quantity_l4) == Decimal("22")
        assert to_decimal(_inventory_of(db, account_id, pid_a).total_value_l4) == Decimal("130.00")
