"""GT-D01：一般纳税人期初留抵必须包含「转出未交增值税」借方。

验收事实（独立复算日志）：
    1 月 销项 1560 / 进项 1300 → 应纳 260，转出未交 260
    2 月 销项 2600 / 进项 1300 → 应纳 1300，转出未交 1300
    3 月 销项  260 / 进项 6500 → 留抵 6240
    4 月 销项 6500 / 进项    0 → 应纳 260（6500 − 6240）
修复前只算 222102 − 222101，漏掉 222106 借方 1560，4 月留抵 4680、应纳 1820。
"""
from datetime import date, datetime
from test_support.period_source import explicit_test_period_id
from decimal import Decimal

import models
import models_finance
from crud.finance.tax_declarations import compute_carry_forward
from finance_integration import get_or_create_ledger_id
from services.taxpayer_history import record_type_change

ACCOUNT_ID = 1


def _la(db, ledger_id, code):
    return db.query(models_finance.LedgerAccount).filter(
        models_finance.LedgerAccount.ledger_id == ledger_id,
        models_finance.LedgerAccount.code == code).one().id


def _move(db, ledger_id, when, name, lines):
    move = models_finance.AccountMove(
        ledger_id=ledger_id, name=name, move_type="manual", date_l1=when, state="draft")
    db.add(move)
    db.flush()
    db.add_all([
        models_finance.AccountMoveLine(
            move_id=move.id, ledger_account_id=_la(db, ledger_id, code),
            debit_l2=Decimal(debit), credit_l2=Decimal(credit))
        for code, debit, credit in lines
    ])
    db.flush()
    move.state = "posted"
    db.flush()


def _seed(db):
    account = db.query(models.Account).filter(models.Account.id == ACCOUNT_ID).one()
    if account.taxpayer_type_l3 != "general":
        record_type_change(db, account, "general", effective_date=date(2025, 12, 1),
                           basis="测试：2026 年起一般纳税人")
        db.flush()
    ledger_id = get_or_create_ledger_id(db, ACCOUNT_ID)
    # 1 月：进项 1300 / 销项 1560 / 转出未交 260
    _move(db, ledger_id, date(2026, 1, 31), "2026-01 进项", [("222102", "1300", "0")])
    _move(db, ledger_id, date(2026, 1, 31), "2026-01 销项", [("222101", "0", "1560")])
    _move(db, ledger_id, date(2026, 1, 31), "2026-01 转出未交", [("222106", "260", "0"), ("222107", "0", "260")])
    # 2 月：进项 1300 / 销项 2600 / 转出未交 1300
    _move(db, ledger_id, date(2026, 2, 28), "2026-02 进项", [("222102", "1300", "0")])
    _move(db, ledger_id, date(2026, 2, 28), "2026-02 销项", [("222101", "0", "2600")])
    _move(db, ledger_id, date(2026, 2, 28), "2026-02 转出未交", [("222106", "1300", "0"), ("222107", "0", "1300")])
    # 3 月：进项 6500 / 销项 260，形成留抵 6240
    _move(db, ledger_id, date(2026, 3, 31), "2026-03 进项", [("222102", "6500", "0")])
    _move(db, ledger_id, date(2026, 3, 31), "2026-03 销项", [("222101", "0", "260")])
    # 4 月：只有销项 6500
    _move(db, ledger_id, date(2026, 4, 30), "2026-04 销项", [("222101", "0", "6500")])
    db.commit()
    return account


def test_april_opening_carry_includes_transfer_out(client, db):
    account = _seed(db)

    carry = compute_carry_forward(db, account, datetime(2026, 4, 1))
    assert carry == Decimal("6240.00")


def test_april_payable_after_carry(client, db):
    _seed(db)

    from engine_tax import TaxAccrualEngine
    result = TaxAccrualEngine(db).execute(ACCOUNT_ID, "2026-04", account_period_id=explicit_test_period_id(db, ACCOUNT_ID, "2026-04"))

    assert Decimal(str(result["curr_vat"])) == Decimal("260.00")


def test_may_opening_carry_is_zero_after_april_paid(client, db):
    """4 月应纳 260 转出后，5 月期初留抵为 0——不能把已缴月份再算成留抵。"""
    account = _seed(db)

    from engine_tax import TaxAccrualEngine
    TaxAccrualEngine(db).execute(ACCOUNT_ID, "2026-04", account_period_id=explicit_test_period_id(db, ACCOUNT_ID, "2026-04"))

    assert compute_carry_forward(db, account, datetime(2026, 5, 1)) == Decimal("0.00")
