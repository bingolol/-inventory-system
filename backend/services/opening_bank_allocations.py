"""Canonical source facts for bank opening allocations; no posting/calculated balance shortcut."""
from enums import AccountMoveState
from utils.price import ROUND_HALF_UP
from operation_result import EntityType
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import models
from errors import BusinessError, ErrorCode
from utils import Q2


PENDING = "pending"
ALLOCATED = "allocated"
NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class BankAllocationFact:
    bank_account_id: int
    amount: Decimal


def _money(value) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初银行分配金额不是有效十进制金额"}) from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("9999999999.99"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初银行金额超出非负有效金额范围"})
    if amount != amount.quantize(Q2, rounding=ROUND_HALF_UP):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初银行金额必须精确到分；不能以舍入消除差额"})
    return amount.quantize(Q2, rounding=ROUND_HALF_UP)


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def resolve_bank_items(db, account_id, total, items, *, allow_unique=False, allow_pending=False):
    """权限/金额范围以当前明确银行ID及真实输入为准；只有当前唯一户可兼容旧新建输入。"""
    total = _money(total)
    banks = db.query(models.BankAccount.id).filter_by(account_id=account_id).all()
    valid_ids = {row.id for row in banks}
    if not items:
        if total == 0:
            return ()
        if allow_unique and len(valid_ids) == 1:
            return (BankAllocationFact(next(iter(valid_ids)), total),)
        if allow_pending and not valid_ids:
            return ()
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_items", "field_label": "期初银行各户实际分配明细"})
    plan = {}
    for item in items:
        bank_id = _field(item, "bank_account_id")
        if isinstance(bank_id, bool) or not isinstance(bank_id, int) or bank_id not in valid_ids:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": bank_id})
        amount = _money(_field(item, "amount"))
        if amount <= 0 or bank_id in plan:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "期初银行分配每户只一条正金额；零不伪造明细，不能重复银行账户"})
        plan[bank_id] = amount
    if sum(plan.values(), Decimal("0.00")) != total:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初银行分配合计必须与银行期初总额严格相等"})
    return tuple(BankAllocationFact(bank_id, plan[bank_id]) for bank_id in sorted(plan))


def load_opening(db, account_id, opening_id):
    opening = db.query(models.OpeningBalance).filter_by(account_id=account_id, id=opening_id).first()
    if opening is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "当前账本的原期初记录不存在"})
    return opening


def read_allocations(db, opening):
    """Return verified raw allocation facts, never synthesize legacy missing rows."""
    rows = db.query(models.OpeningBalanceBankAllocation).filter_by(
        opening_balance_id=opening.id,
    ).order_by(models.OpeningBalanceBankAllocation.bank_account_id).all()
    if any(row.account_id != opening.account_id for row in rows):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初分配存在归属冲突，请核对原始依据"})
    banks = {row.id for row in db.query(models.BankAccount.id).filter_by(account_id=opening.account_id)}
    if any(row.bank_account_id not in banks for row in rows):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初分配银行账户归属缺失，请核对原始依据"})
    if rows:
        total = _money(opening.bank_balance_l1)
        if (opening.bank_allocation_status != ALLOCATED
                or len({row.bank_account_id for row in rows}) != len(rows)
                or any(_money(row.amount_l1) <= 0 for row in rows)
                or sum((_money(row.amount_l1) for row in rows), Decimal("0.00")) != total):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "原期初分户事实与总额或状态不一致，需核对"})
    elif opening.bank_allocation_status == ALLOCATED:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "原期初标为已分配但缺分户来源明细，需核对"})
    return rows


def allocation_snapshot(db, openings):
    """Use actual source rows; legacy nonzero unknown is not an implicit allocation."""
    by_bank = {}
    pending_total = Decimal("0.00")
    for ob in openings:
        total = _money(ob.bank_balance_l1)
        rows = read_allocations(db, ob)
        if rows:
            for row in rows:
                by_bank[row.bank_account_id] = by_bank.get(row.bank_account_id, Decimal("0.00")) + _money(row.amount_l1)
        elif total != 0:
            if ob.bank_allocation_status != PENDING:
                raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                    data={"field": "bank_allocation_status",
                                          "field_label": "旧期初逐户银行实际分配依据（未知待核）"})
            pending_total += total
    return by_bank, pending_total


def persist_allocations(db, opening, plan):
    """Write only bank source references and source state, no vouchers/bank movements."""
    total = _money(opening.bank_balance_l1)
    if plan and sum((f.amount for f in plan), Decimal("0.00")) != total:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "期初银行分配来源与原总额不一致"})
    for f in plan:
        db.add(models.OpeningBalanceBankAllocation(
            account_id=opening.account_id, opening_balance_id=opening.id,
            bank_account_id=f.bank_account_id, amount_l1=f.amount,
        ))
    # 物理保护必须能看见已插入、且合计等于原始总额的分户行，才可从 pending 进到 allocated。
    db.flush()
    state = ALLOCATED if plan else (PENDING if total > 0 else NOT_APPLICABLE)
    if opening.bank_allocation_status != state:
        opening.bank_allocation_status = state
        db.flush()


