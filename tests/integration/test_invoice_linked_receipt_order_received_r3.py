"""R3：发票挂联收款计入订单已收口径（方案 a）守卫钉子。

R3 实测：收款挂「发票」（related_entity_type=invoice，后端接受）后，
资产负债表应收（总账 1122 贷方，收款凭证模板不区分挂联对象）减少，
但往来管理的订单已收不变——两页差 ¥1。根因：received_amount 只统计
核销对象挂「销售单」的收款。

决策（方案 a）：订单已收口径 = 挂订单收款 + 经发票追溯到该订单的收款
（invoice.related_order_type=sale_order + related_order_id 链），总账不动。
发票和有效销售单有明确同账本客户时，允许通过挂票收款；没有归属证据拒绝。

本文件钉四件事：
1. 挂订单收款照旧：已收/状态派生口径不回退；
2. 挂发票收款后 往来订单已收 == 资产负债表应收对应的减少（R3 ¥1 场景复现）；
3. 同一笔收款不经订单+发票两条路各算一次（核销对象列天然互斥）；
4. 红冲挂发票收款后订单状态回退（与挂单收款同一条派生链）。
"""
import uuid
from decimal import Decimal

from helpers import make_headers, field
from factories import api_create_customer, api_create_product, api_create_sale
from models import Invoice

H = make_headers(operator="user", account_id=1)

GROSS = Decimal("101.00")


def _tag():
    return uuid.uuid4().hex[:8]


def _sale(client, customer_name, gross=GROSS, *, business_date="2026-07-10"):
    """开票驱动建一张销售单（发票自动挂联 related_order_*），零税率使价税合计=应收。"""
    tag = _tag()
    product_id, _ = api_create_product(client, H, name=f"虚构挂票商品{tag}",
                                       track_inventory=False)
    customer_id, _ = api_create_customer(client, H, name=customer_name)
    order_id, _ = api_create_sale(
        client, H, product_id, customer_id, qty=1, unit_price=str(gross), tax_rate=0,
        business_date=business_date,
        counterparty_name=customer_name, buyer_name=customer_name,
    )
    return order_id, customer_id


def _out_invoice_id(db, order_id):
    row = db.query(Invoice).filter(
        Invoice.related_order_type == "sale_order",
        Invoice.related_order_id == order_id,
        Invoice.direction == "out",
    ).first()
    assert row is not None, f"销售单 {order_id} 没有挂联的销项发票"
    return row.id


def _receipt(client, *, amount, related_entity_type, related_entity_id,
             receipt_date="2026-07-20", description="R3 挂联收款"):
    bank = client.post("/api/bank-accounts", json={
        "bank_name": f"虚构R3银行{_tag()}", "account_number": _tag(), "balance": 0,
    }, headers=H)
    assert bank.status_code == 200, bank.text
    from helpers import get_entity_id
    bank_id = get_entity_id(bank.json())
    payload = {
        "bank_account_id": bank_id,
        "receipt_type": "sale",
        "related_entity_type": related_entity_type,
        "related_entity_id": related_entity_id,
        "amount": str(amount),
        "receipt_date": f"{receipt_date}T00:00:00",
        "receipt_method": "company",
        "description": description,
    }
    return client.post("/api/receipts", json=payload, headers=H)


def _paid_amount(client, customer_name, *, start="2026-07-01", end="2026-07-31"):
    """往来管理汇总页的已收（customer 分支，_order_paid 口径）。"""
    response = client.get("/api/reconciliations", params={
        "party_type": "customer", "start_date": start, "end_date": end,
    }, headers=H)
    assert response.status_code == 200, response.text
    items = [row for row in response.json()["items"]
             if row["partner_name"] == customer_name]
    assert len(items) == 1, f"往来汇总应恰一条 {customer_name}: {items}"
    return Decimal(str(items[0]["paid_amount"])), items[0]


def _balance_sheet_ar(client, *, date="2026-07-31"):
    response = client.get(f"/api/financial-reports/balance-sheet?date={date}", headers=H)
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["accounts_receivable"]))


