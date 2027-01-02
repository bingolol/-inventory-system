"""项目读侧：台账候选、实际来源、幂等与项目归集准备，不写业务或隐式初始化总账。"""
from decimal import Decimal
from typing import Any

import models
from account_codes import ACCOUNTS_PAYABLE, INVENTORY_ACCOUNT_CODES, OTHER_PAYABLES, PRODUCTION_COST
from domain.idempotency_keys import normalize_key
from domain.ledger_sign import signed_by_side
from domain.project_cost import missing_pending_details, needs_pending_details, pending_details_text
from enums import (
    AccountMoveState, LABOR_ENGAGEMENT_VALUES, LaborEngagement, OrderStatus,
    PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS, PROJECT_COST_CHANNEL_VALUES,
    PROJECT_COST_FORBIDDEN_SOURCE_TYPES, PROJECT_COST_SELF_POSTED_SOURCES,
    ProjectCostChannel, ProjectCostEntryType, ProjectStatus,
)
from errors import BusinessError, ErrorCode, legal_values_text
from ledger_authority import require_authorized_ledger, require_gl_ledger_owner
from lineage import reads
from models import StockMove
from models_finance import AccountMove
from operation_result import EntityType
from schemas.project import ProjectCostEntryCreate, ProjectIssueCreate
from services.finance_reads import existing_ledger_id
from utils import Q2, _d
from utils.price import ROUND_HALF_UP


def _authorized_gl_id(db, account_id: int):
    scope = require_authorized_ledger(db, account_id=account_id, write=False)
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id != scope.gl_ledger_id:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    if ledger_id is not None:
        require_gl_ledger_owner(db, scope, ledger_id)
    return ledger_id


def require_project_transfer_target(batch, expected_project_id: int | None) -> None:
    """红冲目标项目必须与同账实际批次一致；不可用请求项目冒替原件。"""
    if expected_project_id is not None and batch.project_id != expected_project_id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "所选结转批次与当前核对项目不一致，请重新读取项目台账"})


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


_SOURCE_LABELS = {
    EntityType.SALE_ORDER.value: "销售单",
    f"{EntityType.SALE_ORDER.value}_reversal": "销售单冲红",
    EntityType.SALE_RETURN.value: "销售退货单",
    EntityType.EXPENSE.value: "费用单",
    EntityType.PERSONAL_ADVANCE.value: "个人垫付单",
}


def _source_label(source_type: str, source_id: int) -> str:
    return f"{_SOURCE_LABELS.get(source_type, source_type)} #{source_id}"


def get_active_project(db: Any, account_id: int, project_id: int) -> models.Project:
    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.account_id == account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                            data={"project_id": project_id})
    if project.status != ProjectStatus.ACTIVE:
        raise BusinessError(code=ErrorCode.PROJECT_CLOSED_FOR_ISSUE,
                            data={"project_name": project.name, "status": project.status})
    return project


def issue_inventory_account_code(db: Any, account_id: int, product_id: int) -> str:
    """从采购分类真相源取该商品入库时使用的存货科目；缺失就拒绝，不猜 1405。"""
    codes = {
        row[0] for row in db.query(models.PurchaseOrder.inventory_account_code_l3).join(
            models.PurchaseItem, models.PurchaseItem.order_id == models.PurchaseOrder.id,
        ).filter(
            models.PurchaseOrder.account_id == account_id,
            models.PurchaseItem.product_id == product_id,
            models.PurchaseOrder.status == OrderStatus.COMPLETED,
            models.PurchaseOrder.inventory_account_code_l3.isnot(None),
        ).distinct().all()
    }
    if not codes:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={
                "field": "PurchaseOrder.inventory_account_code_l3",
                "field_label": "采购存货科目",
                "product_id": product_id,
            },
            ai_instruction=(
                "STOP_RETRYING. 该商品没有可用的采购分类（1403/1405），不得默认按 1405 记账；"
                "请先核对并补齐采购单的 inventory_account_code 后再领用。"
            ),
        )
    if len(codes) > 1 or next(iter(codes)) not in INVENTORY_ACCOUNT_CODES:
        raise BusinessError(code=ErrorCode.INTAKE_CLASSIFICATION_CONFLICT)
    return next(iter(codes))


