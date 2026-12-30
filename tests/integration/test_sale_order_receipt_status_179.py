"""#179 收款后销售单 payment_status 三态回归（写入侧 + 按状态取数的消费方）。

缺陷本体：cash_commands 收款分支曾无条件把销售单写成 paid，
应收 2,345.67 只收 1,000.00 也算「已结清」，剩余 1,345.67 从所有按状态过滤的
取数里消失（对账已收/待收、核销计划、待收清单、列表筛选）。
修法是状态按「该单累计净收款 vs 价税合计」派生 unpaid/partial/paid。
"""
from decimal import Decimal
from uuid import uuid4

from enums import PENDING_RECEIPT_PAYMENT_STATUSES
from factories import (
    api_create_bank_account, api_create_customer, api_create_product, api_create_sale,
)
from helpers import make_headers, field

H = make_headers(operator="user", account_id=1)

RECEIVABLE = Decimal("2345.67")
FIRST_PART = Decimal("1000.00")
SECOND_PART = RECEIVABLE - FIRST_PART


def _tag():
    return uuid4().hex[:8]


def _sale(client, gross, *, business_date="2026-07-10"):
    """开票驱动建一张销售单（POST /api/sales 已停用），零税率使价税合计=应收。"""
    tag = _tag()
    customer_name = f"虚构三态客户{tag}"
    product_id, _ = api_create_product(client, H, name=f"虚构三态服务{tag}",
                                       track_inventory=False)
    customer_id, _ = api_create_customer(client, H, name=customer_name)
    order_id, _ = api_create_sale(
        client, H, product_id, customer_id, qty=1, unit_price=str(gross), tax_rate=0,
        business_date=business_date,
        counterparty_name=customer_name, buyer_name=customer_name,
    )
    return order_id, customer_id, customer_name


def get_receipt_id(payload):
    """从 OperationResult / AI 网关两种响应形态里取收款记录ID。"""
    return payload["entity_id"] if "entity_id" in payload else field(payload, "entity_id")


def _receipt(client, order_id, amount, *, receipt_date="2026-07-20", bank_account_id=None, **extra):
    if bank_account_id is None:
        bank_account_id, _ = api_create_bank_account(client, H)
    payload = {
        "sale_order_id": order_id,
        "amount": str(amount),
        "receipt_date": f"{receipt_date}T00:00:00",
        "receipt_method": "company",
        "bank_account_id": bank_account_id,
        "description": "虚构三态收款",
    }
    payload.update(extra)
    return client.post("/api/receipts", json=payload, headers=H)


def _order(client, order_id):
    response = client.get(f"/api/sales/{order_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _order_ids_with_status(client, payment_status):
    """列表按状态筛选（backend/crud/orders.py:110 消费点）。"""
    response = client.get("/api/sales", params={
        "page": 1, "page_size": 500, "payment_status": payment_status,
    }, headers=H)
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["items"]}


def _open_order_ids(client):
    """待收集合口径：GET /api/sales 按 enums 待收子集（未收 + 部分收款）筛，
    与前端收款参考传的是同一套取值（#179 续收）。"""
    response = client.get("/api/sales", params={
        "page": 1, "page_size": 500,
        "payment_status": ",".join(PENDING_RECEIPT_PAYMENT_STATUSES),
    }, headers=H)
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["items"]}


def _receipt_rows(client, order_id):
    response = client.get("/api/receipts", params={"page": 1, "page_size": 500}, headers=H)
    assert response.status_code == 200, response.text
    return [row for row in response.json()["items"]
            if row["related_entity_type"] == "sale_order"
            and row["related_entity_id"] == order_id]


def test_partial_receipt_marks_order_partial_and_keeps_it_open(client, db):
    order_id, _cid, _name = _sale(client, RECEIVABLE)

    first = _receipt(client, order_id, FIRST_PART)
    assert first.status_code == 200, first.text

    assert _order(client, order_id)["payment_status"] == "partial"
    # 部分收款后这张单仍在待收集合里，用户能继续收（不是只靠前端过滤，列表口径同判）
    assert order_id in _open_order_ids(client)
    # 列表按状态筛选：partial 用 partial 筛得出来，用 unpaid 筛不出来
    assert order_id in _order_ids_with_status(client, "partial")
    assert order_id not in _order_ids_with_status(client, "unpaid")


def test_installments_accumulate_before_switching_to_paid(client, db):
    order_id, _cid, _name = _sale(client, RECEIVABLE)

    assert _receipt(client, order_id, FIRST_PART).status_code == 200
    assert _order(client, order_id)["payment_status"] == "partial"

    second = _receipt(client, order_id, SECOND_PART, receipt_date="2026-07-25")
    assert second.status_code == 200, second.text

    assert _order(client, order_id)["payment_status"] == "paid"
    assert order_id not in _open_order_ids(client)
    # 判据是累计而非本次：第二笔只有 1,345.67，靠的是两笔合计等于应收
    received = sum(Decimal(str(row["amount"])) for row in _receipt_rows(client, order_id))
    assert received == RECEIVABLE


