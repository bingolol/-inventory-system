"""MCP 收付款冲红预检必须按「反向单」判已冲红，不得读不存在的 is_reversed 列。

收付款表没有 is_reversed 列（冲红落一张负数反向单）；预检读列会抛
AttributeError，把预检和正式冲红一起挡死。金额也只有 amount_l1。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from helpers import get_account_id, make_headers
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
