"""项目读侧：共享候选清单与凭证的实际账套所有权，不隐式初始化总账。"""
import models
from account_codes import PRODUCTION_COST
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger, require_gl_ledger_owner
from lineage import reads
from models_finance import AccountMove
from operation_result import EntityType
from services.finance_reads import existing_ledger_id
from utils import Q2
from utils.price import ROUND_HALF_UP


def _authorized_gl_id(db, account_id: int):
    scope = require_authorized_ledger(db, account_id=account_id, write=False)
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id != scope.gl_ledger_id:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    if ledger_id is not None:
        require_gl_ledger_owner(db, scope, ledger_id)
    return ledger_id


def project_vouchers(db, account_id: int, entries) -> dict[int, AccountMove]:
    """凭证引用必须可回查本账套；不把错关联的编号或日期展示为真实来源。"""
    ledger_id = _authorized_gl_id(db, account_id)
    voucher_ids = {entry.voucher_ref for entry in entries if entry.voucher_ref}
    if not voucher_ids:
        return {}
    if ledger_id is None:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    vouchers = {
        row.id: row for row in db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.id.in_(voucher_ids),
        ).all()
    }
    if set(vouchers) != voucher_ids:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    return vouchers


@reads(models.PersonalAdvance.amount_l1)
@reads(models.PersonalAdvance.amount_l2)
@reads(models.PersonalAdvance.advance_date_l1)
def collectable_advances(db, account_id: int) -> dict:
    """网页与助手共享可关联的垫付候选；金额取原单确定的录入/派生形态。"""
    ledger_id = _authorized_gl_id(db, account_id)
    if ledger_id is None:
        return {
            "total": 0,
            "items": [],
            "ledger_state": "not_initialized",
            "note": "本账套的总账尚未初始化，垫付凭证候选待核实；不是已核实没有垫付。",
        }

    collected = {
        row.source_id: row.id for row in db.query(
            models.ProjectCostEntry.source_id, models.ProjectCostEntry.id).filter(
            models.ProjectCostEntry.account_id == account_id,
            models.ProjectCostEntry.source_type == EntityType.PERSONAL_ADVANCE.value,
        ).all()
    }
    advances = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.debit_account_code == PRODUCTION_COST,
        models.PersonalAdvance.is_reversed.is_(False),
    ).order_by(models.PersonalAdvance.id).all()
    vouchers = {
        row.source_id: row.id for row in db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.PERSONAL_ADVANCE.value,
            AccountMove.is_reversal.is_(False),
            AccountMove.state == "posted",
        ).all()
    }
    items = []
    for advance in advances:
        items.append({
            "id": advance.id,
            "advance_no": advance.advance_no,
            "advancer_name": advance.advancer_name,
            "amount": float(advance.amount.quantize(Q2, rounding=ROUND_HALF_UP)),
            "advance_date": (advance.advance_date_l1.isoformat() if advance.advance_date_l1 else None),
            "description": advance.description or "",
            "voucher_ref": vouchers.get(advance.id),
            "collected_entry_id": collected.get(advance.id),
            "collectable": advance.id not in collected and advance.id in vouchers,
        })
    return {
        "total": len(items),
        "items": items,
        "ledger_state": "ready",
        "note": (f"只列借方为 {PRODUCTION_COST} 生产成本、未冲红的垫付单；"
                 "有已过账凭证且尚未归集的单据可选择（一张垫付单按原额只归集一次）。"),
    }
