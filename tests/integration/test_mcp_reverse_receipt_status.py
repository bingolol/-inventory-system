"""MCP 收付款冲红预检必须按「反向单」判已冲红，不得读不存在的 is_reversed 列。

收付款表没有 is_reversed 列（冲红落一张负数反向单）；预检读列会抛
AttributeError，把预检和正式冲红一起挡死。金额也只有 amount_l1。
"""
import asyncio
import json
from datetime import datetime
from decimal import Decimal

import pytest

import models
from helpers import get_account_id
from mcp_server import server, tools
from models_finance import AccountMove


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

@pytest.mark.parametrize(
    ("refund_field", "value", "dry_run"),
    [
        ("refund_date", "2026-03-02T00:12:00+08:00", True),
        ("actual_refund_date", "2026-03-02T00:12:00+08:00", True),
        ("refund_date", "2026-03-02T00:12:00+08:00", False),
        ("refund_amount", 35, True),
        ("actual_refund_amount", 35, False),
    ],
    ids=["real_refund_date_preview", "actual_refund_date_preview", "real_refund_date_execute",
         "real_refund_amount_preview", "actual_refund_amount_execute"],
)
def test_reverse_receipt_rejects_explicit_refund_fact(client, db, refund_field, value, dry_run):
    receipt = _receipt(db)
    db.commit()
    _bind_account()
    original_id = receipt.id
    before = tuple(db.query(model).count() for model in (models.Receipt, models.BankTransaction, AccountMove))
    pending = tools.get_pending_confirmations({})["pending"]
    result = asyncio.run(server.call_tool(
        "reverse_receipt", {
            "receipt_id": original_id, "dry_run": dry_run,
            refund_field: value,
        },
    ))
    blocks = result if isinstance(result, list) else result.content
    payload = json.loads(blocks[0].text)
    assert payload["ok"] is False, payload
    assert payload["error"]["code"] == "VALIDATION_ERROR" and refund_field in payload["error"]["message"]
    assert "实际退款" in payload["error"]["message"]
    assert "不要去掉退款日期或金额重试" in payload["error"]["ai_instruction"]
    assert tuple(db.query(model).count() for model in (models.Receipt, models.BankTransaction, AccountMove)) == before
    assert tools.get_pending_confirmations({})["pending"] == pending
    assert db.get(models.Receipt, original_id).receipt_date_l1 == datetime(2026, 3, 1)


def test_reverse_receipt_preserves_general_amount_and_reason_legacy_preview(client, db):
    receipt = _receipt(db)
    db.commit()
    _bind_account()
    before = db.query(models.Receipt).count()

    result = tools.reverse_receipt({
        "receipt_id": receipt.id, "amount": 35,
        "reason": "备注提到退款，不作为实际退款事实", "dry_run": True,
    })

    assert result["ok"] and result["dry_run"]
    assert result["original"]["amount"] == 100.0
    assert db.query(models.Receipt).count() == before
