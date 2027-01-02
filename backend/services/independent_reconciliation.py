"""Cross-document independent reconciliation: collect same-ledger facts,
run each independent domain check, finalize cross-domain evidence and present.
No expected value derives from the corresponding actual ledger amount.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from sqlalchemy.orm import Session

from services.observation_period import observation_brief
from services.reconciliation_cash_flow import check_cash_flow
from services.reconciliation_evidence import finalize_object_evidence
from services.reconciliation_facts import ReconciliationFacts
from services.reconciliation_format import (
    DIRECTION_OVERSTATED, DIRECTION_UNDERSTATED, ITEM_DIFFERENCE, ITEM_PENDING,
)
from services.reconciliation_funds import check_funds
from services.reconciliation_inventory import check_inventory
from services.reconciliation_opening import OpeningCheckInputs, check_opening
from services.reconciliation_orders import check_orders
from services.reconciliation_types import (
    SECTION_ORDERS, SECTION_INVENTORY, SECTION_FUNDS, SECTION_CASH_FLOW,
    SECTION_OPENING, SECTION_KEYS, SECTION_LABELS,
    STATUS_PASSED, STATUS_NEEDS_REVIEW, STATUS_DIFFERENCES,
)

CHECK_NAME = "independent_reconciliation"
CHECK_LABEL = "跨单据独立核对"


def _overall_status(items: list) -> str:
    if any(item["status"] == ITEM_DIFFERENCE for item in items):
        return STATUS_DIFFERENCES
    if any(item["status"] == ITEM_PENDING for item in items):
        return STATUS_NEEDS_REVIEW
    return STATUS_PASSED


def _checked_categories(sections: dict) -> list:
    """仅排除整类跳过的分类。按来源类型或原单限定的缺口由历史回放逐项处理。"""
    checked = []
    for key in SECTION_KEYS:
        coverage = sections[key]["coverage"]
        declared = coverage.get("checked_categories") or []
        blocked = set()
        for row in coverage.get("skipped") or []:
            if row.get("source_kinds") or row.get("source_ids"):
                continue
            blocked.update(row.get("categories") or [])
        checked.extend(category for category in declared if category not in blocked)
    return checked

def reconcile(
    db: Session,
    account_id: int,
    *,
    as_of: Optional[date] = None,
    inventory_snapshot: Optional[dict] = None,
    bank_balance_snapshot: Optional[dict] = None,
    cash_flow_start: Optional[date] = None,
    cash_flow_end: Optional[date] = None,
) -> dict[str, Any]:
    """执行跨单据独立核对（只读）。

    inventory_snapshot: {product_id: {"quantity", "average_cost", "total_value"}}，
        由出口层从 Inventory L4 缓存读取后传入；按截止日期核对时传 None 跳过当前缓存比较。
    bank_balance_snapshot: {bank_account_id: balance}，由出口层从 BankAccount L4 缓存读取后传入。
    cash_flow_start / cash_flow_end: 现金流核对期间（仅作用于现金流分项）；不传默认从最早业务日期到截止日。
    """
    ctx = ReconciliationFacts(
        db, account_id, as_of=as_of,
        inventory_snapshot=inventory_snapshot,
        bank_balance_snapshot=bank_balance_snapshot,
    )
    orders = check_orders(ctx)
    opening = check_opening(OpeningCheckInputs(
        db=ctx.db, account_id=ctx.account_id, ledger_id=ctx.ledger_id,
        ledger_view=ctx.ledger_view, opening_balances=tuple(ctx.opening_balances),
        bank_accounts=tuple(ctx.bank_accounts), stock_moves=tuple(ctx.stock_moves),
        inventory_snapshot=ctx.inventory_snapshot, bank_balance_snapshot=ctx.bank_balance_snapshot,
        account_codes=ctx.account_codes, originals_by_source=ctx.originals_by_source,
        lines_by_move=ctx.lines_by_move, effective_originals=ctx.effective_originals,
        voucher_views=ctx.voucher_views,
    ))
    # 期初事实先确认；库存只接收已独立计算的未分摊金额，不读取任何订单展示数据。
    inventory = check_inventory(ctx, unallocated_opening_value=opening.unallocated_inventory_value)
    funds = check_funds(ctx, purchase_return_coverage=orders.purchase_return_coverage)
    cash_flow = check_cash_flow(
        ctx, start_date=cash_flow_start, end_date=cash_flow_end)

    sections = {
        SECTION_ORDERS: orders.section,
        SECTION_INVENTORY: inventory.section,
        SECTION_FUNDS: funds.section,
        SECTION_CASH_FLOW: cash_flow,
        SECTION_OPENING: opening.section,
    }
    all_items = [item for key in SECTION_KEYS for item in sections[key]["items"]]
    object_evidence = finalize_object_evidence(
        (*orders.object_evidence, *inventory.object_evidence, *funds.object_evidence),
        all_items,
    )

    by_direction = {DIRECTION_OVERSTATED: 0, DIRECTION_UNDERSTATED: 0}
    for item in all_items:
        direction = item.get("difference_direction")
        if item["status"] == ITEM_DIFFERENCE and direction in by_direction:
            by_direction[direction] += 1

    by_section = {}
    for key in SECTION_KEYS:
        section_summary = sections[key]["summary"]
        by_section[key] = {
            "label": SECTION_LABELS[key],
            "status": sections[key]["status"],
            "total": section_summary["total"],
            "differences": section_summary["differences"],
            "pending": section_summary["pending"],
        }

    skipped = []
    for key in SECTION_KEYS:
        for row in sections[key]["coverage"]["skipped"]:
            skipped.append({"section": key, **row})

    checked_categories = _checked_categories(sections)

    return {
        "check": CHECK_NAME,
        "check_label": CHECK_LABEL,
        "read_only": True,
        "writes": [],
        **observation_brief(),
        "status": _overall_status(all_items),
        "ledger": ctx.ledger_view,
        "as_of": as_of.isoformat() if as_of else None,
        "scope": (
            "销售、采购、退货；库存成本；资金与往来；现金流；期初与报表。"
            "独立依据来自原单、有效退货与获准撤销记录、期初版本、收付款与资金流水，"
            "不从过账函数复制结果；现金流按已确认分类逐笔核对凭证并解释差额；"
            "核对只读，不改业务数据与报表原值。"
        ),
        "summary": {
            "total": len(all_items),
            "differences": sum(1 for item in all_items if item["status"] == ITEM_DIFFERENCE),
            "pending": sum(1 for item in all_items if item["status"] == ITEM_PENDING),
            "by_section": by_section,
            "by_direction": by_direction,
        },
        "sections": sections,
        "items": all_items,
        # 内部对象级结果：差异项之外，为每个已比对对象留下相符/差异/待核/未覆盖结论与来源
        "object_results": object_evidence,
        "coverage": {
            "sections": [SECTION_LABELS[key] for key in SECTION_KEYS],
            "skipped": skipped,
            "checked_categories": checked_categories,
            "note": (
                "每条差异列出账本、最早发生日期、原单及行、关联流水与凭证、应有值、实际值、差额方向、"
                "依据与处理入口；缺失记录标「未找到」，不补零、不发假链接；"
                "相反方向分开列出，同一根因按原单与商品归并，不跨单抵消。"
            ),
        },
        "ai_instruction": (
            "观察期（试运行）只报告，不显示全量通过；核对只读，不自动修改业务数据或报表原值。"
            "status=passed 只表示本次已核范围相符；differences_found 表示存在已证实的差异，"
            "需从对应原单入口核实后按正式业务接口更正；needs_review 表示存在待核事项（如仅有金额的期初、"
            "未分类流水、无法解释的现金流差额），不按已证实错账处理。总账无分户依据时只确认汇总层级。"
        ),
    }
