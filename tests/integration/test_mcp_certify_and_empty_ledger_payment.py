"""MCP 认证发票与空账本付款的回归。

两个缺陷的共同点：工具绕开命令层自己写库，错误码与提示也和命令层分叉。
- certify_invoice 只改 certification_status_l3，不写认证日期、不写审计、
  不走补票调整；对销项票抛 INVOICE_CERTIFICATION_INVALID。
- 空账本（无银行账户、无库存现金期初）付费用时，付款落到 1001 库存现金，
  引擎抛余额不足，错误只说「库存现金余额不足」，不告诉用户怎么解决。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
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


def _invoice(db, direction, *, invoice_type="special", invoice_no="IN-001"):
    row = models.Invoice(
        account_id=get_account_id(),
        invoice_no=invoice_no,
        direction=direction,
        invoice_type=invoice_type,
        amount_without_tax_l1=Decimal("1000.00"),
        tax_amount_l1=Decimal("130.00"),
        amount_with_tax_l1=Decimal("1130.00"),
        counterparty_name="虚构对方",
        issue_date_l1=datetime(2026, 3, 1),
        certification_status_l3="pending",
        is_red_invoice=False,
        change_type_l1="normal",
        review_status_l1="not_required",
    )
    db.add(row)
    db.flush()
    return row


def test_certify_output_invoice_is_rejected_with_actionable_message(client, db):
    invoice = _invoice(db, "out")
    db.commit()
    _bind_account()

    with pytest.raises(BusinessError) as excinfo:
        tools.certify_invoice({"invoice_id": invoice.id, "certification_date": "2026-03-05"})

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "进项" in str(excinfo.value.data)


def test_certify_input_invoice_requires_explicit_date(client, db):
    invoice = _invoice(db, "in")
    db.commit()
    _bind_account()

    with pytest.raises(BusinessError) as excinfo:
        tools.certify_invoice({"invoice_id": invoice.id})

    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert "certification_date" in str(excinfo.value.data)


def test_certify_input_invoice_records_date_and_audit(client, db):
    invoice = _invoice(db, "in")
    db.commit()
    _bind_account()

    result = tools.certify_invoice({"invoice_id": invoice.id, "certification_date": "2026-03-05"})

    assert result["ok"] is True
    db.refresh(invoice)
    assert invoice.certification_status_l3 == "certified"
    assert invoice.certification_date_l3 is not None
    logs = db.query(models.OperationLog).filter(
        models.OperationLog.entity_type == "invoice",
        models.OperationLog.entity_id == invoice.id,
    ).all()
    assert logs and {row.operator for row in logs} == {"ai"}


def _create_unpaid_expense(db) -> int:
    tools.create_expense({
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": 100,
        "expense_date": "2026-03-02",
        "payment_method": "company",
        "description": "空账本付款回归",
    })
    return db.query(models.Expense).one().id


def test_empty_ledger_payment_error_tells_user_what_to_do(client, db):
    _bind_account()
    expense_id = _create_unpaid_expense(db)

    with pytest.raises(BusinessError) as excinfo:
        tools.create_payment({
            "payment_type": "expense",
            "amount": 100,
            "payment_date": "2026-03-03",
            "payment_method": "company",
            "withholding_tax_amount": 0,
            "related_entity_type": "expense",
            "related_entity_id": expense_id,
        })

    message = str(excinfo.value.data) + str(excinfo.value.message)
    assert "银行账户" in message or "期初" in message, message


def test_empty_ledger_payment_does_not_write_payment(client, db):
    _bind_account()
    expense_id = _create_unpaid_expense(db)

    with pytest.raises(BusinessError):
        tools.create_payment({
            "payment_type": "expense",
            "amount": 100,
            "payment_date": "2026-03-03",
            "payment_method": "company",
            "withholding_tax_amount": 0,
            "related_entity_type": "expense",
            "related_entity_id": expense_id,
        })

    assert db.query(models.Payment).count() == 0