def _order(client, order_id):
    response = client.get(f"/api/sales/{order_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def get_receipt_id(payload):
    return payload["entity_id"] if "entity_id" in payload else field(payload, "entity_id")


def test_order_linked_receipt_behaves_as_before(client, db):
    """守卫①：挂订单收款照旧——已收进往来汇总、状态派生不变。"""
    customer_name = f"R3挂单客户{_tag()}"
    order_id, _cid = _sale(client, customer_name)
    resp = _receipt(client, amount=Decimal("50.00"),
                    related_entity_type="sale_order", related_entity_id=order_id)
    assert resp.status_code == 200, resp.text

    paid, item = _paid_amount(client, customer_name)
    assert paid == Decimal("50.00"), f"挂订单收款应进往来已收: {item}"
    assert Decimal(str(item["closing_balance"])) == GROSS - Decimal("50.00")
    assert _order(client, order_id)["payment_status"] == "partial"
    # 总账与往来一致：AR = 101 − 50 = 51
    assert _balance_sheet_ar(client) == GROSS - Decimal("50.00")


def test_invoice_linked_receipt_moves_both_pages_in_step(client, db):
    """守卫②（R3 ¥1 场景复现）：挂发票收款后 往来订单已收 与 资产负债表应收同动。

    修复前：AR 101→100，往来已收 0（两页差 ¥1）。
    修复后：往来已收 1、期末余额 100，与 AR 相同口径。
    """
    customer_name = f"R3挂票客户{_tag()}"
    order_id, _cid = _sale(client, customer_name)
    invoice_id = _out_invoice_id(db, order_id)

    resp = _receipt(client, amount=Decimal("1.00"),
                    related_entity_type="invoice", related_entity_id=invoice_id,
                    description="R3 ¥1 挂票收款")
    assert resp.status_code == 200, resp.text

    paid, item = _paid_amount(client, customer_name)
    assert paid == Decimal("1.00"), (
        f"挂发票收款应经发票链计入订单已收（方案 a），实际 {item}")
    remaining = Decimal(str(item["closing_balance"]))
    assert remaining == GROSS - Decimal("1.00")
    # 两页一致：资产负债表应收 == 往来期末余额（同源于总账 1122）
    assert _balance_sheet_ar(client) == remaining
    # 状态派生同链：1 < 101 → partial
    assert _order(client, order_id)["payment_status"] == "partial"


def test_receipt_is_never_counted_twice_via_order_and_invoice(client, db):
    """守卫③：重复计数防护——挂单收款与挂票收款并存时恰好各算一次。"""
    customer_name = f"R3双路客户{_tag()}"
    order_id, _cid = _sale(client, customer_name)
    invoice_id = _out_invoice_id(db, order_id)

    assert _receipt(client, amount=Decimal("50.00"),
                    related_entity_type="sale_order", related_entity_id=order_id).status_code == 200
    assert _receipt(client, amount=Decimal("1.00"),
                    related_entity_type="invoice", related_entity_id=invoice_id).status_code == 200

    paid, item = _paid_amount(client, customer_name)
    assert paid == Decimal("51.00"), (
        f"两笔收款应恰好 50+1=51（不经两条路各算一次）: {item}")
    assert _order(client, order_id)["payment_status"] == "partial"


def test_reversing_invoice_linked_receipt_rolls_status_back(client, db):
    """守卫④：红冲挂发票收款，订单状态与往来已收同链回退。"""
    customer_name = f"R3红冲客户{_tag()}"
    order_id, _cid = _sale(client, customer_name)
    invoice_id = _out_invoice_id(db, order_id)

    resp = _receipt(client, amount=GROSS,
                    related_entity_type="invoice", related_entity_id=invoice_id)
    assert resp.status_code == 200, resp.text
    receipt_id = get_receipt_id(resp.json())
    assert _order(client, order_id)["payment_status"] == "paid"
    paid, _item = _paid_amount(client, customer_name)
    assert paid == GROSS

    reversed_resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=H)
    assert reversed_resp.status_code == 200, reversed_resp.text

    assert _order(client, order_id)["payment_status"] == "unpaid"
    paid, item = _paid_amount(client, customer_name)
    assert paid == Decimal("0.00"), f"红冲后往来已收应归零: {item}"
    assert _balance_sheet_ar(client) == GROSS


def _read_mcp(tool_name, arguments):
    import asyncio
    import json
    from mcp_server import server

    result = asyncio.run(server.call_tool(tool_name, arguments))
    assert not getattr(result, "isError", False), result
    texts = result if isinstance(result, list) else result.content
    return json.loads(texts[0].text)