def find_advance_collections(db: Any, account_id: int, advance_id: int) -> list:
    """引用这张个人垫付单的归集行（垫付单冲红前的共用查询，#167）。

    归集行沿用垫付单 借 4001/贷 2241 的凭证：垫付单被冲红会把 4001 冲走，
    归集行却仍计未结转，台账与总账当场脱节，所以那条线必须先问这里。
    """
    return db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.source_type == EntityType.PERSONAL_ADVANCE.value,
        models.ProjectCostEntry.source_id == advance_id,
    ).order_by(models.ProjectCostEntry.id).all()


def find_idempotent_entry(db: Any, account_id: int, idempotency_key: str | None):
    """按 (账本, 幂等键) 查已存在的归集行；命中返回首次记录，未命中返回 None。"""
    if not idempotency_key:
        return None
    return db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.idempotency_key == idempotency_key,
    ).first()


def matching_project_issue(db: Any, account_id: int, data: ProjectIssueCreate):
    """仅同账本、同原始事实才是重试。核对已过账来源，不按当前库存重算。"""
    key = normalize_key(data.idempotency_key)
    entry = find_idempotent_entry(db, account_id, key)
    if entry is None:
        return None

    move = None
    if (entry.entry_type == ProjectCostEntryType.ISSUE_MATERIALS
            and entry.source_type == EntityType.PROJECT_ISSUE.value
            and entry.project_id == data.project_id and (entry.notes or "") == data.notes):
        from services.general_ledger_identity import get_existing_ledger_id

        move = db.query(StockMove).join(
            AccountMove, AccountMove.source_id == StockMove.source_id,
        ).filter(
            AccountMove.id == entry.voucher_ref,
            AccountMove.ledger_id == get_existing_ledger_id(db, account_id),
            AccountMove.source_type == EntityType.PROJECT_ISSUE.value,
            AccountMove.state == "posted",
            AccountMove.date_l1 == data.issue_date,
            StockMove.account_id == account_id,
            StockMove.id == entry.source_id,
            StockMove.source_type == EntityType.PROJECT_ISSUE.value,
            StockMove.source_id == entry.id,
        ).first()
    if (move is None or move.product_id != data.product_id
            or move.quantity_l1 != -data.quantity or move.move_date_l1 is None
            or move.move_date_l1.date() != data.issue_date):
        project_name = db.query(models.Project.name).filter(
            models.Project.account_id == account_id,
            models.Project.id == entry.project_id,
        ).scalar()
        label = f"「{project_name}」" if project_name else f"项目 #{entry.project_id}"
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"entry_id": entry.id, "project_id": entry.project_id,
                  "details": f"已有{label}成本记录 #{entry.id}，"
                             "未能匹配本次领用。本次未更正，也未再次出库。"},
            ai_instruction=("STOP_RETRYING. 先核对原项目台账和凭证，同一笔改口不要换键另记。"
                            "如需更正，先核实原记录和可用的更正方式。"),
        )
    return entry


def _advance_not_collectable(advance_id: int, reason_label: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.PROJECT_ADVANCE_NOT_COLLECTABLE,
        data={"advance_id": advance_id, "reason_label": reason_label},
    )