def binding_replay(db, account_id, opening_id, bank_items):
    opening = load_opening(db, account_id, opening_id)
    # 已存在原次完整分配即为精确复核，后续冲红也不重新写入。
    if opening.bank_allocation_status != ALLOCATED:
        return None
    selected = resolve_bank_items(db, account_id, opening.bank_balance_l1, bank_items)
    rows = read_allocations(db, opening)
    original = tuple(BankAllocationFact(row.bank_account_id, _money(row.amount_l1)) for row in rows)
    if original != selected:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
                            data={"details": "期初银行分配已绑定且事实不同；通过正式期初更正，不重复绑定"})
    return binding_result(opening, rows, replayed=True)


def binding_result(opening, rows, *, replayed=False):
    return {"opening_id": opening.id, "bank_allocation_status": opening.bank_allocation_status,
            "bank_items": [{"bank_account_id": r.bank_account_id, "amount": str(r.amount_l1),
                            "allocation_id": r.id} for r in rows],
            "idempotent_replay": replayed, "opening_reversed": bool(opening.is_reversed)}


def validate_binding_source(db, account_id, opening_id):
    """Return exact pending source; reject historical uncertainty and later financial use."""
    from account_codes import BANK_DEPOSITS
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from models_bank import BankReconciliation
    from services.accounting_periods import is_period_closed, get_ledger
    from sqlalchemy import or_

    opening = load_opening(db, account_id, opening_id)
    if (opening.is_reversed or opening.bank_allocation_status != PENDING
            or read_allocations(db, opening) or _money(opening.bank_balance_l1) <= 0):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "仅新录、有效且明确待分配的非零期初可一次绑定；旧未知或已绑定需正式核对/更正"})
    ledger = get_ledger(db, account_id)
    if ledger is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "ledger", "field_label": "原期初过账账簿"})
    if is_period_closed(db, account_id, opening.date_l1):
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,
                            data={"period": opening.date_l1.strftime("%Y-%m"), "action": "绑定期初银行分配"})
    originals = db.query(AccountMove).filter_by(
        ledger_id=ledger.id, source_type=EntityType.OPENING_BALANCE.value, source_id=opening.id,
        is_reversal=False, state=AccountMoveState.POSTED,
    ).all()
    if len(originals) != 1 or originals[0].date_l1 != opening.date_l1:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "opening_move", "field_label": "唯一有效原期初凭证"})
    original = originals[0]
    if db.query(AccountMove.id).filter_by(
        ledger_id=ledger.id, reversed_entry_id=original.id, is_reversal=True, state=AccountMoveState.POSTED,
    ).first():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "原期初凭证已冲红，不能继续绑定"})
    lines = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == ledger.id,
             LedgerAccount.code == BANK_DEPOSITS).all()
    booked = sum((Decimal(str(d or 0)) - Decimal(str(c or 0)) for d,c in lines), Decimal("0.00"))
    if booked != _money(opening.bank_balance_l1):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "原期初实际银行存款凭证与原始总额不一致，不能绑定"})
    # 真实银行业务或既有调节表已发生时，不能以绑定历史来源的方式静默
    # 改动曾经的逐户期初。未知旧源也不能冒充新pending。
    has_bank_tx = db.query(models.BankTransaction.id).filter_by(account_id=account_id).first() is not None
    has_rec = db.query(BankReconciliation.id).filter_by(account_id=account_id).first() is not None
    has_other_bank_move = db.query(AccountMoveLine.id).join(AccountMove, AccountMove.id == AccountMoveLine.move_id).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMove.ledger_id == ledger.id, LedgerAccount.ledger_id == ledger.id,
             LedgerAccount.code == BANK_DEPOSITS, AccountMove.state == "posted",
             or_(AccountMove.source_type != EntityType.OPENING_BALANCE.value, AccountMove.source_type.is_(None))).first() is not None
    if has_bank_tx or has_rec or has_other_bank_move:
        raise BusinessError(code=ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED,
                            data={"details": "期初之后已有银行业务或调节历史，不能自动回填分户；请核对并正式更正"})
    from services.bank_book_balance import read_bank_book_balances_for_opening_binding

    balances = read_bank_book_balances_for_opening_binding(db, account_id, opening.id)
    if balances["status"] != "known" or any(amount != 0 for amount in balances["bank_balances"].values()):
        raise BusinessError(code=ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED,
                            data={"details": "原期初之外的真实银行账载余额非零或归属未核实，不能绑定",
                                  "reason_code": balances.get("reason_code") or "opening_other_bank_balance_nonzero"})
    return opening


def require_zero_unallocated_banks(bank_rows):
    """Caller supplies current cache snapshot only as refusal guard, never as source amount."""
    if any(balance is None or _money(balance) != 0 for _, balance in bank_rows):
        raise BusinessError(code=ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED,
                            data={"details": "银行已有非零/未知账内余额，不能重复承接待分配期初；请核对历史来源"})


def validate_binding(db, account_id, opening_id, bank_items):
    opening = validate_binding_source(db, account_id, opening_id)
    return opening, resolve_bank_items(db, account_id, opening.bank_balance_l1, bank_items)


def preview_opening_bank_binding(db, account_id, opening_id, bank_items):
    """MCP只读预演与正式绑定共用原单、原凭证、影响日期、实际余额核验。"""
    replay = binding_replay(db, account_id, opening_id, bank_items)
    if replay is not None:
        return replay
    opening, plan = validate_binding(db, account_id, opening_id, bank_items)
    return {
        "opening_id": opening.id, "bank_items": [
            {"bank_account_id": f.bank_account_id, "amount": str(f.amount)} for f in plan
        ], "bank_allocation_status": "pending", "idempotent_replay": False,
    }
