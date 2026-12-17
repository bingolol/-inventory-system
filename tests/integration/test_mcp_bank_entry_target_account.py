"""AI 手续费/利息只用当前账本已核实的明确银行账户。"""
import asyncio
import json
from decimal import Decimal

import pytest

import models
from factories import ensure_default_account
from helpers import get_account_id
from mcp_server import account_context, server, tools


_TOOL = "create_bank_entry"
_DATE = "2026-06-05"
_PRIVATE_NUMBER = "00000000003137"


def _invoke(**arguments):
    result = asyncio.run(server.call_tool(_TOOL, {
        "entry_type": "interest_income", "amount": 12, "transaction_date": _DATE, **arguments,
    }))
    blocks = result if isinstance(result, list) else result.content
    return bool(getattr(result, "isError", False)), json.loads(blocks[0].text)


@pytest.fixture
def books(db, monkeypatch):
    aid = get_account_id()
    other = aid + 200
    ensure_default_account(db, account_id=other, name="虚构第二账本", code="bank-entry-foreign")
    # 用模拟开户记录验证：账户名称若误含完整账号，预演也不能回显它。
    banks = [
        models.BankAccount(account_id=aid, bank_name="虚构银行甲", account_number="00000000003136",
                           balance_l4=Decimal("0")),
        models.BankAccount(account_id=aid, bank_name=f"虚构银行乙 {_PRIVATE_NUMBER}",
                           account_number=_PRIVATE_NUMBER, balance_l4=Decimal("0")),
        models.BankAccount(account_id=other, bank_name="虚构别账银行", account_number="00000000003138",
                           balance_l4=Decimal("0")),
    ]
    db.add_all(banks)
    db.commit()
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": aid, "instance_id": identity["instance_id"]})
    return aid, [bank.id for bank in banks]


def test_bank_entry_contract_and_both_directions_use_selected_bank(db, books):
    aid, (first, selected, foreign) = books
    schema = next(t.inputSchema for t in asyncio.run(server.list_tools()) if t.name == _TOOL)
    assert "bank_account_id" in schema["required"]
    assert schema["properties"]["bank_account_id"]["minimum"] == 1

    before = db.query(models.BankTransaction).count()
    error, preview = _invoke(bank_account_id=selected, dry_run=True)
    assert not error and preview["dry_run"]
    assert preview["amount_with_tax"] == 12
    assert preview["bank_account_id"] == selected and "虚构银行乙" in preview["bank_account_name"]
    assert preview["transaction_type"] == "inflow" and preview["transaction_date"] == _DATE
    assert _PRIVATE_NUMBER not in json.dumps(preview, ensure_ascii=False)
    assert db.query(models.BankTransaction).count() == before

    error, result = _invoke(bank_account_id=selected)
    assert not error and result["ok"]
    error, preview = _invoke(bank_account_id=selected, entry_type="bank_fee", amount=3, dry_run=True)
    assert not error and preview["transaction_type"] == "outflow" and preview["bank_account_id"] == selected
    assert preview["amount_with_tax"] == 3
    assert db.query(models.BankTransaction).count() == before + 1
    error, result = _invoke(bank_account_id=selected, entry_type="bank_fee", amount=3)
    assert not error and result["ok"]

    db.expire_all()
    rows = db.query(models.BankTransaction).filter_by(account_id=aid).order_by(models.BankTransaction.id).all()
    assert [(r.bank_account_id, r.transaction_type, r.amount_l1) for r in rows] == [
        (selected, "inflow", Decimal("12")), (selected, "outflow", Decimal("3")),
    ]
    assert [db.get(models.BankAccount, i).balance_l4 for i in (first, selected, foreign)] == [
        Decimal("0"), Decimal("9"), Decimal("0"),
    ]
    # 既有流水不由一次未给账户的请求推定、更正或补记。
    error, result = _invoke()
    assert error and "已有记录先核对" in result["error"]["message"]
    assert db.query(models.BankTransaction).count() == before + 2


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("target, error_code", [
    (None, "TRUTH_SOURCE_FIELD_MISSING"),
    (True, "VALIDATION_ERROR"),
    (False, "VALIDATION_ERROR"),
    ("1", "VALIDATION_ERROR"),
    (0, "VALIDATION_ERROR"),
    ("foreign", "BANK_ACCOUNT_NOT_FOUND"),
])
def test_bank_entry_rejects_unverified_targets_in_preview_and_write(db, books, dry_run, target, error_code):
    _, bank_ids = books
    if target == "foreign":
        target = bank_ids[-1]
    before = db.query(models.BankTransaction).count()
    error, result = _invoke(bank_account_id=target, dry_run=dry_run)
    assert error and result["error"]["code"] == error_code
    assert result["error"]["data"]["field"] == "bank_account_id"
    hint = result["error"]["ai_instruction"]
    assert "本次新增没有执行" in hint and "不要补记" in hint
    assert db.query(models.BankTransaction).count() == before