def _collect_from_advance(db: Any, account_id: int, advance_id: int,
                          declared_amount: Decimal | None) -> tuple[Any, Decimal, int]:
    """个人垫付归集：金额与凭证都取自那张垫付单，归集行不再过第二遍账（#167）。

    可引用的垫付单有三个硬条件：本账本内、未冲红、借方是 4001 生产成本——
    借 1403/1405 的垫付买的是存货，那批货要由「项目领用」出库进 4001，不能直接挂归集行。
    """
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_id,
        models.PersonalAdvance.account_id == account_id,
    ).first()
    if advance is None:
        raise _advance_not_collectable(advance_id, "本账本查不到该垫付单")
    if advance.is_reversed:
        raise _advance_not_collectable(advance.id, "垫付单已冲红，凭证不再生效")
    if advance.debit_account_code != PRODUCTION_COST:
        raise _advance_not_collectable(
            advance.id,
            f"借方科目是 {advance.debit_account_code}，不是 {PRODUCTION_COST} 生产成本"
            "（存货类垫付请走「项目领用」出库，费用类垫付不要挂归集行）")
    amount = advance.amount.quantize(Q2, rounding=ROUND_HALF_UP)
    if declared_amount is not None and _d(declared_amount).quantize(Q2, rounding=ROUND_HALF_UP) != amount:
        raise BusinessError(
            code=ErrorCode.PROJECT_ADVANCE_AMOUNT_MISMATCH,
            data={"advance_id": advance.id, "amount": _d(declared_amount).quantize(Q2, rounding=ROUND_HALF_UP),
                  "advance_amount": amount},
        )

    from services.general_ledger_identity import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        raise _advance_not_collectable(advance.id, "总账真实归属尚未核实")
    vouchers = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.PERSONAL_ADVANCE.value,
        AccountMove.source_id == advance.id,
        AccountMove.is_reversal.is_(False), AccountMove.state == "posted",
    ).all()
    if len(vouchers) != 1:
        raise _advance_not_collectable(advance.id, "该垫付单缺少唯一正式原凭证，无法引用")
    voucher = vouchers[0]
    if db.query(AccountMove.id).filter_by(ledger_id=ledger_id,reversed_entry_id=voucher.id,
                                         is_reversal=True,state=AccountMoveState.POSTED).first() is not None:
        raise _advance_not_collectable(advance.id, "原垫付凭证已冲红，无法引用")
    from models_finance import AccountMoveLine, LedgerAccount
    lines = db.query(AccountMoveLine, LedgerAccount).join(LedgerAccount,
        LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == ledger_id).all()
    production = sum((signed_by_side(line.debit_l2, line.credit_l2, "net") for line, account in lines
                      if account.code == PRODUCTION_COST), Decimal("0"))
    payable = sum((signed_by_side(line.debit_l2, line.credit_l2, "credit_net") for line, account in lines
                   if account.code == OTHER_PAYABLES), Decimal("0"))
    if production != amount or payable != amount:
        raise _advance_not_collectable(advance.id, "原垫付4001/2241实际凭证金额与原单不一致")
    return advance, amount, voucher.id


def _hardware_entry_invalid(field_label: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
        data={"field_label": field_label},
    )


def assert_pending_labor_shape(data) -> None:
    """命令层闸门：用工性质待核只许关联已有垫付单，不能新开付款、不能代扣。

    与 schema 校验器同一套判据的第二道（pydantic 可被直构绕过，先例 #252/#290）：
    待核期间贷方科目与个税处理都未定，任何新过账形态都是先付再猜。
    """
    if data.labor_engagement != LaborEngagement.PENDING:
        return
    if data.personal_advance_id is None:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": "缺少 personal_advance_id（待核只许关联已有垫付单，不能新开付款）"},
        )
    if data.channel is not None:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": f"channel={data.channel}（待核期间不能新开付款通道）"},
        )
    if _d(data.withholding_tax_amount) > 0:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": "withholding_tax_amount（待核期间不代扣个税）"},
        )


def _require_hardware_notes(data) -> None:
    """无票硬件行必须留下说明：完全空白的说明拒绝，写了一半的由系统补齐标准说明。

    这条线的价值全在说明里：没有发票、没有明细，半年后能靠的就只剩这段文字。空白说明等于
    把「待核」这件事从记录里抹掉，所以拒绝并点名要求；而只要调用方写了暂称/暂估/待核中的
    任一部分，说明补全交给 `pending_details_text`，不逼着界面与 AI 逐字抄同一句话。
    """
    if not (data.notes or "").strip():
        raise BusinessError(
            code=ErrorCode.PROJECT_HARDWARE_NOTE_REQUIRED,
            data={"missing_fields": "、".join(missing_pending_details("", data.entry_type))},
        )


