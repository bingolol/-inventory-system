"""AI 手续费/利息只用当前账本已核实的明确银行账户。"""
import asyncio
import json
from decimal import Decimal

import pytest

import models
import database
from helpers import get_account_id
from mcp_server import account_context, server, tools
from models_finance import AccountMove, Ledger, LedgerAccount
from test_support.auth import ensure_test_user, issue_test_token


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
def books(client, db, monkeypatch):
    aid = get_account_id()
    created = client.post("/api/accounts", json={
        "name": "虚构第二账本", "type": "company", "code": "bank-entry-foreign",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert created.status_code == 200, created.text
    other = created.json()["id"]
    assert aid != other
    # 真实零开户；银行名称误含完整账号，预演也不能回显它。
    bank_ids = []
    for owner, name, number in (
        (aid, "虚构银行甲", "00000000003136"),
        (aid, f"虚构银行乙 {_PRIVATE_NUMBER}", _PRIVATE_NUMBER),
        (other, "虚构别账银行", "00000000003138"),
    ):
        opened = client.post("/api/bank-accounts", headers={"X-Account-ID": str(owner)}, json={
            "bank_name": name, "account_number": number, "balance": "0",
        })
        assert opened.status_code == 200, opened.text
        bank = opened.json()
        assert bank["account_id"] == owner and Decimal(str(bank["balance"])) == Decimal("0")
        bank_ids.append(bank["id"])

    # 有且仅有本账本成员权，真实签发令牌及发现公开的永久代际。
    user = ensure_test_user(db, account_id=aid, username="bank-entry-member", role="user")
    assert user.account_id == aid and user.role == "user"
    token = issue_test_token(db, user)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", token)
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    book, = context["accounts"]
    assert book["id"] == aid and len(book["ledger_uid"]) == 32
    selected = tools.set_current_account({
        "account_id": aid, "instance_id": context["identity"]["instance_id"], "ledger_uid": book["ledger_uid"],
    })
    assert selected["ok"] and selected["current_account"] == book
    return aid, bank_ids


def _snapshot(db):
    """不只比较流水数；所有持久业务、凭证、余额、回执和审计行完全不变。"""
    db.expire_all()
    return tuple(
        (table.name, tuple(tuple(row) for row in db.execute(
            table.select().order_by(*table.primary_key.columns))))
        for table in database.Base.metadata.sorted_tables
    )


def test_bank_entry_contract_and_both_directions_use_selected_bank(db, books):
    aid, (first, selected, foreign) = books
    schema = next(t.inputSchema for t in asyncio.run(server.list_tools()) if t.name == _TOOL)
    assert "bank_account_id" in schema["required"]
    assert schema["properties"]["bank_account_id"]["minimum"] == 1

    before = db.query(models.BankTransaction).count()
    original = _snapshot(db)
    error, preview = _invoke(bank_account_id=selected, dry_run=True)
    assert not error and preview["dry_run"]
    assert preview["amount_with_tax"] == 12
    assert preview["bank_account_id"] == selected and "虚构银行乙" in preview["bank_account_name"]
    assert preview["transaction_type"] == "inflow" and preview["transaction_date"] == _DATE
    assert _PRIVATE_NUMBER not in json.dumps(preview, ensure_ascii=False)
    assert db.query(models.BankTransaction).count() == before
    assert _snapshot(db) == original

    error, result = _invoke(bank_account_id=selected)
    assert not error and result["ok"]
    receipt_in = result["result"]["entity_id"]
    after_income = _snapshot(db)
    error, preview = _invoke(bank_account_id=selected, entry_type="bank_fee", amount=3, dry_run=True)
    assert not error and preview["transaction_type"] == "outflow" and preview["bank_account_id"] == selected
    assert preview["amount_with_tax"] == 3
    assert db.query(models.BankTransaction).count() == before + 1
    assert _snapshot(db) == after_income
    error, result = _invoke(bank_account_id=selected, entry_type="bank_fee", amount=3)
    assert not error and result["ok"]
    receipt_fee = result["result"]["entity_id"]

    db.expire_all()
    rows = db.query(models.BankTransaction).filter_by(account_id=aid).order_by(models.BankTransaction.id).all()
    assert [(r.bank_account_id, r.transaction_type, r.amount_l1) for r in rows] == [
        (selected, "inflow", Decimal("12")), (selected, "outflow", Decimal("3")),
    ]
    assert [db.get(models.BankAccount, i).balance_l4 for i in (first, selected, foreign)] == [
        Decimal("0"), Decimal("9"), Decimal("0"),
    ]
    # 实际出入流与正式回执逐笔同源；真实总账科目借贷方向不可只看余额。
    assert [r.id for r in rows] == [receipt_in, receipt_fee]
    ledger = db.query(Ledger).filter_by(account_uid=db.get(models.Account, aid).ledger_uid).one()
    moves = db.query(AccountMove).filter_by(ledger_id=ledger.id).order_by(AccountMove.id).all()
    assert [(m.source_type, m.source_id, m.state, m.date_l1.isoformat()) for m in moves] == [
        ("bank_entry", receipt_in, "posted", _DATE),
        ("bank_entry", receipt_fee, "posted", _DATE),
    ]
    vouchers = [
        {db.get(LedgerAccount, line.ledger_account_id).code: (line.debit_l2, line.credit_l2)
         for line in move.line_ids} for move in moves
    ]
    assert vouchers == [
        {"1002": (Decimal("12"), Decimal("0")), "6603": (Decimal("0"), Decimal("12"))},
        {"1002": (Decimal("0"), Decimal("3")), "6603": (Decimal("3"), Decimal("0"))},
    ]
    # 既有流水不由一次未给账户的请求推定、更正或补记。
    after = _snapshot(db)
    error, result = _invoke()
    assert error and "已有记录先核对" in result["error"]["message"]
    assert db.query(models.BankTransaction).count() == before + 2
    assert _snapshot(db) == after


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
    original = _snapshot(db)
    error, result = _invoke(bank_account_id=target, dry_run=dry_run)
    assert error and result["error"]["code"] == error_code
    assert result["error"]["data"]["field"] == "bank_account_id"
    hint = result["error"]["ai_instruction"]
    assert "本次新增没有执行" in hint and "不要补记" in hint
    assert db.query(models.BankTransaction).count() == before
    assert _snapshot(db) == original


def test_bank_entry_real_membership_and_session_are_required(db, books, monkeypatch):
    aid, (_, selected, foreign) = books
    denied_book = db.get(models.Account, db.get(models.BankAccount, foreign).account_id)
    current = tools.get_connection_context({})
    assert [row["id"] for row in current["accounts"]] == [aid]
    assert current["current_account"]["id"] == aid
    original = _snapshot(db)

    # 实际选账工具不能借用别人的账套号+UID，也不能只靠本账数字替换代际。
    for target, uid, code in (
        (denied_book.id, denied_book.ledger_uid, "ACCOUNT_NOT_FOUND"),
        (aid, denied_book.ledger_uid, "LEDGER_IDENTITY_MISMATCH"),
    ):
        rejected = asyncio.run(server.call_tool("set_current_account", {
            "account_id": target, "ledger_uid": uid, "instance_id": current["identity"]["instance_id"],
        }))
        assert rejected.isError
        payload = json.loads(rejected.content[0].text)
        assert payload["error"]["code"] == code
        assert denied_book.name not in json.dumps(payload, ensure_ascii=False)
        assert denied_book.ledger_uid not in json.dumps(payload, ensure_ascii=False)
        assert tools.get_connection_context({})["current_account"] == current["current_account"]
        assert _snapshot(db) == original

    # 仍选中真实ID但会话无效；无选择与无授权是不同边界，两种请求都不能过账。
    with monkeypatch.context() as anonymous:
        anonymous.delenv("INVENTORY_MCP_ACCESS_TOKEN")
        for dry_run in (True, False):
            error, payload = _invoke(bank_account_id=selected, dry_run=dry_run)
            assert error and payload["error"]["code"] == "AUTH_REQUIRED"
            assert _snapshot(db) == original
    with monkeypatch.context() as unselected:
        unselected.setattr(account_context, "_current_account_id", 0)
        unselected.setattr(account_context, "_current_ledger_uid", None)
        unselected.setattr(account_context, "_current_lifecycle_revision", None)
        for dry_run in (True, False):
            error, payload = _invoke(bank_account_id=selected, dry_run=dry_run)
            assert error and payload["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
            assert _snapshot(db) == original

    error, payload = _invoke(bank_account_id=selected, dry_run=True)
    assert not error and payload["dry_run"] and payload["bank_account_id"] == selected
    assert _snapshot(db) == original
