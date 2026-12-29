"""#496 错账追踪 B：把现有溯源接入判断。

覆盖：
- 挂票收款经有效销项发票→销售单→客户归属（带截止日约束），与直挂订单结论一致；
- 逐单比较销售单原始客户与生效应收凭证往来对象，净额相符不能抵消原错；
- 无法归属的收款不影响逐单复核，未解决的旧差异跨回放段仍阻断月结；
- 存货独立应有数、同项待核恢复后仍有差异、正式冲红后按证据解除、解除后再犯开启新一轮；
- 无关反向分录抵消总账余额时不能解除旧错；
- 后续月份才开出的发票不能倒算归属上月收款；
- 期初未分摊存货金额只采纳最终一轮独立应有数，不重复记证据。
"""
import uuid
from datetime import date, datetime

import pytest

from account_codes import ACCOUNTS_RECEIVABLE, INVENTORY_GOODS, PAID_IN_CAPITAL
from factories import api_create_customer, api_create_product, api_create_supplier
from models import Invoice, PurchaseOrder, SaleOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.receivable_status import invoice_linked_customer_sales
from test_support.reconciliation_fixtures import _h, _no_invoice_sale, _opening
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


def _inject_manual_debit(db, amount, *, source_id, debit_code=INVENTORY_GOODS, day=None):
    """构造无对应业务流水的借贷平衡手工凭证。"""
    template = db.query(AccountMove).filter_by(source_type="purchase_order").first()
    assert template is not None
    move = AccountMove(
        ledger_id=template.ledger_id, journal_id=template.journal_id,
        name=f"TEST-{source_id}", move_type="entry",
        date_l1=day or template.date_l1, state="draft",
        source_type="manual", source_id=source_id,
        amount_total_l2=amount, amount_untaxed_l2=amount, amount_tax_l2=0,
        is_reversal=False,
    )
    db.add(move)
    db.flush()
    for code, debit, credit in ((debit_code, amount, 0), (PAID_IN_CAPITAL, 0, amount)):
        account = db.query(LedgerAccount).filter_by(
            ledger_id=template.ledger_id, code=code).one()
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=account.id,
            debit_l2=debit, credit_l2=credit, name="测试错账"))
    db.flush()
    move.state = "posted"
    db.flush()
    return move


def _reverse_move(db, move, day, *, source_id):
    reversal = AccountMove(
        ledger_id=move.ledger_id, journal_id=move.journal_id,
        name=f"REV-{source_id}", move_type="entry", date_l1=day, state="draft",
        source_type="reverse_entry", source_id=source_id,
        amount_total_l2=move.amount_total_l2, amount_untaxed_l2=move.amount_untaxed_l2,
        amount_tax_l2=move.amount_tax_l2, is_reversal=True,
        reversed_entry_id=move.id,
    )
    db.add(reversal)
    db.flush()
    for line in db.query(AccountMoveLine).filter_by(move_id=move.id).all():
        db.add(AccountMoveLine(
            move_id=reversal.id, ledger_account_id=line.ledger_account_id,
            debit_l2=line.credit_l2, credit_l2=line.debit_l2,
            partner_type=line.partner_type, partner_id=line.partner_id,
            name=f"冲红：{line.name}"))
    db.flush()
    reversal.state = "posted"
    db.flush()
    return reversal


def _repost_sale_voucher(db, template, day, *, partner_type, partner_id, source_id):
    """按原单重新过账一张更正的应收凭证（沿用原来源，保留原凭证与冲红记录）。"""
    new = AccountMove(
        ledger_id=template.ledger_id, journal_id=template.journal_id,
        name=f"FIX-{source_id}", move_type="entry", date_l1=day, state="draft",
        source_type=template.source_type, source_id=template.source_id,
        amount_total_l2=template.amount_total_l2,
        amount_untaxed_l2=template.amount_untaxed_l2,
        amount_tax_l2=template.amount_tax_l2, is_reversal=False,
    )
    db.add(new)
    db.flush()
    for line in db.query(AccountMoveLine).filter_by(move_id=template.id).all():
        db.add(AccountMoveLine(
            move_id=new.id, ledger_account_id=line.ledger_account_id,
            debit_l2=line.debit_l2, credit_l2=line.credit_l2,
            partner_type=(partner_type if line.partner_type == "customer"
                          else line.partner_type),
            partner_id=(partner_id if line.partner_type == "customer"
                        else line.partner_id),
            name=f"更正：{line.name}"))
    db.flush()
    new.state = "posted"
    db.flush()
    return new


