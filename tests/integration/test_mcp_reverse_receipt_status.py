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
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


@pytest.fixture
def mcp_host(authenticated_cash_mcp):
    """Use a genuine isolated host login, with no inherited selected book."""
    assert tools.get_connection_context({})["current_account"] is None


def _bind_account(account_id=None):
    target = get_account_id() if account_id is None else account_id
    ctx = tools.get_connection_context({})
    book = next(row for row in ctx["accounts"] if row["id"] == target)
    result = tools.set_current_account({
        "account_id": target, "ledger_uid": book["ledger_uid"],
        "instance_id": ctx["identity"]["instance_id"],
    })
    assert result["ok"] and result["current_account"]["ledger_uid"] == book["ledger_uid"]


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


def test_reverse_receipt_dry_run_reads_amount_and_open_state(client, db, mcp_host):
    receipt = _receipt(db)
    db.commit()
    _bind_account()

    result = tools.reverse_receipt({"receipt_id": receipt.id, "dry_run": True})

    assert result["dry_run"] is True
    assert result["original"]["id"] == receipt.id
    assert result["original"]["amount"] == 100.0
    assert result["original"]["is_reversed"] is False
    assert result["warnings"] == []


def test_reverse_receipt_dry_run_detects_mirror_row(client, db, mcp_host):
    receipt = _receipt(db)
    _receipt(db, amount=Decimal("-100.00"), description=f"冲销收款 #{receipt.id}")
    db.commit()
    _bind_account()

    result = tools.reverse_receipt({"receipt_id": receipt.id, "dry_run": True})

    assert result["original"]["is_reversed"] is True
    assert any("已红冲过" in w for w in result["warnings"])


def test_reverse_payment_dry_run_reads_amount_and_open_state(client, db, mcp_host):
    payment = _payment(db)
    db.commit()
    _bind_account()

    result = tools.reverse_payment({"payment_id": payment.id, "dry_run": True})

    assert result["original"]["id"] == payment.id
    assert result["original"]["amount"] == 80.0
    assert result["original"]["is_reversed"] is False


def test_reverse_payment_dry_run_detects_mirror_row(client, db, mcp_host):
    payment = _payment(db)
    _payment(db, amount=Decimal("-80.00"), description=f"冲销付款 #{payment.id}")
    db.commit()
    _bind_account()

    result = tools.reverse_payment({"payment_id": payment.id, "dry_run": True})

    assert result["original"]["is_reversed"] is True
    assert any("已红冲过" in w for w in result["warnings"])


def test_reverse_receipt_refuses_double_reversal(client, db, mcp_host):
    receipt = _receipt(db)
    _receipt(db, amount=Decimal("-100.00"), description=f"冲销收款 #{receipt.id}")
    db.commit()
    _bind_account()

    from errors import BusinessError, ErrorCode

    with pytest.raises(BusinessError) as excinfo:
        tools.reverse_receipt({"receipt_id": receipt.id})

    assert excinfo.value.code == ErrorCode.REVERSAL_ALREADY_DONE

def _no_receipt_reversal(*_args, **_kwargs):
    pytest.fail("退款参数和未知参数必须在进入收款冲销处理前被拒绝")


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
def test_reverse_receipt_rejects_explicit_refund_fact(client, db, monkeypatch, refund_field, value, dry_run, mcp_host):
    monkeypatch.setitem(tools.TOOL_HANDLERS, "reverse_receipt", _no_receipt_reversal)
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
    assert "实际退款暂不能登记" in payload["error"]["message"]
    assert "不要删去退款日期或金额重试" in payload["error"]["message"]
    assert "不要去掉退款日期或金额重试" in payload["error"]["ai_instruction"]
    assert tuple(db.query(model).count() for model in (models.Receipt, models.BankTransaction, AccountMove)) == before
    assert tools.get_pending_confirmations({})["pending"] == pending
    assert db.get(models.Receipt, original_id).receipt_date_l1 == datetime(2026, 3, 1)