def _set_mcp_book(monkeypatch):
    from mcp_server import account_context, tools

    monkeypatch.setattr(account_context, "_current_account_id", 0)
    instance = tools.get_connection_context({})["identity"]["instance_id"]
    tools.set_current_account({"account_id": 1, "instance_id": instance})


def _mcp_settlements(order_id, receipt_ids):
    detail = _read_mcp("get_sale_order", {"order_id": order_id})
    listed = _read_mcp("list_receipts", {"date_from": "2026-07-20", "date_to": "2026-07-20"})
    by_id = {line["id"]: line for line in listed["receipts"] if line["id"] in receipt_ids}
    assert set(by_id) == receipt_ids, listed
    return detail, by_id


def test_mcp_can_see_280_already_received_on_invoice_and_only_20_outstanding(client, db, monkeypatch):
    _set_mcp_book(monkeypatch)
    customer_name = f"R3 MCP旧单客户{_tag()}"
    order_id, _ = _sale(client, customer_name, Decimal("300.00"))
    invoice_id = _out_invoice_id(db, order_id)
    receipt = _receipt(client, amount="280.00", related_entity_type="invoice", related_entity_id=invoice_id)
    assert receipt.status_code == 200, receipt.text
    receipt_id = get_receipt_id(receipt.json())

    paid, balance = _paid_amount(client, customer_name)
    assert paid == Decimal("280.00")
    assert Decimal(str(balance["closing_balance"])) == _balance_sheet_ar(client) == Decimal("20.00")
    detail, by_id = _mcp_settlements(order_id, {receipt_id})
    assert detail["order"]["payment_status"] == "partial"
    assert by_id[receipt_id]["settled_entity_type"] == "invoice"
    assert by_id[receipt_id]["settled_entity_id"] == invoice_id
    assert Decimal(str(by_id[receipt_id]["amount"])) == paid
    assert {row["id"] for row in detail["receipts"]} == {receipt_id}, detail
    line = detail["receipts"][0]
    assert (line["settled_entity_type"], line["settled_entity_id"]) == ("invoice", invoice_id)
    assert detail["receipt_summary"] == {"net_received": 280.0, "remaining_receivable": 20.0}


def test_mcp_combines_direct_and_invoice_receipts_and_offsets_only_the_red_record(client, db, monkeypatch):
    _set_mcp_book(monkeypatch)
    customer_name = f"R3 MCP红冲客户{_tag()}"
    order_id, _ = _sale(client, customer_name, Decimal("300.00"))
    invoice_id = _out_invoice_id(db, order_id)
    rows = {}
    for amount, kind, target in (("280.00", "invoice", invoice_id), ("10.00", "sale_order", order_id)):
        response = _receipt(client, amount=amount, related_entity_type=kind, related_entity_id=target)
        assert response.status_code == 200, response.text
        rows[kind] = get_receipt_id(response.json())
    invoice_receipt = rows["invoice"]
    response = client.post(f"/api/receipts/{invoice_receipt}/reverse", headers=H)
    assert response.status_code == 200, response.text
    reversal = response.json()["reversal_id"]

    paid, balance = _paid_amount(client, customer_name)
    assert paid == Decimal("10.00")
    assert Decimal(str(balance["closing_balance"])) == _balance_sheet_ar(client) == Decimal("290.00")
    # 有一笔别单的销项收款存在。通用列表可见，查询本单不能混入。
    other, _ = _sale(client, f"R3 MCP另一客户{_tag()}")
    other_invoice = _out_invoice_id(db, other)
    response = _receipt(client, amount="11.00", related_entity_type="invoice", related_entity_id=other_invoice)
    assert response.status_code == 200, response.text
    unrelated = get_receipt_id(response.json())
    receipt_ids = {*rows.values(), reversal}
    detail, by_id = _mcp_settlements(order_id, receipt_ids | {unrelated})
    assert detail["order"]["payment_status"] == "partial"
    assert by_id[unrelated]["settled_entity_id"] == other_invoice
    detail_by_id = {line["id"]: line for line in detail["receipts"]}
    assert set(detail_by_id) == receipt_ids and len(detail["receipts"]) == 3, detail
    assert (detail_by_id[rows["sale_order"]]["settled_entity_type"],
            detail_by_id[rows["sale_order"]]["settled_entity_id"]) == ("sale_order", order_id)
    assert (detail_by_id[reversal]["settled_entity_type"],
            detail_by_id[reversal]["settled_entity_id"]) == ("invoice", invoice_id)
    assert detail_by_id[reversal]["is_reversed"] and not detail_by_id[invoice_receipt]["is_reversed"]
    assert Decimal(str(detail_by_id[reversal]["amount"])) == Decimal("-280.00")
    assert sum(Decimal(str(x["amount"])) for x in detail_by_id.values()) == paid
    assert detail["receipt_summary"] == {"net_received": 10.0, "remaining_receivable": 290.0}