def _correct_sale_customer(db, order_id, customer_id, day):
    """冲红原应收凭证后按销售单客户重新过账。"""
    template = db.query(AccountMove).filter_by(
        source_type="sale_order", source_id=order_id).one()
    _reverse_move(db, template, day, source_id=template.id)
    _repost_sale_voucher(db, template, day, partner_type="customer",
                         partner_id=customer_id, source_id=template.id)


def _mispost_june_order(db, client):
    order_id, _product_id, original_customer = sale._create(client)
    order = db.get(SaleOrder, order_id)
    other_customer_id, _ = api_create_customer(client, _h())
    db.load_history((order, {"customer_id": other_customer_id}))
    return order_id, original_customer, other_customer_id


def _july_sale_and_invoice_receipt(client, db, *, amount="1.00",
                                    issue_date=None, invalidate=False):
    order_id, customer_id = linked._sale(
        client, "虚构七月客户" + uuid.uuid4().hex[:5])
    invoice_id = linked._out_invoice_id(db, order_id)
    receipt = linked._receipt(
        client, amount=amount, related_entity_type="invoice",
        related_entity_id=invoice_id)
    assert receipt.status_code == 200, receipt.text
    if issue_date is not None or invalidate:
        db.expire_all()
        invoice = db.get(Invoice, invoice_id)
        facts = {}
        if issue_date is not None:
            facts["issue_date_l1"] = datetime.combine(
                date.fromisoformat(issue_date), datetime.min.time())
        if invalidate:
            facts["is_reversed"] = True
        db.load_history((invoice, facts))
    return order_id, customer_id, invoice_id


def _customer_items(items):
    return [
        row for row in items
        if row["category"] == "receivable_by_customer"
        and (row.get("source_document") or {}).get("kind") == "customer"
    ]


def _order_items(items):
    return [
        row for row in items
        if row["category"] == "receivable_by_customer"
        and (row.get("source_document") or {}).get("kind") == "sale_order"
    ]


