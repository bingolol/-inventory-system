"""Read the actual standalone advance and reject linked or collected original sources before reversal."""

import models
from errors import BusinessError, ErrorCode
from operation_result import EntityType


def validate_advance_reversal(db, account_id, advance_id):

    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_id,
        models.PersonalAdvance.account_id == account_id,
    ).with_for_update().first()
    if not advance:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "个人垫付单", "order_id": advance_id},
        )
    if advance.is_reversed:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 #{advance_id} 已冲红，不可重复操作"},
            ai_instruction="STOP_RETRYING. 该垫付单已冲红。",
        )
    active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).count()
    if active_repayments > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 #{advance_id} 存在 {active_repayments} 笔未冲红的偿还记录，"
                f"请先红冲所有偿还记录后再红冲垫付单。"},
            ai_instruction=(
                f"STOP_RETRYING. 先调用 "
                f"reverse_personal_advance_repayment（垫付单 #{advance_id}，偿还记录 {{rid}}）"
                f"红冲所有偿还记录，再红冲垫付单。"
            ),
        )
    # 项目归集线引用了这张垫付单的凭证（借 4001/贷 2241）时不能直接冲红：
    # 冲红会把 4001 冲走，归集行却仍计未结转，台账与总账立刻脱节（#167）。
    from services.project_reads import find_advance_collections

    collected_entries = find_advance_collections(db, account_id, advance_id)
    if collected_entries:
        entry = collected_entries[0]
        raise BusinessError(
            code=ErrorCode.PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE,
            data={"advance_no": advance.advance_no,
                  "project_name": entry.project.name,
                  "entry_id": entry.id},
        )

    if advance.settled_entity_type == EntityType.PAYMENT.value and advance.settled_entity_id:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 {advance.advance_no} 由付款单 #{advance.settled_entity_id} 自动生成，凭证属于付款单；请红冲付款单 #{advance.settled_entity_id}",
                  "payment_id": advance.settled_entity_id, "advance_id": advance_id},
            ai_instruction=f"STOP_RETRYING. 请冲红付款单 #{advance.settled_entity_id}，系统会同步标记该垫付明细。",
        )
    if advance.amount_l2 is not None and advance.settled_entity_type == EntityType.FIXED_ASSET.value and advance.settled_entity_id:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付单 {advance.advance_no} 由个人垫付建卡的固定资产 #{advance.settled_entity_id} 生成，"
                  f"2241 负债由资产采购凭证承载，明细无自有凭证；请删除该固定资产同步关账",
                  "fixed_asset_id": advance.settled_entity_id, "advance_id": advance_id},
            ai_instruction=f"STOP_RETRYING. 请删除固定资产 #{advance.settled_entity_id}，系统会同步关账该垫付明细。",
        )
    if advance.settled_entity_type == "expense_direct" and advance.settled_entity_id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"该垫付明细属于费用 #{advance.settled_entity_id}，请冲红原费用"},
            ai_instruction=f"STOP_RETRYING. 请通过 reverse_expense（费用单 #{advance.settled_entity_id}）冲红费用。")
    if advance.settled_entity_type == EntityType.PURCHASE_ORDER.value and advance.settled_entity_id:
        source_order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == advance.settled_entity_id,
            models.PurchaseOrder.account_id == account_id,
        ).first()
        # 只有 2241 口径（个人垫付采购）的明细才引导去冲红采购；
        # 收件入口的公司采购垫付（代付 2202）保留原有的直接红冲行为。
        if source_order is not None and source_order.payment_method == "private_advance":
            linked_invoice = db.query(models.Invoice).filter(
                models.Invoice.account_id == account_id,
                models.Invoice.related_order_type == EntityType.PURCHASE_ORDER.value,
                models.Invoice.related_order_id == advance.settled_entity_id,
                models.Invoice.direction == "in",
            ).first()
            invoice_hint = f"（发票 {linked_invoice.invoice_no}）" if linked_invoice else ""
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"垫付单 {advance.advance_no} 由个人垫付采购单 #{advance.settled_entity_id} 自动生成，"
                      f"凭证属于采购单{invoice_hint}；请先录入红字进项发票，再冲红原采购发票或取消采购单",
                      "purchase_order_id": advance.settled_entity_id, "advance_id": advance_id},
                ai_instruction="STOP_RETRYING. 请冲红原采购发票或取消采购单，系统会同步标记该垫付明细。",
            )

    return advance
