"""#495 错账追踪 A：跨月保留旧差异，连续跳过与同项转待核都不能把旧错放行。

两个已复现的误放行：
1. 6 月客户错挂 202 元，7 月丙客户挂发票收款导致分客户核对整体跳过，8 月无业务；
   修复前 8 月把旧错当作已更正并放行月结；
2. 6 月存货总账多记 20 元，7 月另一张采购单缺抵扣状态转为待核；
   修复前 7 月同时出现待核和已更正并放行月结。

只读检查不改业务数据；月结仍按现有放行条件阻断。
"""
import uuid

import pytest

from account_codes import INVENTORY_GOODS, PAID_IN_CAPITAL
from factories import api_create_customer, api_create_product, api_create_supplier
from models import Inventory, PurchaseOrder, SaleOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from test_support.reconciliation_fixtures import _h
from tests.integration import test_invoice_linked_receipt_order_received_r3 as linked
from tests.integration import test_sale_items_edit as sale
from tests.integration.test_voucher_taxpayer_identity import (
    _create_intake,
    _run_intake_business,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _replay(client, month):
    resp = client.get("/api/accounting/history-replay", headers=_h(), params={
        "start_month": month, "end_month": month,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _reconcile(client, day):
    resp = client.get("/api/accounting/independent-reconciliation", headers=_h(),
                      params={"as_of": day})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _preview(client, month):
    resp = client.get("/api/finance/month-close/preview", headers=_h(),
                      params={"period": month})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _close(client, month):
    return client.post("/api/finance/month-close", headers=_h(),
                       json={"period": month, "require_confirm": True})


def _inject_inventory_overstatement(db, amount=20):
    """构造一张无库存实物流的借贷相等历史错账：总账存货多记、权益同步虚增。"""
    purchase_voucher = db.query(AccountMove).filter_by(source_type="purchase_order").first()
    assert purchase_voucher is not None
    move = AccountMove(
        ledger_id=purchase_voucher.ledger_id, journal_id=purchase_voucher.journal_id,
        name="TEST-20", move_type="entry", date_l1=purchase_voucher.date_l1,
        state="draft", source_type="manual", source_id=3506,
        amount_total_l2=amount, amount_untaxed_l2=amount, amount_tax_l2=0,
        is_reversal=False,
    )
    db.add(move)
    db.flush()
    for code, debit, credit in ((INVENTORY_GOODS, amount, 0), (PAID_IN_CAPITAL, 0, amount)):
        account = db.query(LedgerAccount).filter_by(
            ledger_id=purchase_voucher.ledger_id, code=code).one()
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=account.id,
            debit_l2=debit, credit_l2=credit, name="测试错账"))
    db.flush()
    move.state = "posted"
    db.commit()


def _july_purchase_missing_deduction(client, db):
    """7 月另一商品采购，采购单抵扣状态缺失（待核，不反推应有成本）。"""
    other_product, _ = api_create_product(client, _h())
    vendor_name = "虚构供应商-" + uuid.uuid4().hex[:6]
    supplier_id, _ = api_create_supplier(client, _h(), name=vendor_name)
    issue_date = "2026-07-15"
    invoice = {"amount_with_tax": "101.00", "tax_amount": "1.00"}
    intake_id = _create_intake(
        client, direction="in", invoice_type="ordinary", counterparty=vendor_name,
        issue_date=issue_date, tax_rate="0.01", **invoice)
    facts = {
        "business_kind": "purchase", "purpose": "resale", "actual_date": issue_date,
        "delivery_completed": True, "partner_id": supplier_id,
        "input_tax_deducted": False, "settlement": "unpaid",
        "items": [{"product_id": other_product, "quantity": 1,
                   "unit_price": "101.00", "tax_rate": "0.01"}],
        **invoice,
    }
    result = _run_intake_business(client, intake_id, facts)
    order_id = result["business_id"]
    db.expire_all()
    order = db.get(PurchaseOrder, order_id)
    db.load_history((order, {"input_tax_deducted_l1": None}))


class TestCustomerMispostingAcrossMonths:
    def test_挂票收款导致分户核对跳过后旧差异逐月保留并持续阻断(self, client, db):
        order_id, _product_id, _original_customer = sale._create(client)
        order = db.get(SaleOrder, order_id)
        assert order is not None
        # 仅模拟历史错单：订单改挂客户乙，6 月凭证仍挂客户甲。
        other_customer_id, _ = api_create_customer(client, _h())
        db.load_history((order, {"customer_id": other_customer_id}))

        # 7 月丙客户另一笔销售，收款 1 元挂在该笔销项发票上。
        july_order_id, july_customer_id = linked._sale(
            client, "虚构七月客户" + uuid.uuid4().hex[:5])
        invoice_id = linked._out_invoice_id(db, july_order_id)
        receipt_resp = linked._receipt(
            client, amount="1.00", related_entity_type="invoice",
            related_entity_id=invoice_id)
        assert receipt_resp.status_code == 200, receipt_resp.text
        db.rollback()

        for day, month in (("2026-06-30", "2026-06"), ("2026-07-31", "2026-07"),
                           ("2026-08-31", "2026-08")):
            reconcile = _reconcile(client, day)
            history = _replay(client, month)
            last = history["months"][-1]
            bs = client.get("/api/financial-reports/balance-sheet", headers=_h(),
                            params={"date": day})
            assert bs.status_code == 200, bs.text
            assert bs.json()["balanced"] is True

            if month == "2026-06":
                assert reconcile["status"] == "differences_found"
                assert last["items"], last
                assert all(row["lifecycle"] == "new" for row in last["items"])
                assert all(row["category"] == "receivable_by_customer"
                           for row in last["items"])
                assert all(row["difference_amount"] == "202.00"
                           for row in last["items"])
            else:
                # 挂票收款经发票追溯到丙客户后不再整体跳过：甲乙错挂与逐单错挂继续查出
                assert reconcile["status"] == "differences_found", reconcile["items"]
                assert not any(
                    row["category"] == "receivable_by_customer"
                    and (row.get("source_document") or {}).get("kind") == "customer"
                    and (row.get("source_document") or {}).get("id") == july_customer_id
                    for row in reconcile["items"]
                ), reconcile["items"]
                assert last["items"], last
                for row in last["items"]:
                    assert row["category"] == "receivable_by_customer"
                    assert row["lifecycle"] == "carried_over"
                    assert row["first_anomaly_month"] == "2026-06"
                    assert row["last_confirmed_month"] == month
                    assert row["last_confirmed_amount"] == "202.00"
                    assert row["current_difference_amount"] == "202.00"
                    assert row["last_seen_month"] == month
                    assert row["difference_amount"] == "202.00"
                assert last["corrected_items"] == []
                assert last["summary"]["corrected"] == 0
                assert last["summary"]["carried_over"] >= 2
                assert history["summary"]["active_anomalies"] >= 2
                assert history["summary"]["corrected_anomalies"] == 0

            preview = _preview(client, month)
            assert preview["can_close"] is False, month
            close = _close(client, month)
            assert close.status_code == 422, close.text

        # 8 月单月查询与连续回放得到相同月末未结项
        full = client.get("/api/accounting/history-replay", headers=_h(), params={
            "start_month": "2026-06", "end_month": "2026-08",
        }).json()
        single = _replay(client, "2026-08")
        full_last = full["months"][-1]["items"]
        single_last = single["months"][-1]["items"]
        keys = ("key", "lifecycle", "first_anomaly_month", "last_confirmed_month",
                "last_confirmed_amount", "current_difference_amount", "last_seen_month")
        assert [{k: row.get(k) for k in keys} for row in single_last] == [
            {k: row.get(k) for k in keys} for row in full_last]


class TestInventoryPendingAcrossMonths:
    def test_同项转待核保留旧差异并持续阻断(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        _july_purchase_missing_deduction(client, db)

        june = _replay(client, "2026-06")
        june_item = next(row for row in june["months"][-1]["items"]
                         if row["category"] == "inventory_gl_value")
        assert june_item["lifecycle"] == "new"
        assert june_item["difference_amount"] == "20.00"
        assert _preview(client, "2026-06")["can_close"] is False
        assert _close(client, "2026-06").status_code == 422

        reconcile = _reconcile(client, "2026-07-31")
        assert reconcile["status"] == "needs_review", reconcile["items"]
        assert any(row["category"] == "inventory_gl_value"
                   and row["status"] == "pending_review"
                   for row in reconcile["items"])

        july = _replay(client, "2026-07")
        july_record = july["months"][-1]
        july_item = next(row for row in july_record["items"]
                         if row["category"] == "inventory_gl_value")
        assert july_item["lifecycle"] == "unreviewed"
        assert july_item["unreviewed_kind"] == "pending"
        assert "入库成本待核" in july_item["unreviewed_reason"]
        assert july_item["first_anomaly_month"] == "2026-06"
        assert july_item["last_confirmed_month"] == "2026-06"
        assert july_item["last_confirmed_amount"] == "20.00"
        assert july_item["current_difference_amount"] is None
        assert july_item["last_seen_month"] == "2026-07"
        assert july_record["corrected_items"] == []
        assert july_record["summary"]["corrected"] == 0
        # 待核项与旧错同时存在：待核单列，旧错继续阻断
        assert any(row["category"] == "inventory_gl_value"
                   for row in july_record["pending_items"])
        assert july["summary"]["active_anomalies"] == 1
        assert july["summary"]["corrected_anomalies"] == 0

        preview = _preview(client, "2026-07")
        assert preview["can_close"] is False
        assert any(blocker.get("condition") == "unexplained_internal_difference"
                   for blocker in preview.get("blockers") or []), preview.get("blockers")
        close = _close(client, "2026-07")
        assert close.status_code == 422, close.text

    def test_无旧错的采购待核不生成历史错账且不阻断(self, client, db):
        sale._seed_stock(client, 2)
        _july_purchase_missing_deduction(client, db)

        july = _replay(client, "2026-07")
        july_record = july["months"][-1]
        assert july_record["items"] == []
        assert july_record["corrected_items"] == []
        assert july_record["pending_items"]
        assert july["anomalies"] == []
        assert july["summary"]["active_anomalies"] == 0
        preview = _preview(client, "2026-07")
        assert preview["can_close"] is True, preview.get("blockers")
        close = _close(client, "2026-07")
        assert close.status_code == 200, close.text
        # 业务数据未被核对改动
        db.expire_all()
        assert db.query(Inventory).count() >= 1