def _assert_hardware_entry_shape(data) -> None:
    """命令层闸门：无票硬件只能「关联已有垫付单」，不能自己过账（pydantic 可被直构绕过）。

    与 schema 校验器同一套判据的第二道：命令对象可以直接 new 出来，双计的承重位在下方的
    过账分支，所以闸门必须落在分支这边。判据只有一处措辞表，两处都调它。
    """
    if not needs_pending_details(data.entry_type):
        return
    if data.personal_advance_id is None:
        raise _hardware_entry_invalid("缺少 personal_advance_id（必须选已有垫付单）")
    if data.channel is not None:
        raise _hardware_entry_invalid(f"channel={data.channel}（该入口不能自己过账）")
    if data.partner_id is not None or data.partner_type is not None:
        raise _hardware_entry_invalid("partner_id/partner_type（不得虚构供应商）")
    if _d(data.withholding_tax_amount) > 0:
        raise _hardware_entry_invalid("withholding_tax_amount（无票硬件没有代扣个税）")
    if data.labor_engagement is not None:
        raise _hardware_entry_invalid("labor_engagement（无票硬件不是人工）")


def is_unpaid_outsource(data: ProjectCostEntryCreate) -> bool:
    return (data.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES
            and data.channel == ProjectCostChannel.PAYABLE
            and data.personal_advance_id is None)


def verify_unpaid_outsource_replay(db: Any, account_id: int,
                                   data: ProjectCostEntryCreate, entry) -> bool:
    """仅校验未付外包的同键重放；其它成本入口的原重放约定不变。"""
    from services.general_ledger_identity import get_existing_ledger_id

    proposed = is_unpaid_outsource(data)
    move = None
    lines = None
    if entry.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES:
        ledger_id = get_existing_ledger_id(db, account_id)
        move = db.query(AccountMove).filter(
            AccountMove.id == entry.voucher_ref, AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.PROJECT_COST_ENTRY.value,
            AccountMove.source_id == entry.id, AccountMove.state == "posted",
        ).first()
        if move is not None:
            entries = db.query(
                models.LedgerAccount.code, models.AccountMoveLine).join(
                models.LedgerAccount, models.AccountMoveLine.ledger_account_id == models.LedgerAccount.id,
            ).filter(models.AccountMoveLine.move_id == move.id,
                     models.LedgerAccount.ledger_id == ledger_id).all()
            lines = dict(entries)
            if len(entries) != 2:
                lines.pop(PRODUCTION_COST, None)
    if not proposed and not (lines and ACCOUNTS_PAYABLE in lines):
        return False

    if (proposed and lines and set(lines) == {PRODUCTION_COST, ACCOUNTS_PAYABLE}
            and entry.project_id == data.project_id and entry.amount_l1 == data.amount
            and (entry.source_type, entry.source_id) == (data.source_type, data.source_id)
            and (entry.notes or "") == pending_details_text(data.notes, data.entry_type)
            and move.date_l1 == data.entry_date and data.withholding_tax_amount == 0):
        cost, payable = lines[PRODUCTION_COST], lines[ACCOUNTS_PAYABLE]
        if (cost.debit_l2 == payable.credit_l2 == entry.amount_l1
                and cost.credit_l2 == payable.debit_l2 == 0
                and payable.partner_id == data.partner_id
                and payable.partner_type == (data.partner_type if data.partner_id is not None else None)):
            return True

    name = db.query(models.Project.name).filter(
        models.Project.id == entry.project_id, models.Project.account_id == account_id,
    ).scalar()
    label = f"「{name}」" if name else f"项目 #{entry.project_id}"
    raise BusinessError(
        code=ErrorCode.DUPLICATE_ENTRY,
        data={"project_id": entry.project_id, "entry_id": entry.id,
              "details": f"已有{label}成本记录 #{entry.id}，未能匹配本次外包。"
                         "本次未更正，也未新增成本或应付款。"},
        ai_instruction=("STOP_RETRYING. 请先核对同账本原项目、外包应付款和凭证；"
                        "同一笔改口不要换键另记。"),
    )


def existing_unpaid_outsource(db: Any, account_id: int, data: ProjectCostEntryCreate) -> dict | None:
    """只读：查明确匹配的原外包凭证；改口须停下核对。"""
    _require_project_cost_channel(data)
    entry = find_idempotent_entry(db, account_id, normalize_key(data.idempotency_key))
    if entry is not None and verify_unpaid_outsource_replay(db, account_id, data, entry):
        return {"entry_id": entry.id, "project_id": entry.project_id, "voucher_ref": entry.voucher_ref,
                "amount": entry.amount_l1}
    return None


def _require_project_cost_channel(data):
    """Apply the shared paused-cash policy before any replay or preparation."""
    if data.channel == ProjectCostChannel.CASH:
        from services.manual_cash_policy import require_manual_cash_writes_enabled
        require_manual_cash_writes_enabled()


