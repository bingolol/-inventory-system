"""MCP 收付款冲红预检必须按「反向单」判已冲红，不得读不存在的 is_reversed 列。

收付款表没有 is_reversed 列（冲红落一张负数反向单）；预检读列会抛
AttributeError，把预检和正式冲红一起挡死。金额也只有 amount_l1。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from helpers import get_account_id
from mcp_server import tools


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(),
        "instance_id": identity["instance_id"],
    })


def _receipt(db, amount=Decimal("100.00"), description="测试收款"):
    row = models.Receipt(
        account_id=get_account_id(),
        receipt_type="sale",
        amount_l1=amount,
        receipt_method="company",
        receipt_date_l1=datetime(2026, 3, 1),
        description=description,
    )
    db.add(row)
    db.flush()
    return row


def _payment(db, amount=Decimal("80.00"), description="测试付款"):
    row = models.Payment(
        account_id=get_account_id(),
        payment_type="expense",
        amount_l1=amount,
        withholding_tax_amount_l1=Decimal("0"),
        payment_method="company",
        payment_date_l1=datetime(2026, 3, 2),
        description=description,
    )
    db.add(row)
    db.flush()
    return row


def test_reverse_receipt_dry_run_reads_amount_and_open_state(client, db):
    receipt = _receipt(db)
    db.commit()
    _bind_account()

    result = tools.reverse_receipt({"receipt_id": receipt.id, "dry_run": True})

    assert result["dry_run"] is True
    assert result["original"]["id"] == receipt.id
    assert result["original"]["amount"] == 100.0
    assert result["original"]["is_reversed"] is False
    assert result["warnings"] == []


def test_reverse_receipt_dry_run_detects_mirror_row(client, db):
    receipt = _receipt(db)
    _receipt(db, amount=Decimal("-100.00"), description=f"冲销收款 #{receipt.id}")
    db.commit()
    _bind_account()

    result = tools.reverse_receipt({"receipt_id": receipt.id, "dry_run": True})

    assert result["original"]["is_reversed"] is True
    assert any("已红冲过" in w for w in result["warnings"])


def test_reverse_payment_dry_run_reads_amount_and_open_state(client, db):
    payment = _payment(db)
    db.commit()
    _bind_account()

    result = tools.reverse_payment({"payment_id": payment.id, "dry_run": True})

    assert result["original"]["id"] == payment.id
    assert result["original"]["amount"] == 80.0
    assert result["original"]["is_reversed"] is False


def test_reverse_payment_dry_run_detects_mirror_row(client, db):
    payment = _payment(db)
    _payment(db, amount=Decimal("-80.00"), description=f"冲销付款 #{payment.id}")
    db.commit()
    _bind_account()

    result = tools.reverse_payment({"payment_id": payment.id, "dry_run": True})

    assert result["original"]["is_reversed"] is True
    assert any("已红冲过" in w for w in result["warnings"])


def test_reverse_receipt_refuses_double_reversal(client, db):
    receipt = _receipt(db)
    _receipt(db, amount=Decimal("-100.00"), description=f"冲销收款 #{receipt.id}")
    db.commit()
    _bind_account()

    from errors import BusinessError, ErrorCode

    with pytest.raises(BusinessError) as excinfo:
        tools.reverse_receipt({"receipt_id": receipt.id})

    assert excinfo.value.code == ErrorCode.REVERSAL_ALREADY_DONE


def _invoice(db):
    row = models.Invoice(
        account_id=get_account_id(), invoice_no="MIX-1", direction="out", invoice_type="ordinary",
        amount_without_tax_l1=Decimal("100"), tax_amount_l1=Decimal("7"),
        amount_with_tax_l1=Decimal("107"), tax_rate_l1=None, counterparty_name="虚构客户",
        issue_date_l1=datetime(2026, 3, 1), certification_status_l3="n_a",
        is_red_invoice=False, change_type_l1="normal", review_status_l1="not_required",
    )
    db.add(row)
    db.flush()
    return row


@pytest.mark.parametrize("kind", ["invoice", "receipt", "payment", "expense"])
def test_reversal_cannot_read_another_account(client, db, kind):
    from errors import BusinessError, ErrorCode

    _bind_account()
    other = models.Account(name="另一账本", type="company", code="other-reversal",
                           taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
    db.add(other)
    db.commit()
    if kind == "expense":
        row_id = tools.create_expense({
            "category": "办公用品", "functional_category": "管理费用",
            "amount": 100, "expense_date": "2026-03-01", "payment_method": "company",
        })["result"]["entity_id"]
    else:
        row_id = {"invoice": _invoice, "receipt": _receipt, "payment": _payment}[kind](db).id
        db.commit()
    arguments = {f"{kind}_id": row_id, "dry_run": True}
    if kind == "invoice":
        arguments["red_invoice_id"] = 101
    reverse = tools.TOOL_HANDLERS[f"reverse_{kind}"]
    assert reverse(arguments)["original"]["id"] == row_id
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": other.id, "instance_id": identity["instance_id"]})
    try:
        with pytest.raises(BusinessError) as err:
            reverse(arguments)
        assert err.value.code == ErrorCode[f"{kind.upper()}_NOT_FOUND"]
    finally:
        _bind_account()


def test_mixed_invoice_has_no_single_rate(client, db):
    _bind_account()
    _invoice(db)
    db.commit()
    assert tools.list_invoices({})["invoices"][0]["tax_rate"] is None


@pytest.mark.parametrize("kind,create,label", [
    ("receipt", _receipt, "冲销收款"), ("payment", _payment, "冲销付款"),
])
def test_recent_history_marks_reversed_and_never_retargets_older_row(client, db, kind, create, label):
    from errors import BusinessError, ErrorCode

    _bind_account()
    older = create(db)
    latest = create(db)
    create(db, amount=-latest.amount_l1, description=f"{label} #{latest.id}")
    db.commit()
    recent = tools.list_recent_operations({"operation_type": kind})["operations"]
    assert [(r["id"], r["can_undo"]) for r in recent] == [(latest.id, False), (older.id, True)]
    with pytest.raises(BusinessError) as err:
        tools.undo_last_operation({"dry_run": True})
    assert err.value.code == ErrorCode.UNDO_NOT_AVAILABLE


def test_invoice_codes_never_resolve_to_arbitrary_first_row(client, db):
    from errors import BusinessError, ErrorCode

    _bind_account()
    first = _invoice(db)
    first.invoice_code = "A"
    db.flush()
    second = _invoice(db)
    db.commit()
    status = tools.get_recording_status({"invoice_no": "ｍix-1"})
    assert status["status"] == "ambiguous"
    assert {row["invoice_id"] for row in status["invoices"]} == {first.id, second.id}
    with pytest.raises(BusinessError) as err:
        tools.create_sale_order_with_invoice({
            "customer_name": "虚构客户", "sale_date": "2026-03-01", "issue_date": "2026-03-01",
            "invoice_no": "MIX-1", "invoice_type": "ordinary", "payment_method": "company",
            "amount_with_tax": 107, "tax_amount": 7,
            "items": [{"product_id": 1, "quantity": 1, "unit_price": 100, "tax_rate": 0.07}],
        })
    assert err.value.code == ErrorCode.INVOICE_FACE_INVALID
    assert db.query(models.InvoiceIntake).count() == 0
