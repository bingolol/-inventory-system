"""#463 漏冲只读检查：单元用例（合成账务数据，覆盖边界口径）。

- 未建总账：不运行、不建账、显式说明覆盖缺口；
- 缺失记录标「未找到」，金额为 None，不补零、不发假链接；
- 无银行账户（现金/往来）不误报缺失流水；
- 同一根因多张原凭证 / 多科目影响只出一条差异，不重复计数；
- 冲销记录指向的原记录缺失进入待核（不冒充已核清）；
- 正常冲红后不报差异；
- 只读：调用前后会话无新增/修改/删除，数据行不变。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
import models_finance as mf
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, BANK_DEPOSITS, OTHER_PAYABLES
from factories import ensure_default_account
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.missed_reversal_check import missed_reversal_check

DAY = date(2026, 6, 8)
DT = datetime(2026, 6, 8, 0, 0, 0)


@pytest.fixture
def account(db):
    acc = ensure_default_account(db)
    ledger = db.query(mf.Ledger).filter(mf.Ledger.code == acc.code).first()
    return acc, ledger.id


def _ledger_account(db, code: str) -> LedgerAccount:
    return db.query(LedgerAccount).filter(LedgerAccount.code == code).first()


def _add_move(db, ledger_id, *, source_type, source_id, lines, is_reversal=False,
              reversed_entry_id=None, day=DAY, state="posted", name="记-1"):
    move = AccountMove(
        ledger_id=ledger_id,
        move_type=EntityType.REVERSE_ENTRY.value if is_reversal else source_type,
        date_l1=day,
        state=state,
        name=name,
        source_type=source_type,
        source_id=source_id,
        is_reversal=is_reversal,
        reversed_entry_id=reversed_entry_id,
        amount_total_l2=sum((Decimal(str(debit)) for _code, debit, _credit in lines), Decimal("0")),
    )
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        la = _ledger_account(db, code)
        db.add(AccountMoveLine(
            move_id=move.id,
            ledger_account_id=la.id,
            debit_l2=Decimal(str(debit)),
            credit_l2=Decimal(str(credit)),
            amount_currency_l2=Decimal(str(debit)) - Decimal(str(credit)),
        ))
    db.flush()
    return move


def _receipt(db, account_id, amount, *, description, bank_account_id=None,
             bank_transaction_id=None, day=DT):
    row = models.Receipt(
        account_id=account_id,
        receipt_type="sale",
        amount_l1=Decimal(str(amount)),
        receipt_method="company",
        receipt_date_l1=day,
        bank_account_id=bank_account_id,
        bank_transaction_id=bank_transaction_id,
        description=description,
    )
    db.add(row)
    db.flush()
    return row


def _payment(db, account_id, amount, *, description, bank_account_id=None,
             bank_transaction_id=None, day=DT):
    row = models.Payment(
        account_id=account_id,
        payment_type="purchase",
        amount_l1=Decimal(str(amount)),
        withholding_tax_amount_l1=Decimal("0"),
        payment_method="company",
        payment_date_l1=day,
        bank_account_id=bank_account_id,
        bank_transaction_id=bank_transaction_id,
        description=description,
    )
    db.add(row)
    db.flush()
    return row


def _bank_account(db, account_id):
    row = models.BankAccount(
        account_id=account_id,
        bank_name="测试银行",
        account_number="6222000000000001",
        balance_l4=Decimal("0"),
    )
    db.add(row)
    db.flush()
    return row


def _reversed_receipt_state(db, account_id, ledger_id, *, bank_account=None,
                            receipt_bank_tx_id=None, reversal_bank_tx_id=None):
    """构造：收款 202 已冲销，原收款凭证仍生效（无反向凭证）。"""
    receipt = _receipt(
        db, account_id, "202.00", description="虚构收款",
        bank_account_id=bank_account.id if bank_account else None,
        bank_transaction_id=receipt_bank_tx_id,
    )
    reversal = _receipt(
        db, account_id, "-202.00", description=f"冲销收款 #{receipt.id}",
        bank_account_id=bank_account.id if bank_account else None,
        bank_transaction_id=reversal_bank_tx_id,
    )
    move = _add_move(db, ledger_id, source_type="receipt", source_id=receipt.id, lines=[
        (BANK_DEPOSITS, "202.00", "0"),
        (ACCOUNTS_RECEIVABLE, "0", "202.00"),
    ])
    db.commit()
    return receipt, reversal, move


def test_未建总账返回未运行且不建账(db):
    acc = models.Account(
        name="空账本", code="no_ledger_463", type="company",
        taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city",
    )
    db.add(acc)
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "not_run"
    assert data["items"] == []
    assert data["ledger"]["ledger_id"] is None
    assert data["ledger"]["account_name"] == "空账本"
    assert data["coverage"]["skipped"][0]["key"] == "vouchers"
    assert "未建总账" in data["coverage"]["skipped"][0]["reason"]
    assert "未运行" in data["ai_instruction"]
    assert "不能读作已核清" in data["coverage"]["note"]
    # 只读：检查不得顺手建账
    assert db.query(mf.Ledger).filter(mf.Ledger.code == "no_ledger_463").first() is None


def test_缺失的银行流水标未找到且不补零(db, account):
    acc, ledger_id = account
    bank = _bank_account(db, acc.id)
    receipt, _reversal, _move = _reversed_receipt_state(
        db, acc.id, ledger_id, bank_account=bank,
        receipt_bank_tx_id=None, reversal_bank_tx_id=None,
    )

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "differences_found"
    assert data["summary"]["total"] == 1
    item = data["items"][0]
    assert item["root_cause"] == "reversed_receipt_voucher_active"
    assert len(item["related_transactions"]) == 2
    for tx in item["related_transactions"]:
        assert tx["found"] is False
        assert tx["status_label"] == "未找到"
        assert tx["id"] is None
        assert tx["amount"] is None
        assert tx["signed_amount"] is None
        assert tx["date"] is None
    assert any("流水未找到" in note for note in item["notes"])
    missing_voucher = item["related_vouchers"][1]
    assert missing_voucher["found"] is False
    assert missing_voucher["status_label"] == "未找到"
    assert missing_voucher["amount"] is None
    assert missing_voucher["route"] is None
    routes = [entry["route"] for entry in item["handling_entry"]["entries"] if "route" in entry]
    assert all("None" not in route for route in routes)
    assert "/funds/transactions" in routes
    assert receipt.bank_account_id == bank.id


def test_无银行账户收款不误报缺失流水(db, account):
    acc, ledger_id = account
    _receipt_row, _reversal, _move = _reversed_receipt_state(db, acc.id, ledger_id)

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "differences_found"
    item = data["items"][0]
    assert item["related_transactions"] == []
    assert item["cash_records"][0]["bank_account_id"] is None
    assert any("无银行账户" in note for note in item["notes"])
    assert item["actual_value"] == "202.00"
    assert item["difference_direction"] == "overstated"


def test_同根因两张原凭证只出一条差异且不重复计数(db, account):
    acc, ledger_id = account
    receipt = _receipt(db, acc.id, "202.00", description="虚构收款")
    _receipt(db, acc.id, "-202.00", description=f"冲销收款 #{receipt.id}")
    _add_move(db, ledger_id, source_type="receipt", source_id=receipt.id, lines=[
        (BANK_DEPOSITS, "202.00", "0"),
        (ACCOUNTS_RECEIVABLE, "0", "202.00"),
    ])
    _add_move(db, ledger_id, source_type="receipt", source_id=receipt.id, lines=[
        (BANK_DEPOSITS, "50.00", "0"),
        (ACCOUNTS_RECEIVABLE, "0", "50.00"),
    ])
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["summary"]["total"] == 1
    assert data["summary"]["by_direction"]["overstated"]["count"] == 1
    assert data["summary"]["by_direction"]["overstated"]["amount"] == "252.00"
    item = data["items"][0]
    assert item["difference_amount"] == "252.00"
    assert item["actual_value"] == "252.00"
    # 两张原凭证各自配一条「应有反向凭证未找到」
    assert len(item["related_vouchers"]) == 4
    assert [v["role"] for v in item["related_vouchers"]] == [
        "original", "reversal_entry", "original", "reversal_entry",
    ]
    assert all(v["found"] is False for v in item["related_vouchers"] if v["role"] == "reversal_entry")


def test_冲销记录指向的原收款未找到进入待核(db, account):
    acc, _ledger_id = account
    mirror = _receipt(db, acc.id, "-202.00", description="冲销收款 #9999")
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["items"] == []
    assert data["status"] == "needs_review"
    assert len(data["coverage"]["skipped"]) == 1
    skipped = data["coverage"]["skipped"][0]
    assert skipped["key"] == "reversed_receipt_missing_original"
    assert f"#{mirror.id}" in skipped["label"]
    assert "#9999" in skipped["reason"]
    assert "未找到" in skipped["reason"]
    assert "待核" in data["ai_instruction"]
    assert "不能读作已核清" in data["ai_instruction"]


def test_正常冲红后不报差异(db, account):
    acc, ledger_id = account
    receipt, _reversal, move = _reversed_receipt_state(db, acc.id, ledger_id)
    _add_move(
        db, ledger_id, source_type="receipt", source_id=receipt.id,
        is_reversal=True, reversed_entry_id=move.id, name="冲红-记-1",
        lines=[
            (ACCOUNTS_RECEIVABLE, "202.00", "0"),
            (BANK_DEPOSITS, "0", "202.00"),
        ],
    )
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "passed"
    assert data["items"] == []
    assert data["summary"]["total"] == 0
    assert data["summary"]["by_direction"]["overstated"]["amount"] is None
    assert data["summary"]["by_direction"]["understated"]["amount"] is None
    assert data["coverage"]["scanned"][0] == {
        "key": "reversed_receipts", "label": "已冲销收款", "count": 1,
    }


def test_已冲销付款方向为总账少计(db, account):
    acc, ledger_id = account
    bank = _bank_account(db, acc.id)
    payment = _payment(db, acc.id, "100.00", description="虚构付款", bank_account_id=bank.id)
    _payment(
        db, acc.id, "-100.00", description=f"冲销付款 #{payment.id}",
        bank_account_id=bank.id,
    )
    _add_move(db, ledger_id, source_type="payment", source_id=payment.id, lines=[
        (ACCOUNTS_PAYABLE, "100.00", "0"),
        (BANK_DEPOSITS, "0", "100.00"),
    ])
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "differences_found"
    item = data["items"][0]
    assert item["root_cause"] == "reversed_payment_voucher_active"
    assert item["expected_value"] == "0.00"
    assert item["actual_value"] == "-100.00"
    assert item["difference_amount"] == "-100.00"
    assert item["difference_direction"] == "understated"
    assert item["difference_direction_label"] == "总账少计"
    assert item["anchor_account"]["account_code"] == BANK_DEPOSITS
    effects = {row["account_code"]: row for row in item["account_effects"]}
    assert effects[BANK_DEPOSITS]["direction"] == "understated"
    assert effects[ACCOUNTS_PAYABLE]["direction"] == "understated"


def test_私人垫付付款无银行流水时按往来科目判方向(db, account):
    acc, ledger_id = account
    payment = _payment(db, acc.id, "100.00", description="虚构垫付付款")
    _payment(db, acc.id, "-100.00", description=f"冲销付款 #{payment.id}")
    _add_move(db, ledger_id, source_type="payment", source_id=payment.id, lines=[
        (ACCOUNTS_PAYABLE, "100.00", "0"),
        (OTHER_PAYABLES, "0", "100.00"),
    ])
    db.commit()

    data = missed_reversal_check(db, acc.id)

    item = data["items"][0]
    assert item["root_cause"] == "reversed_payment_voucher_active"
    assert item["anchor_account"]["account_code"] == ACCOUNTS_PAYABLE
    assert item["difference_direction"] == "understated"
    assert item["actual_value"] == "100.00"
    assert "多计 100.00" in item["direction_summary"]
    assert "少计 100.00" in item["direction_summary"]
    assert item["related_transactions"] == []


def test_多条差异的key按根因原记录区分互不重复(db, account):
    acc, ledger_id = account
    for amount in ("202.00", "50.00"):
        receipt = _receipt(db, acc.id, amount, description="虚构收款")
        _receipt(db, acc.id, f"-{amount}", description=f"冲销收款 #{receipt.id}")
        _add_move(db, ledger_id, source_type="receipt", source_id=receipt.id, lines=[
            (BANK_DEPOSITS, amount, "0"),
            (ACCOUNTS_RECEIVABLE, "0", amount),
        ])
    db.commit()

    data = missed_reversal_check(db, acc.id)

    assert data["summary"]["total"] == 2
    keys = [item["key"] for item in data["items"]]
    assert len(set(keys)) == 2
    assert all(key.startswith("reversed_receipt_voucher_active:receipt:") for key in keys)
    assert data["summary"]["by_direction"]["overstated"]["amount"] == "252.00"


def test_检查只读_不产生新增修改删除(db, account):
    acc, ledger_id = account
    bank = _bank_account(db, acc.id)
    receipt, reversal, move = _reversed_receipt_state(
        db, acc.id, ledger_id, bank_account=bank,
    )
    db.commit()
    before = {
        "moves": db.query(AccountMove).count(),
        "lines": db.query(AccountMoveLine).count(),
        "receipts": [(row.id, Decimal(str(row.amount_l1)), row.description)
                     for row in db.query(models.Receipt).order_by(models.Receipt.id)],
        "move_ids": [(row.id, row.state, bool(row.is_reversal), row.reversed_entry_id)
                     for row in db.query(AccountMove).order_by(AccountMove.id)],
        "receipt_ids": (receipt.id, reversal.id),
        "move_id": move.id,
    }

    data = missed_reversal_check(db, acc.id)

    assert data["status"] == "differences_found"
    assert list(db.new) == []
    assert list(db.dirty) == []
    assert list(db.deleted) == []
    after = {
        "moves": db.query(AccountMove).count(),
        "lines": db.query(AccountMoveLine).count(),
        "receipts": [(row.id, Decimal(str(row.amount_l1)), row.description)
                     for row in db.query(models.Receipt).order_by(models.Receipt.id)],
        "move_ids": [(row.id, row.state, bool(row.is_reversal), row.reversed_entry_id)
                     for row in db.query(AccountMove).order_by(AccountMove.id)],
        "receipt_ids": (receipt.id, reversal.id),
        "move_id": move.id,
    }
    assert after == before