class TestCustomerTrace:
    @pytest.mark.parametrize("wrong_count", [0, 1, 2], ids=["clean", "single", "swap"])
    def test_期初应收无法分户仍按原单与凭证客户判定月结(self, client, db, wrong_count):
        _opening(client, ar="1", capital="1")
        first, product_id, customer_a = sale._create(client)
        customer_b, _ = api_create_customer(client, _h())
        second = _no_invoice_sale(client, product_id, 2, "101.00", customer_id=customer_b)

        # 两张等额销售单互换客户，分户余额与应收总额均不变。
        if wrong_count:
            db.load_history(*[
                (db.get(SaleOrder, first), {"customer_id": customer_b}),
                (db.get(SaleOrder, second), {"customer_id": customer_a}),
            ][:wrong_count])
        report = client.get("/api/financial-reports/balance-sheet", headers=_h(),
                            params={"date": "2026-06-30"})
        assert report.status_code == 200, report.text
        assert report.json()["balanced"] is True
        result = _reconcile(client, "2026-06-30")
        assert any("期初应收" in row["reason"] for row in result["coverage"]["skipped"])
        assert _customer_items(result["items"]) == []
        orders = _order_items(result["items"])
        preview = _preview(client, "2026-06")
        close = _close(client, "2026-06")
        actual = (len(orders), preview["can_close"], close.status_code)
        assert actual == (wrong_count, wrong_count == 0, 422 if wrong_count else 200)
        assert {row["source_document"]["id"] for row in orders} == set(
            [first, second][:wrong_count])
        assert all(row["difference_amount"] == "202.00" and row["related_vouchers"]
                   for row in orders)
        assert _preview(client, "2026-06")["closed_state"]["closed"] is (wrong_count == 0)

        # 按原单更正所有错挂，分户资料仍不齐，但已不存在待处理的原单差异。
        for order_id, customer_id in [(first, customer_b), (second, customer_a)][:wrong_count]:
            _correct_sale_customer(db, order_id, customer_id, date(2026, 7, 31))
        db.commit()
        july = _replay(client, "2026-07")["months"][-1]
        assert july["items"] == []
        assert {row["key"] for row in july["corrected_items"]} == {row["key"] for row in orders}
        assert _preview(client, "2026-07")["can_close"] is True
        assert _close(client, "2026-07").status_code == 200

    def test_无法归属的收款不遮住同月首次出现的其他销售单错挂(self, client, db):
        product = sale._seed_stock(client)
        customer_a, _ = api_create_customer(client, _h())
        customer_b, _ = api_create_customer(client, _h())
        order_id = _no_invoice_sale(
            client, product, 2, "101.00", date_str="2026-07-05", customer_id=customer_a)
        _july_sale_and_invoice_receipt(client, db, invalidate=True)
        db.load_history((db.get(SaleOrder, order_id), {"customer_id": customer_b}))

        result = _reconcile(client, "2026-07-31")
        assert any("无法归属到客户" in row["reason"] for row in result["coverage"]["skipped"])
        assert _customer_items(result["items"]) == []
        record = _replay(client, "2026-07")["months"][-1]
        assert [(row["source_document"]["id"], row["lifecycle"])
                for row in _order_items(record["items"])] == [(order_id, "new")]
        assert _preview(client, "2026-07")["can_close"] is False
        assert _close(client, "2026-07").status_code == 422

    def test_总账含其他来源时仍核对销售单对应的应收客户(self, client, db):
        order_id, _, _ = _mispost_june_order(db, client)
        _inject_manual_debit(db, 1, source_id=3510, debit_code=ACCOUNTS_RECEIVABLE)
        db.commit()

        result = _reconcile(client, "2026-06-30")
        assert any("总账应收存在其他来源" in row["reason"]
                   for row in result["coverage"]["skipped"])
        assert _customer_items(result["items"]) == []
        assert [row["source_document"]["id"] for row in _order_items(result["items"])] == [order_id]
        assert _preview(client, "2026-06")["can_close"] is False
        assert _close(client, "2026-06").status_code == 422

    def test_逐单查出客户错挂且挂票收款归属丙客户(self, client, db):
        order_id, original_customer, other_customer = _mispost_june_order(db, client)
        july_order, july_customer, invoice_id = _july_sale_and_invoice_receipt(
            client, db, amount="1.00")

        reconcile = _reconcile(client, "2026-07-31")
        assert reconcile["status"] == "differences_found"
        assert not any(
            row.get("category") == "receivable_by_customer"
            and (row.get("source_document") or {}).get("kind") == "customer"
            and (row.get("source_document") or {}).get("id") == july_customer
            for row in reconcile["items"]
        ), reconcile["items"]
        assert not any(
            "receivable_by_customer" in (row.get("categories") or [])
            for row in reconcile["coverage"]["skipped"]
        ), reconcile["coverage"]["skipped"]
        # 7 月 1 元收款不再导致分户核对跳过：甲乙两户 202 元差异都在
        customer_rows = _customer_items(reconcile["items"])
        assert {row["source_document"]["id"] for row in customer_rows} == {
            original_customer, other_customer}
        assert all(row["difference_amount"] == "202.00" for row in customer_rows)
        # 逐单查出原单客户与凭证往来对象不一致
        order_rows = _order_items(reconcile["items"])
        assert len(order_rows) == 1
        assert order_rows[0]["source_document"]["id"] == order_id
        assert order_rows[0]["difference_amount"] == "202.00"
        assert order_rows[0]["related_vouchers"], order_rows[0]
        # 对象级证据：丙客户与其订单都有独立相符结论
        evidence = reconcile["object_results"]
        july_customer_evidence = [
            row for row in evidence
            if row["category"] == "receivable_by_customer"
            and row["source_kind"] == "customer" and row["source_id"] == july_customer
        ]
        assert len(july_customer_evidence) == 1
        assert july_customer_evidence[0]["outcome"] == "matched"
        assert july_customer_evidence[0]["expected"] == "100.00"
        assert july_customer_evidence[0]["actual"] == "100.00"
        assert july_customer_evidence[0]["evidence_identity"] == "independent"
        assert july_customer_evidence[0]["as_of"] == "2026-07-31"
        assert july_customer_evidence[0]["scope"]
        july_order_evidence = [
            row for row in evidence
            if row["category"] == "receivable_by_customer"
            and row["source_kind"] == "sale_order" and row["source_id"] == july_order
        ]
        assert len(july_order_evidence) == 1
        assert july_order_evidence[0]["outcome"] == "matched"
        # 挂票收款已归属到订单：不再以“由发票链路派生”为由跳过收款状态
        assert not any(
            "sale_order_payment_status" in (row.get("categories") or [])
            and july_order in (row.get("source_ids") or [])
            for row in reconcile["coverage"]["skipped"]
        ), reconcile["coverage"]["skipped"]
        assert not any(
            row["category"] == "sale_order_payment_status"
            and (row.get("source_document") or {}).get("id") == july_order
            for row in reconcile["items"]
        ), reconcile["items"]

        # 正式更正：8 月冲红 6 月错挂凭证并按原单重挂正确客户
        db.expire_all()
        _correct_sale_customer(db, order_id, other_customer, date(2026, 8, 31))
        db.commit()

        august = _replay(client, "2026-08")
        record = august["months"][-1]
        assert record["items"] == [], record["items"]
        corrected = record["corrected_items"]
        assert {row["key"] for row in corrected} == {
            row["key"] for row in _customer_items(reconcile["items"])
        } | {row["key"] for row in _order_items(reconcile["items"])}
        for row in corrected:
            assert row["lifecycle"] == "corrected"
            assert row["last_confirmed_month"] == "2026-07"
            assert row["last_confirmed_amount"] == "202.00"
            assert row["current_difference_amount"] is None
            evidence = row["resolution_evidence"]
            assert evidence["basis"] == "object_evidence"
            assert evidence["as_of"] == "2026-08-31"
            assert evidence["checked_month"] == "2026-08"
            assert evidence["evidence_identity"] == "independent"
            assert evidence["object"]["key"] == row["key"]
        assert august["summary"]["corrected_anomalies"] == 3
        assert august["summary"]["active_anomalies"] == 0

    @pytest.mark.parametrize("mode", ["invoice", "order"])
    def test_挂票收款与直挂订单收款结论一致(self, client, db, mode):
        _mispost_june_order(db, client)
        july_order, july_customer = linked._sale(
            client, "虚构七月客户" + uuid.uuid4().hex[:5])
        if mode == "invoice":
            invoice_id = linked._out_invoice_id(db, july_order)
            receipt = linked._receipt(
                client, amount="1.00", related_entity_type="invoice",
                related_entity_id=invoice_id)
        else:
            receipt = linked._receipt(
                client, amount="1.00", related_entity_type="sale_order",
                related_entity_id=july_order)
        assert receipt.status_code == 200, receipt.text
        db.rollback()

        reconcile = _reconcile(client, "2026-07-31")
        assert reconcile["status"] == "differences_found"
        customer_rows = _customer_items(reconcile["items"])
        assert len(customer_rows) == 2
        assert all(row["difference_amount"] == "202.00" for row in customer_rows)
        order_rows = _order_items(reconcile["items"])
        assert len(order_rows) == 1
        assert not any(
            row.get("source_document", {}).get("id") == july_customer
            for row in customer_rows
        )
        # 丙客户订单的收款状态按 1/100 正确派生为部分收款，无差异
        order_view = client.get(f"/api/sales/{july_order}", headers=_h())
        assert order_view.status_code == 200, order_view.text
        assert order_view.json()["payment_status"] == "partial"
        assert not any(
            row["category"] == "sale_order_payment_status"
            and (row.get("source_document") or {}).get("id") == july_order
            for row in reconcile["items"]
        ), reconcile["items"]
        # 1 元只抵丙客户，不重复扣减
        july_customer_evidence = [
            row for row in reconcile["object_results"]
            if row["category"] == "receivable_by_customer"
            and row["source_kind"] == "customer" and row["source_id"] == july_customer
        ]
        assert july_customer_evidence[0]["expected"] == "100.00"
        assert july_customer_evidence[0]["actual"] == "100.00"

        history = _replay(client, "2026-07")
        last = history["months"][-1]
        assert all(row["lifecycle"] == "carried_over" for row in last["items"])
        assert last["corrected_items"] == []
        assert _preview(client, "2026-07")["can_close"] is False
        assert _close(client, "2026-07").status_code == 422

    @pytest.mark.parametrize("end_month,unreviewed_months", [
        ("2027-05", 11),
        ("2027-06", 12),  # 首次确认后，连续 12 个月无法核清分户余额
        ("2031-06", 60),  # 从首次确认算起，第 61 个月进入下一回放段
    ])
    def test_无法归属的收款跨月保留旧错并阻断(
            self, client, db, end_month, unreviewed_months):
        _mispost_june_order(db, client)
        _july_sale_and_invoice_receipt(client, db, amount="1.00", invalidate=True)

        reconcile = _reconcile(client, "2026-07-31")
        skipped = [
            row for row in reconcile["coverage"]["skipped"]
            if "receivable_by_customer" in (row.get("categories") or [])
        ]
        assert len(skipped) == 1
        assert "无法归属到客户的收款" in skipped[0]["reason"]
        assert skipped[0]["source_kinds"] == ["customer"]

        full = client.get("/api/accounting/history-replay", headers=_h(), params={
            "start_month": "2026-06", "end_month": end_month,
        })
        assert full.status_code == 200, full.text
        data = full.json()
        assert len(data["months"]) == 1 + unreviewed_months
        assert data["months"][-1]["month"] == end_month
        june = data["months"][0]
        assert all(row["lifecycle"] == "new" for row in june["items"])
        for record in data["months"][1:]:
            assert record["items"], record["month"]
            assert record["corrected_items"] == []
            assert record["summary"]["corrected"] == 0
            orders = _order_items(record["items"])
            customers = _customer_items(record["items"])
            assert len(record["items"]) == 3
            assert len(orders) == 1
            assert len(customers) == 2
            order = orders[0]
            assert order["lifecycle"] == "carried_over"
            assert order["first_anomaly_month"] == "2026-06"
            assert order["last_confirmed_month"] == record["month"]
            assert order["last_confirmed_amount"] == "202.00"
            assert order["current_difference_amount"] == "202.00"
            assert order["last_seen_month"] == record["month"]
            for row in customers:
                assert row["lifecycle"] == "unreviewed"
                assert row["unreviewed_kind"] == "skipped"
                assert "无法归属" in row["unreviewed_reason"]
                assert row["first_anomaly_month"] == "2026-06"
                assert row["last_confirmed_month"] == "2026-06"
                assert row["last_confirmed_amount"] == "202.00"
                assert row["current_difference_amount"] is None
                assert row["last_seen_month"] == record["month"]
        assert data["summary"]["active_anomalies"] == 3
        assert data["summary"]["corrected_anomalies"] == 0

        # 单月查询与连续回放得到相同月末未结项
        single = _replay(client, end_month)
        keys = (
            "key", "lifecycle", "first_anomaly_month", "last_confirmed_month",
            "last_confirmed_amount", "current_difference_amount", "last_seen_month",
            "unreviewed_reason",
        )
        assert [{k: row.get(k) for k in keys} for row in single["months"][-1]["items"]] == [
            {k: row.get(k) for k in keys} for row in data["months"][-1]["items"]]

        preview = _preview(client, end_month)
        assert preview["can_close"] is False
        assert any(
            blocker.get("condition") == "object_mismatch"
            for blocker in preview.get("blockers") or []
        ), preview.get("blockers")
        assert _close(client, end_month).status_code == 422

    def test_分户仍缺依据时逐单更正只能解除原单差异(self, client, db):
        order_id, _, customer = _mispost_june_order(db, client)
        _july_sale_and_invoice_receipt(client, db, invalidate=True)
        _correct_sale_customer(db, order_id, customer, date(2026, 8, 31))
        db.commit()

        record = _replay(client, "2026-08")["months"][-1]
        corrected = record["corrected_items"]
        assert len(corrected) == 1
        assert corrected[0]["source_document"]["kind"] == "sale_order"
        assert corrected[0]["source_document"]["id"] == order_id
        assert corrected[0]["last_confirmed_month"] == "2026-07"
        assert corrected[0]["resolution_evidence"]["as_of"] == "2026-08-31"
        assert len(record["items"]) == 2
        assert len(_customer_items(record["items"])) == 2
        assert all(row["lifecycle"] == "unreviewed" for row in record["items"])
        assert _preview(client, "2026-08")["can_close"] is False
        assert _close(client, "2026-08").status_code == 422

    def test_后续月份才开出的发票不能归属上月收款(self, client, db):
        _mispost_june_order(db, client)
        _july_sale_and_invoice_receipt(
            client, db, amount="1.00", issue_date="2026-08-05")

        july = _replay(client, "2026-07")
        july_record = july["months"][-1]
        assert [row["lifecycle"] for row in _order_items(july_record["items"])] == ["carried_over"]
        assert [row["lifecycle"] for row in _customer_items(july_record["items"])] == [
            "unreviewed", "unreviewed"]
        assert july_record["corrected_items"] == []
        assert july["anomalies"][0]["status"] == "active"

        reconcile_july = _reconcile(client, "2026-07-31")
        assert any(
            "receivable_by_customer" in (row.get("categories") or [])
            for row in reconcile_july["coverage"]["skipped"]
        )

        august = _replay(client, "2026-08")
        august_record = august["months"][-1]
        assert len(august_record["items"]) == 3
        assert all(row["lifecycle"] == "carried_over" for row in august_record["items"])
        assert august_record["corrected_items"] == []
        reconcile_august = _reconcile(client, "2026-08-31")
        assert reconcile_august["status"] == "differences_found"
        assert not any(
            "receivable_by_customer" in (row.get("categories") or [])
            for row in reconcile_august["coverage"]["skipped"]
        )

        # 6 月单月查询仍定位首次异常，不被 8 月发票倒算清除
        june = _replay(client, "2026-06")
        assert all(row["lifecycle"] == "new" for row in june["months"][-1]["items"])
        assert june["months"][-1]["corrected_items"] == []