def reject_project_document_reposting(db, account_id: int, source_type, source_id) -> None:
    """A generic fresh project cost is not another posting of an original document.

    Real incoming blue invoices are linked to their own business sources.
    Material purchases are accounted in inventory, then transferred to project
    cost by actual issue. An unposted/missing purchase is not permission to
    invent the missing transaction. Read and reject here; never create a
    second payable or pretend a legacy ambiguous source has been accounted.
    """
    if source_type not in (EntityType.PURCHASE_ORDER.value, EntityType.INVOICE.value):
        return
    if type(source_id) is not int or source_id <= 0:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"details": "项目归集的采购或发票原件标识未核实，不能新挂成本"})
    if _authorized_gl_id(db, account_id) is None:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)

    if source_type == EntityType.INVOICE.value:
        invoice = db.query(models.Invoice).filter_by(account_id=account_id, id=source_id).one_or_none()
        if invoice is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "项目归集引用原票不属于当前账本或不存在"})
        if invoice.is_red_invoice or invoice.is_reversed or invoice.direction != "in":
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "红票、已冲红票或销项原票不能作为通用项目新增成本"})
        from services.invoice_source import resolve_invoice_source_link
        try:
            purchase = resolve_invoice_source_link(db, account_id,
                invoice.related_order_type, invoice.related_order_id)
        except BusinessError as error:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "发票原业务关联及账套未核实，不能另挂项目成本"}) from error
        if purchase is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "发票缺真实原业务关联，不能另挂项目成本"})
        if not isinstance(purchase, models.PurchaseOrder):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "发票已有真实原业务关联，请按对应原业务入口处理；不能通过通用项目归集另确认成本或应付款"})
    else:
        purchase = db.query(models.PurchaseOrder).filter_by(account_id=account_id, id=source_id).one_or_none()
        if purchase is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "项目归集引用原采购不属于当前账本或不存在"})

    if purchase.status != OrderStatus.COMPLETED:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": "采购原业务未有效完成，不能通过通用项目归集另确认成本或应付款"})
    from services.purchase_original_source import resolve_original_purchase_accounts
    try:
        resolve_original_purchase_accounts(db, account_id, purchase.id)
    except BusinessError as error:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"details": "采购原业务的实际有效原凭证或付款责任未核实，不能另挂项目成本"}) from error
    raise BusinessError(code=ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY,
        data={"source_type": source_type,
              "entry_hint": "原采购材料/商品走项目领用（POST /api/projects/issues），有票原业务须按实际原件处理"})