def test_invoice_receipt_reconciles_only_verified_customer_and_order(client, db, monkeypatch):
    from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount

    _set_mcp_book(monkeypatch)
    order_id, cid = _sale(client, f"R3目标客户{_tag()}", Decimal("300.00"))
    other_order, other_cid = _sale(client, f"R3无关客户{_tag()}", Decimal("101.00"))
    invoice_id = _out_invoice_id(db, order_id)
    reply = _receipt(client, amount="280.00", related_entity_type="invoice", related_entity_id=invoice_id)
    assert reply.status_code == 200, reply.text
    receipt_id = get_receipt_id(reply.json())

    def control(source, sid):
        return db.query(AccountMoveLine).join(AccountMove).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(AccountMove.source_type == source, AccountMove.source_id == sid,
                 LedgerAccount.code == "1122").one()

    sale, receipt = control("sale_order", order_id), control("receipt", receipt_id)
    other_sale = control("sale_order", other_order)
    assert (receipt.partner_id, receipt.partner_type, receipt.credit_l2, receipt.amount_residual_l2) == (
        cid, "customer", Decimal("280.00"), Decimal("0.00"))
    assert (sale.amount_residual_l2, other_sale.amount_residual_l2) == (Decimal("20.00"), Decimal("101.00"))
    matches = db.query(AccountPartialReconcile).filter_by(credit_move_id=receipt.id).all()
    assert [(line.debit_move_id, line.amount_l2) for line in matches] == [(sale.id, Decimal("280.00"))]

    def period_for(partner):
        query = {"party_type": "customer", "partner_id": partner,
                 "start_date": "2026-07-01", "end_date": "2026-07-31"}
        http = client.get("/api/reconciliations/period", params=query, headers=H)
        assert http.status_code == 200, http.text
        mcp = _read_mcp("get_partner_direct_bank_period", query)["partner_period"]
        for field in ("status", "closing_balance"):
            assert mcp[field] == http.json()[field], (mcp, http.text)
        return http.json()

    for person, closing in ((cid, "20.00"), (other_cid, "101.00")):
        period = period_for(person)
        assert period["status"] == "verified_direct_bank_only", period
        assert Decimal(str(period["closing_balance"])) == Decimal(closing)

    # Seed a separate legacy source and journal line from fixture facts.
    # Never update an immutable line or invoke any legacy recording route.
    from datetime import datetime
    from finance_integration import post_journal
    from models import Receipt

    original = db.get(Receipt, receipt_id)
    legacy = Receipt(account_id=1, receipt_type="sale", settled_entity_type="invoice",
                     settled_entity_id=invoice_id, amount_l1=Decimal("1.00"),
                     receipt_date_l1=datetime(2026, 7, 21), receipt_method="company",
                     bank_account_id=original.bank_account_id, description="静态历史凭证夹具")
    db.add(legacy)
    db.flush()
    post_journal(db, 1, "receipt", {"amount": "1.00", "date": "2026-07-21",
                 "bank_account_id": legacy.bank_account_id, "source_model": "receipt", "source_id": legacy.id})
    db.commit()
    assert period_for(cid)["reason"] == "unattributed_control_account"
    assert Decimal(str(period_for(other_cid)["closing_balance"])) == Decimal("101.00")

    # Missing actual invoice -> order provenance must still block verification.
    invoice = db.get(Invoice, invoice_id)
    db.load_history((invoice, {"related_order_type": None, "related_order_id": None}))
    assert period_for(other_cid)["reason"] == "unattributed_control_account"