class TestInventoryTrace:
    def test_待核恢复后仍有差异_正式冲红后解除_再犯开新一轮(self, client, db):
        sale._seed_stock(client, 2)
        june_move = _inject_manual_debit(db, 20, source_id=3506)
        db.commit()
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

        june = _replay(client, "2026-06")
        june_item = next(
            row for row in june["months"][-1]["items"]
            if row["category"] == "inventory_gl_value")
        assert june_item["lifecycle"] == "new"
        assert june_item["difference_amount"] == "20.00"

        july = _replay(client, "2026-07")
        july_item = next(
            row for row in july["months"][-1]["items"]
            if row["category"] == "inventory_gl_value")
        assert july_item["lifecycle"] == "unreviewed"
        assert july_item["unreviewed_kind"] == "pending"
        assert july_item["last_confirmed_month"] == "2026-06"
        assert july_item["last_confirmed_amount"] == "20.00"
        assert july_item["current_difference_amount"] is None
        assert _preview(client, "2026-07")["can_close"] is False

        # 8 月补齐抵扣状态（按原采购事实补登记为不抵扣）：独立应有数可算，
        # 但旧错仍在 → 历史结转并更新最后确认
        db.expire_all()
        order = db.get(PurchaseOrder, order_id)
        db.load_history((order, {"input_tax_deducted_l1": False}))
        august = _replay(client, "2026-08")
        august_item = next(
            row for row in august["months"][-1]["items"]
            if row["category"] == "inventory_gl_value")
        assert august_item["lifecycle"] == "carried_over"
        assert august_item["first_anomaly_month"] == "2026-06"
        assert august_item["last_confirmed_month"] == "2026-08"
        assert august_item["last_confirmed_amount"] == "20.00"
        assert august_item["difference_amount"] == "20.00"
        assert august["months"][-1]["corrected_items"] == []
        reconcile = _reconcile(client, "2026-08-31")
        inventory_evidence = [
            row for row in reconcile["object_results"]
            if row["category"] == "inventory_gl_value"
        ]
        assert len(inventory_evidence) == 1
        assert inventory_evidence[0]["outcome"] == "difference"
        assert inventory_evidence[0]["expected"] == "201.00"
        assert inventory_evidence[0]["actual"] == "221.00"
        assert _preview(client, "2026-08")["can_close"] is False
        assert _close(client, "2026-08").status_code == 422

        # 9 月正式冲红手工错账（保留原凭证与冲红记录）→ 同对象相符证据解除
        db.expire_all()
        _reverse_move(db, june_move, date(2026, 9, 30), source_id=9001)
        db.commit()
        september = _replay(client, "2026-09")
        september_record = september["months"][-1]
        assert september_record["items"] == [], september_record["items"]
        corrected = [
            row for row in september_record["corrected_items"]
            if row["category"] == "inventory_gl_value"
        ]
        assert len(corrected) == 1
        assert corrected[0]["lifecycle"] == "corrected"
        assert corrected[0]["round"] == 1
        assert corrected[0]["last_confirmed_month"] == "2026-08"
        assert corrected[0]["last_confirmed_amount"] == "20.00"
        assert corrected[0]["current_difference_amount"] is None
        evidence = corrected[0]["resolution_evidence"]
        assert evidence["basis"] == "object_evidence"
        assert evidence["as_of"] == "2026-09-30"
        assert evidence["checked_month"] == "2026-09"
        assert evidence["expected"] == "201.00"
        assert evidence["actual"] == "201.00"
        assert september["summary"]["corrected_anomalies"] == 1
        assert september["summary"]["active_anomalies"] == 0
        reconcile_sep = _reconcile(client, "2026-09-30")
        sep_evidence = [
            row for row in reconcile_sep["object_results"]
            if row["category"] == "inventory_gl_value"
        ]
        assert len(sep_evidence) == 1
        assert sep_evidence[0]["outcome"] == "matched"
        assert sep_evidence[0]["expected"] == "201.00"
        assert sep_evidence[0]["actual"] == "201.00"

        # 10 月再犯：同一对象开启新一轮，前一轮解除记录保留
        _inject_manual_debit(db, 3, source_id=3507, day=date(2026, 10, 31))
        db.commit()
        october = _replay(client, "2026-10")
        october_record = october["months"][-1]
        october_item = next(
            row for row in october_record["items"]
            if row["category"] == "inventory_gl_value")
        assert october_item["lifecycle"] == "new"
        assert october_item["round"] == 2
        assert october_item["first_anomaly_month"] == "2026-10"
        assert october_item["difference_amount"] == "3.00"
        assert _preview(client, "2026-10")["can_close"] is False

        # 连续回放保留上一轮解除记录，同一对象按轮次区分
        full = client.get("/api/accounting/history-replay", headers=_h(), params={
            "start_month": "2026-06", "end_month": "2026-10",
        }).json()
        inventory_anomalies = [
            row for row in full["anomalies"]
            if row["category"] == "inventory_gl_value"
        ]
        assert len(inventory_anomalies) == 2
        by_round = {row["round"]: row for row in inventory_anomalies}
        assert by_round[1]["status"] == "corrected"
        assert by_round[1]["corrected_in_month"] == "2026-09"
        assert by_round[2]["status"] == "active"
        assert by_round[2]["first_anomaly_month"] == "2026-10"
        assert full["months"][-1]["items"][0]["round"] == 2

    def test_无关反向分录抵消总账余额不能解除旧错(self, client, db):
        sale._seed_stock(client, 2)
        _inject_manual_debit(db, 20, source_id=3506)
        db.commit()
        # 7 月补齐另一商品采购（原待核），8 月再塞一笔无关手工 -20 把总账余额抵消平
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
        db.expire_all()
        order = db.get(PurchaseOrder, result["business_id"])
        db.load_history((order, {"input_tax_deducted_l1": False}))
        # 无关手工凭证：借实收资本、贷存货 -20，使总账存货 200 与应有数 200 相符
        template = db.query(AccountMove).filter_by(source_type="purchase_order").first()
        move = AccountMove(
            ledger_id=template.ledger_id, journal_id=template.journal_id,
            name="TEST-OFFSET", move_type="entry", date_l1=date(2026, 8, 31),
            state="draft", source_type="manual", source_id=3600,
            amount_total_l2=20, amount_untaxed_l2=20, amount_tax_l2=0,
            is_reversal=False,
        )
        db.add(move)
        db.flush()
        for code, debit, credit in ((PAID_IN_CAPITAL, 20, 0), (INVENTORY_GOODS, 0, 20)):
            account = db.query(LedgerAccount).filter_by(
                ledger_id=template.ledger_id, code=code).one()
            db.add(AccountMoveLine(
                move_id=move.id, ledger_account_id=account.id,
                debit_l2=debit, credit_l2=credit, name="无关反向分录"))
        db.flush()
        move.state = "posted"
        db.commit()

        reconcile = _reconcile(client, "2026-08-31")
        assert not any(
            row["category"] == "inventory_gl_value" for row in reconcile["items"]
        ), reconcile["items"]
        evidence = [
            row for row in reconcile["object_results"]
            if row["category"] == "inventory_gl_value"
        ]
        assert len(evidence) == 1
        assert evidence[0]["expected"] == "201.00"
        assert evidence[0]["actual"] == "201.00"
        assert evidence[0]["outcome"] == "uncovered"
        assert "无业务单据对应的凭证" in evidence[0]["reason"]

        august = _replay(client, "2026-08")
        record = august["months"][-1]
        item = next(
            row for row in record["items"]
            if row["category"] == "inventory_gl_value")
        assert item["lifecycle"] == "unreviewed"
        assert item["unreviewed_kind"] == "uncovered"
        assert item["current_difference_amount"] is None
        assert item["first_anomaly_month"] == "2026-06"
        assert item["last_confirmed_month"] == "2026-07"
        assert item["last_confirmed_amount"] == "20.00"
        assert record["corrected_items"] == []
        assert august["anomalies"][0]["status"] == "active"
        assert _preview(client, "2026-08")["can_close"] is False
        assert _close(client, "2026-08").status_code == 422

    def test_期初未分摊存货只采纳最终一轮独立应有数(self, client, db):
        opening = client.post("/api/opening-balances", json={
            "date": "2026-01-01", "bank_balance": "0", "cash_balance": "0",
            "accounts_receivable": "0", "inventory_value": "50",
            "fixed_assets_original": "0", "accumulated_depreciation": "0",
            "intangible_assets_original": "0", "accumulated_amortization": "0",
            "accounts_payable": "0", "tax_payable": "0",
            "long_term_borrowings": "0", "paid_in_capital": "50",
            "retained_earnings": "0", "force": False,
        }, headers=_h())
        assert opening.status_code == 200, opening.text

        reconcile = _reconcile(client, "2026-01-31")
        evidence = [
            row for row in reconcile["object_results"]
            if row["category"] == "inventory_gl_value"
        ]
        # reconcile 纳入未分摊期初会重算库存，但只保留最终一轮结果
        assert len(evidence) == 1
        assert evidence[0]["outcome"] == "matched"
        assert evidence[0]["expected"] == "50.00"
        assert evidence[0]["actual"] == "50.00"
        assert evidence[0]["as_of"] == "2026-01-31"

        history = _replay(client, "2026-01")
        record = history["months"][-1]
        assert record["items"] == [], record["items"]
        inventory_row = next(
            row for row in record["balances"] if row["key"] == "inventory")
        assert inventory_row["checked"] is True
        assert inventory_row["expected_closing"] == "50.00"
        assert inventory_row["closing_difference"] == "0.00"
        assert inventory_row["evidence_identity"] == "independent"
        assert history["anomalies"] == []


