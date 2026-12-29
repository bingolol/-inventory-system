"""222104 旧附加税汇总科目的历史余额审计与迁移。

不删除历史凭证：余额为 0 时只停用科目；非 0 时必须由账务人员拆成
222110/222111/222112 三部分后生成一笔重分类调整凭证；无法拆分时保持原状并标记待核实。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import func, text

from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from engine_ledger import LedgerEngine
from signed_ledger_view import SIGNED_BALANCE_SQL
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from utils.period import period_hash


LEGACY_CODE = "222104"
TARGET_CODES = ("222110", "222111", "222112")
SOURCE_MODEL = "tax_222104_migration"


def audit_222104(db, ledger_id: int) -> dict:
    """返回旧科目借贷合计、凭证行数与带号余额（方向按科目类型定号）。"""
    account = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == LEGACY_CODE,
    ).first()
    if not account:
        return {
            "exists": False, "ledger_account_id": None,
            "debit": Decimal("0.00"), "credit": Decimal("0.00"),
            "balance": Decimal("0.00"), "line_count": 0,
        }

    debit, credit, line_count = db.query(
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
        func.count(AccountMoveLine.id),
    ).filter(AccountMoveLine.ledger_account_id == account.id).one()
    debit, credit = _d(debit).quantize(Q2, rounding=ROUND_HALF_UP), _d(credit).quantize(Q2, rounding=ROUND_HALF_UP)
    # 余额方向由带号视图按科目类型定号，不在这里重算一遍符号
    balance = _d(db.execute(
        text(SIGNED_BALANCE_SQL), {"ledger_account_id": account.id}
    ).scalar()).quantize(Q2, rounding=ROUND_HALF_UP)
    return {
        "exists": True,
        "ledger_account_id": account.id,
        "is_active": bool(account.is_active),
        "debit": debit,
        "credit": credit,
        "balance": balance,
        "line_count": int(line_count or 0),
    }


def apply_222104_migration(db, ledger_id: int, urban: Decimal = Decimal("0"),
                           education: Decimal = Decimal("0"), local: Decimal = Decimal("0"),
                           move_date: date | None = None,
                           notes: str = "") -> dict:
    """按拆分数生成 222104 → 222110/111/112 重分类凭证并停用旧科目。

    - 余额为 0：只停用，不改历史凭证。
    - 余额非 0 且未提供拆分：返回 needs_review，不做任何写入。
    - 拆分合计必须等于余额，否则拒绝。
    """
    result = audit_222104(db, ledger_id)
    if not result["exists"]:
        return {"status": "absent", "audit": result}
    if not result["is_active"]:
        return {"status": "already_inactive", "audit": result}

    account = db.query(LedgerAccount).filter(LedgerAccount.id == result["ledger_account_id"]).one()
    balance = result["balance"]

    if balance <= Q2 and balance >= -Q2:
        account.is_active = False
        db.flush()
        return {"status": "deactivated_zero_balance", "audit": result}

    parts = {
        "222110": _d(urban).quantize(Q2, rounding=ROUND_HALF_UP),
        "222111": _d(education).quantize(Q2, rounding=ROUND_HALF_UP),
        "222112": _d(local).quantize(Q2, rounding=ROUND_HALF_UP),
    }
    if all(amount <= Q2 for amount in parts.values()):
        return {"status": "needs_review", "audit": result,
                "message": "222104 余额非 0，必须提供城建税/教育费附加/地方教育附加拆分金额"}
    if sum(parts.values()) != balance:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"222104 余额 {balance} 与拆分合计 {sum(parts.values())} 不一致，拒绝迁移"},
        )

    source_id = period_hash(str(ledger_id), "tax_222104_migration")
    existing = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == SOURCE_MODEL,
        AccountMove.source_id == source_id,
    ).first()
    if existing:
        account.is_active = False
        db.flush()
        return {"status": "already_migrated", "audit": result, "move_id": existing.id}

    if any(amount < 0 for amount in parts.values()):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "222104 迁移拆分金额不能为负；如为借方余额请先人工核实"},
        )

    move = AccountMove(
        ledger_id=ledger_id,
        name=f"222104迁移-{move_date or date.today()}",
        move_type="manual",
        date_l1=move_date or date.today(),
        state="draft",
        source_type=SOURCE_MODEL,
        source_id=source_id,
        amount_total_l2=balance,
    )
    db.add(move)
    db.flush()

    ledger_engine = LedgerEngine(db)
    debit_line = AccountMoveLine(
        move_id=move.id, ledger_account_id=account.id,
        debit_l2=balance, credit_l2=Decimal("0"),
    )
    db.add(debit_line)
    db.flush()
    ledger_engine.update_balance(debit_line)

    for code, amount in parts.items():
        if amount <= Q2:
            continue
        target = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).first()
        if not target:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"迁移目标科目 {code} 不存在，无法迁移 222104"},
            )
        line = AccountMoveLine(
            move_id=move.id, ledger_account_id=target.id,
            debit_l2=Decimal("0"), credit_l2=amount,
        )
        db.add(line)
        db.flush()
        ledger_engine.update_balance(line)

    move.state = "posted"
    account.is_active = False
    db.flush()
    return {"status": "migrated", "audit": result, "move_id": move.id, "parts": parts,
            "notes": notes}