@pytest.mark.parametrize("extra", [{"dry_rum": True},
                                   {"dry_rum": True, "refund_amount": 35}])
def test_reverse_receipt_keeps_unknown_arg_rejection_and_prioritizes_explicit_refund(monkeypatch, extra):
    monkeypatch.setitem(tools.TOOL_HANDLERS, "reverse_receipt", _no_receipt_reversal)
    result = asyncio.run(server.call_tool("reverse_receipt", {"receipt_id": 1, **extra}))
    assert result.isError
    error = json.loads(result.content[0].text)["error"]
    assert error["code"] == "VALIDATION_ERROR"
    if "refund_amount" in extra:
        assert "实际退款暂不能登记" in error["message"]
        assert "不要删去退款日期或金额重试" in error["message"]
    else:
        assert error["data"]["unknown_fields"] == ["dry_rum"]
        assert "未识别参数" in error["message"]


def test_reverse_receipt_direct_prepare_still_refuses_actual_refund(monkeypatch):
    from errors import BusinessError, ErrorCode

    monkeypatch.setattr(tools, "_reverse_payload", _no_receipt_reversal)
    with pytest.raises(BusinessError) as caught:
        tools.reverse_receipt({"receipt_id": 1, "refund_amount": 35})
    assert caught.value.code == ErrorCode.VALIDATION_ERROR
    assert "实际退款暂不能登记" in caught.value.message
    assert "不要去掉退款日期或金额重试" in caught.value.ai_instruction


def test_reverse_receipt_preserves_general_amount_and_reason_legacy_preview(client, db, mcp_host):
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
def test_reversal_cannot_read_another_account(client, db, kind, mcp_host):
    from errors import BusinessError, ErrorCode

    _bind_account()
    db.rollback()
    created = client.post("/api/accounts", json={
        "name": "另一账本", "type": "company", "code": "other-reversal",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert created.status_code == 200, created.text
    other_id = created.json()["id"]
    assert other_id != get_account_id()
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
        # 合成历史独立原票，没有原业务凭证；配套一张实际同账、同原票、等额红票供只读预检。
        blue = db.get(models.Invoice, row_id)
        red = models.Invoice(
            account_id=blue.account_id, invoice_no="MIX-RED-1", direction=blue.direction,
            invoice_type=blue.invoice_type, tax_rate_l1=blue.tax_rate_l1,
            amount_without_tax_l1=-blue.amount_without_tax_l1,
            tax_amount_l1=-blue.tax_amount_l1, amount_with_tax_l1=-blue.amount_with_tax_l1,
            counterparty_name=blue.counterparty_name, issue_date_l1=blue.issue_date_l1,
            certification_status_l3="n_a", is_red_invoice=True,
            related_original_invoice_id=blue.id, change_type_l1="correction",
            review_status_l1="confirmed", review_reason_l1="合成历史原件确认",
        )
        db.add(red)
        db.commit()
        arguments.update(red_invoice_id=red.id, reason="合成原票更正")
    reverse = tools.TOOL_HANDLERS[f"reverse_{kind}"]
    assert reverse(arguments)["original"]["id"] == row_id
    _bind_account(other_id)
    try:
        with pytest.raises(BusinessError) as err:
            reverse(arguments)
        assert err.value.code == ErrorCode[f"{kind.upper()}_NOT_FOUND"]
    finally:
        _bind_account()


def test_mixed_invoice_has_no_single_rate(client, db, mcp_host):
    _bind_account()
    _invoice(db)
    db.commit()
    assert tools.list_invoices({})["invoices"][0]["tax_rate"] is None


@pytest.mark.parametrize("kind,create,label", [
    ("receipt", _receipt, "冲销收款"), ("payment", _payment, "冲销付款"),
])
def test_recent_history_marks_reversed_and_never_retargets_older_row(client, db, kind, create, label, mcp_host):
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


def test_invoice_codes_never_resolve_to_arbitrary_first_row(client, db, mcp_host):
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