class TestInvoiceChainHelper:
    def test_发票链查询按账本与截止日隔离(self, client, db):
        same_name = "同名客户" + uuid.uuid4().hex[:4]
        order_id, customer_id = linked._sale(client, same_name)
        sale1 = db.get(SaleOrder, order_id)
        inv1 = db.get(Invoice, linked._out_invoice_id(db, order_id))
        created = client.post("/api/accounts", headers=_h(), json={
            "name": "虚构另一账本", "code": f"SYN-ISO-{uuid.uuid4().hex[:6]}",
            "type": "company", "taxpayer_type": "general",
            "urban_tax_rate_tier": "city",
        })
        assert created.status_code == 200, created.text
        other_account = created.json()["id"]
        from models import Customer
        c2 = Customer(account_id=other_account, name=same_name)
        db.add(c2)
        db.flush()

        def clone(row, **overrides):
            data = {
                col.name: getattr(row, col.name)
                for col in row.__table__.columns
                if col.name not in ("id", "created_at")
            }
            data.update(overrides)
            new = type(row)(**data)
            db.add(new)
            db.flush()
            return new

        sale2 = clone(
            sale1, account_id=other_account, customer_id=c2.id,
            order_no=sale1.order_no)
        inv2 = clone(
            inv1, account_id=other_account, related_order_id=sale2.id,
            invoice_no=inv1.invoice_no)
        db.commit()

        rows = invoice_linked_customer_sales(
            db, (1,), (inv1.id, inv2.id), as_of=date(2026, 7, 31)).all()
        assert [(row[0], row[2].id) for row in rows] == [(1, sale1.id)]
        assert invoice_linked_customer_sales(
            db, (1,), (inv1.id,), as_of=date(2026, 7, 9)).all() == []
        assert len(invoice_linked_customer_sales(
            db, (1,), (inv1.id,), as_of=date(2026, 7, 10)).all()) == 1
        assert invoice_linked_customer_sales(
            db, (1,), (inv2.id,), as_of=date(2026, 7, 31)).all() == []