def prepare_project_cost(db, account_id: int, data: ProjectCostEntryCreate):
    """Read and validate cost-source facts; neither post nor mutate any source."""
    _require_project_cost_channel(data)
    project = get_active_project(db, account_id, data.project_id)

    if data.entry_type == ProjectCostEntryType.ISSUE_MATERIALS:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "硬件领用必须走项目领用出库，不能直接挂归集行"},
        )

    # 无票硬件（#290）：只建立「项目 ↔ 已有垫付单」关联，凭证沿用那张垫付单；
    # 说明必须在写库前核到要点，缺项拒绝而不是替用户补默认说明。
    _assert_hardware_entry_shape(data)
    if needs_pending_details(data.entry_type):
        _require_hardware_notes(data)
    assert_pending_labor_shape(data)

    idempotency_key = normalize_key(data.idempotency_key)
    advance = None
    credit_code = None
    referenced_voucher_id = None
    if data.personal_advance_id is not None:
        advance, amount, referenced_voucher_id = _collect_from_advance(
            db, account_id, data.personal_advance_id,
            _d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP) if data.amount is not None else None,
        )
    else:
        credit_code = PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS[data.channel]
        if data.channel == ProjectCostChannel.BANK and data.bank_account_id is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "银行现结通道必须提供 bank_account_id"},
            )
        if data.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES \
                and data.channel == ProjectCostChannel.PAYROLL:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_CHANNEL_INVALID,
                data={"credit_account_code": data.channel,
                      "valid_values_text": legal_values_text(PROJECT_COST_CHANNEL_VALUES)},
            )
        amount = _d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP)

    labor_engagement = data.labor_engagement
    channel_label = data.channel or "个人垫付单"
    if data.entry_type == ProjectCostEntryType.LABOR:
        if labor_engagement is None:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID,
                data={"labor_engagement": None, "credit_account_code": channel_label,
                      "valid_values_text": legal_values_text(LABOR_ENGAGEMENT_VALUES)},
            )
        is_payroll = data.channel == ProjectCostChannel.PAYROLL
        if (labor_engagement == LaborEngagement.LONG_TERM) != is_payroll:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID,
                data={"labor_engagement": labor_engagement,
                      "credit_account_code": channel_label,
                      "valid_values_text": legal_values_text(LABOR_ENGAGEMENT_VALUES)},
            )
    else:
        labor_engagement = None

    withholding = _d(data.withholding_tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    if withholding >= amount or (
            data.channel == ProjectCostChannel.PAYROLL and withholding > 0):
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID,
            data={"withholding_tax_amount": withholding, "amount": amount},
        )

    if data.partner_id is not None and not data.partner_type:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "提供 partner_id 时必须同时提供 partner_type"},
        )

    source_type = data.source_type
    source_id = data.source_id
    if advance is not None:
        voucher = db.get(AccountMove, referenced_voucher_id)
        if voucher.date_l1 != data.entry_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":
                "沿用垫付凭证的归集日期必须是原凭证业务日期，不能移动到其他期间。"})
        source_type = EntityType.PERSONAL_ADVANCE.value
        source_id = advance.id

    # A newly posted cost cannot reuse an actual purchase/blue-invoice
    # source as a second payable. Exact earlier receipts were already handled
    # by the central replay probe; this is the fresh operation's source gate.
    if advance is None:
        reject_project_document_reposting(db, account_id, source_type, source_id)

    # 命令层第二道闸门（#252）：pydantic 校验器只在构造入参模型时触发，直接构命令
    # 对象就能绕过去，而双计的承重位是下面 `if advance is None: post_journal` 这条
    # 过账分支——闸门必须落在分支这边。取值只用 enums 那一张表，两处不抄第二份。
    if advance is None and source_type in PROJECT_COST_SELF_POSTED_SOURCES:
        raise BusinessError(
            code=ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY,
            data={"source_type": source_type,
                  "entry_hint": PROJECT_COST_SELF_POSTED_SOURCES[source_type]},
        )

    if source_type is not None:
        if source_type in PROJECT_COST_FORBIDDEN_SOURCE_TYPES:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_SOURCE_FORBIDDEN,
                data={"source_label": _source_label(source_type, source_id)},
            )
        existing = db.query(models.ProjectCostEntry).filter(
            models.ProjectCostEntry.account_id == account_id,
            models.ProjectCostEntry.source_type == source_type,
            models.ProjectCostEntry.source_id == source_id,
        ).first()
        if existing is not None:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_SOURCE_COLLECTED,
                data={
                    "source_label": _source_label(source_type, source_id),
                    "project_name": project.name,
                    "entry_id": existing.id,
                },
            )

    return dict(project=project,advance=advance,amount=amount,credit_code=credit_code,
        referenced_voucher_id=referenced_voucher_id,labor_engagement=labor_engagement,
        withholding=withholding,source_type=source_type,source_id=source_id,
        idempotency_key=idempotency_key)


def project_cost_journal_source(data, amount, credit_code, withholding, entry_id=None):
    return {"amount":amount,"credit_account_code":credit_code,"withholding_tax_amount":withholding,
        "date":data.entry_date.isoformat(),"partner_id":data.partner_id,"partner_type":data.partner_type,
        "source_model":EntityType.PROJECT_COST_ENTRY.value,"source_id":entry_id}


def project_bank_actual_amount(db, source):
    from services.journal_layout import JournalLayoutBuilder
    from account_codes import BANK_DEPOSITS
    lines, _, _ = JournalLayoutBuilder(db).build(EntityType.PROJECT_COST_ENTRY, source)
    bank = [line["credit"] - line["debit"] for line in lines if line["account_code"] == BANK_DEPOSITS]
    if len(bank) != 1 or bank[0] <= 0:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"项目银行实付无法从唯一原凭证通道核明"})
    return bank[0]