def test_replaying_same_idempotency_key_does_not_double_count(client, db):
    from models import AccountMove, AccountMoveLine, BankAccount, BankTransaction, Receipt, SaleOrder

    order_id, _cid, _name = _sale(client, RECEIVABLE)
    another_order, _other_cid, _other_name = _sale(client, RECEIVABLE)
    bank_account_id, _ = api_create_bank_account(client, H)
    other_bank_id, _ = api_create_bank_account(client, H)
    assert bank_account_id != other_bank_id
    payload_amount = "1000.00"
    key = "fictitious-179-key"

    def snapshot():
        db.expire_all()
        return {
            model.__tablename__: db.execute(model.__table__.select().order_by(model.__table__.c.id)).all()
            for model in (Receipt, BankAccount, BankTransaction, AccountMove, AccountMoveLine, SaleOrder)
        }

    first = _receipt(client, order_id, payload_amount, bank_account_id=bank_account_id, idempotency_key=key)
    assert first.status_code == 200, first.text
    first_id = get_receipt_id(first.json())
    after_first = snapshot()

    replay = _receipt(client, order_id, payload_amount, bank_account_id=bank_account_id, idempotency_key=key)
    assert replay.status_code == 200, replay.text
    assert get_receipt_id(replay.json()) == first_id
    assert replay.json()["_idempotent"] is True
    assert snapshot() == after_first

    # 只改资金账户，不能当作原请求或登记一笔新收款。
    changed = _receipt(client, order_id, payload_amount, bank_account_id=other_bank_id, idempotency_key=key)
    assert changed.status_code == 409, changed.text
    error = changed.json()["error"]
    assert error["code"] == "DUPLICATE_ENTRY"
    assert error["data"]["field"] == "bank_account_id"
    assert error["data"]["original_bank_account_id"] == bank_account_id
    assert snapshot() == after_first

    # 同键也不能移到另一原单或另一客户。
    changed_order = _receipt(client, another_order, payload_amount, bank_account_id=bank_account_id, idempotency_key=key)
    assert changed_order.status_code == 409, changed_order.text
    assert changed_order.json()["error"]["code"] == "DUPLICATE_ENTRY"
    assert snapshot() == after_first

    rows = _receipt_rows(client, order_id)
    assert len(rows) == 1, rows
    assert Decimal(str(rows[0]["amount"])) == Decimal(payload_amount)
    assert not _receipt_rows(client, another_order)
    assert _order(client, order_id)["payment_status"] == "partial"
    assert _order(client, another_order)["payment_status"] == "unpaid"


def test_reversing_receipts_rolls_status_back_step_by_step(client, db):
    order_id, _cid, _name = _sale(client, RECEIVABLE)
    first = _receipt(client, order_id, FIRST_PART, receipt_date="2026-07-20")
    assert first.status_code == 200, first.text
    first_id = get_receipt_id(first.json())
    second = _receipt(client, order_id, SECOND_PART, receipt_date="2026-07-25")
    assert second.status_code == 200, second.text
    second_id = get_receipt_id(second.json())
    assert _order(client, order_id)["payment_status"] == "paid"

    assert client.post(f"/api/receipts/{second_id}/reverse", headers=H).status_code == 200
    assert _order(client, order_id)["payment_status"] == "partial"
    assert order_id in _open_order_ids(client)

    assert client.post(f"/api/receipts/{first_id}/reverse", headers=H).status_code == 200
    assert _order(client, order_id)["payment_status"] == "unpaid"
    # 撤干净后累计归零，不留在 paid/partial
    assert sum(Decimal(str(row["amount"])) for row in _receipt_rows(client, order_id)) == Decimal("0")


def test_manual_payment_status_write_is_rejected_on_sale_order(client, db):
    """#179 同类：销售单收款状态只能由累计收款派生，手工改 paid 一律拒绝（与采购侧同护栏）。"""
    order_id, _cid, _name = _sale(client, RECEIVABLE)
    assert _receipt(client, order_id, FIRST_PART).status_code == 200

    response = client.put(f"/api/sales/{order_id}", json={"payment_status": "paid"}, headers=H)
    assert response.status_code == 422, response.text
    assert "累计收款" in response.text, response.text
    assert "不能手工修改" in response.text, response.text
    assert _order(client, order_id)["payment_status"] == "partial"

    # 即使回传同一状态，也不再开放已入账单据的修改入口
    same = client.put(f"/api/sales/{order_id}", json={"payment_status": "partial"}, headers=H)
    assert same.status_code == 409 and "ORDER_NOT_EDITABLE" in same.text, same.text
    assert _order(client, order_id)["payment_status"] == "partial"


def test_partial_receipt_is_not_counted_as_paid_in_reconciliation(client, db):
    """对账页消费点：部分收款按累计净收款进「已收」，剩余留在期末余额（#179 累计法）。

    本用例原断 `paid_amount == 0.00`——那是 customer 分支「按状态整单算」的产物：
    partial 单在已收里记 0、待收按整单 2,345.67 虚计，与写入侧的累计口径分叉。
    改为复用 services.receivable_status.received_amount 后，同一张单已收 1,000.00、
    待收 1,345.67；「不是整单算进已收」这条判据仍然成立（2,345.67 ≠ 已收）。
    """
    order_id, customer_id, customer_name = _sale(client, RECEIVABLE)
    assert _receipt(client, order_id, FIRST_PART).status_code == 200

    response = client.get("/api/reconciliations", params={
        "party_type": "customer", "start_date": "2026-07-01", "end_date": "2026-07-31",
    }, headers=H)
    assert response.status_code == 200, response.text
    item = next(row for row in response.json()["items"] if row["partner_name"] == customer_name)
    assert Decimal(str(item["paid_amount"])) == FIRST_PART
    assert Decimal(str(item["closing_balance"])) == SECOND_PART
    assert item["unpaid_orders"] == 1
    assert item["order_count"] == 1

    detail = client.get("/api/reconciliations/detail", params={
        "party_type": "customer", "partner_id": customer_id,
        "start_date": "2026-07-01", "end_date": "2026-07-31",
    }, headers=H)
    assert detail.status_code == 200, detail.text
    assert Decimal(str(detail.json()["paid_amount"])) == FIRST_PART
    row = next(r for r in detail.json()["items"] if "销售单" in r["description"])
    assert row["payment_status"] == "partial"
