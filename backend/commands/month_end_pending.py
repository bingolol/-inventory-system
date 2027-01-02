"""月结预检的待核事项汇总 — 只读，复用既有读法，不新建账本

覆盖范围（第一批只做这几类，且只做已结构化、可回查的）：

  1. pending_intake   资料收件未处理（invoice_intakes.status = pending）
  2. labor_pending    人工归集行缺少已核对用工性质（含缺记录、待核或未确认），
                      且该行尚未被有效结转批次消费
  3. unallocated_repayment  待分配偿还（未冲红偿还记录的活跃分配合计 < 偿还金额，
                      金额按剩余待分配额展示）
  4. bank_reconciliation     银行对账未完成（有调节表且未确认，或本属期未开始）
  5. unclosed_project_cost   未结转项目成本（复用 collect_unclosed_project_costs）
  6. recurring_expense_gap   周期费用计划在该属期未落实（用户登记过计划才有；没有计划不猜）

口径约束：
  - 只汇总；不写任何表、不改任何金额、不把原件当有效业务、不自动分配偿还。
  - 金额缺失一律返回 None（未知），不填 0——0 是金额值，不是"不知道"。
  - 查询失败明确抛错（BusinessError），不返回空清单冒充"没有待核"。
  - 未结构化的缺口（无票费用的暂估日期等目前只在备注里）不在本汇总里假装覆盖，
    由覆盖缺口说明字段显式列出，避免"清单为空 = 资料已核清"的误读。
"""

from decimal import Decimal
from typing import Any

import models
from enums import BankReconciliationState, IntakeStatus, ProjectCostEntryType, ProjectStatus
from errors import BusinessError, ErrorCode
from operation_result import EntityType

SOURCE_INTAKES = "models.InvoiceIntake.status（pending 待处理原件）"
SOURCE_LABOR = "business_fact_records.labor_engagement（用工性质待核）+ 结转批次消费判据"
SOURCE_REPAYMENT = "crud.personal_advances.list_unallocated_repayments（待分配偿还读法）"
SOURCE_UNCLOSED = "commands.month_end_read.collect_unclosed_project_costs（未结转项目判据）"
SOURCE_BANK = "commands.month_end_read.read_bank_reconciliation_status（银行对账读法）"

# 处理入口：前端按 route 跳转，不在提示里拼页面路径
ROUTE_INTAKE = "/intake"
ROUTE_PROJECT_COST = "/project-cost"
ROUTE_PERSONAL_ADVANCES = "/personal-advances"
ROUTE_BANK_RECONCILE = "/bank-reconcile"
ROUTE_EXPENSES = "/expenses"

# 覆盖缺口：第一批明确没做到的扫描，必须显式声明，不能让清单看起来"已核清"
COVERAGE_GAPS = [
    "无票费用与暂估日期目前只记在备注里，没有结构化字段：本汇总无法按关键字冒充完整扫描",
    "资料收件只汇总 pending；重复件、作废件等处置入口不在第一批范围",
    "历史申报差异只作提示，不在本汇总内，也不自动调平",
]


def _item(source_type, subject, period, amount, impact, route, detail=None) -> dict:
    """一条待核事项：来源对象、事实类型、属期（未知留 None）、金额（未知留 None）。"""
    return {
        "source_type": source_type,
        "subject": subject,
        "period": period,
        "amount": None if amount is None else float(Decimal(amount)),
        "impact": impact,
        "route": route,
        "detail": detail or {},
    }


def _pending_intakes(db: Any, account_id: int) -> list:
    rows = db.query(models.InvoiceIntake).filter(
        models.InvoiceIntake.account_id == account_id,
        models.InvoiceIntake.status == IntakeStatus.PENDING,
    ).order_by(models.InvoiceIntake.id).all()
    return [
        _item(
            "invoice_intake",
            f"资料 #{row.id} · {row.original_filename or '未命名原件'}",
            None,  # 收件没有结构化属期：不按文件时间猜
            row.amount_with_tax,
            "原件待处理：尚未入账、未关联发票；不影响任何已入账凭证金额",
            ROUTE_INTAKE,
            {"intake_id": row.id, "filename": row.original_filename,
             "source": row.source},
        )
        for row in rows
    ]


def _labor_pending(db: Any, account_id: int) -> list:
    """用工性质待核的人工归集行：事实值来自 business_fact_records，不按类型猜。"""
    from services.project_transfer_facts import consumed_entry_ids

    consumed = consumed_entry_ids(db, account_id)
    query = (
        db.query(models.ProjectCostEntry, models.Project)
        .join(models.Project, models.ProjectCostEntry.project_id == models.Project.id)
        .filter(
            models.ProjectCostEntry.account_id == account_id,
            models.Project.status.in_([ProjectStatus.ACTIVE, ProjectStatus.CLOSED]),
        )
    )
    if consumed:
        query = query.filter(models.ProjectCostEntry.id.notin_(consumed))
    rows = query.order_by(models.ProjectCostEntry.id).all()

    from services.business_facts import is_confirmed_labor_fact, recorded_fact

    items = []
    for entry, project in rows:
        if entry.entry_type != ProjectCostEntryType.LABOR:
            continue
        fact = recorded_fact(db, account_id, EntityType.PROJECT_COST_ENTRY.value,
                             entry.id, "labor_engagement")
        if is_confirmed_labor_fact(fact):
            continue
        items.append(_item(
            EntityType.PROJECT_COST_ENTRY.value,
            f"项目「{project.name}」归集行 #{entry.id} · 用工性质待核",
            None,  # 归集行有 entry_date，但月结待核按"当前未结转"口径汇总，不按属期归属
            entry.amount_l1,
            "性质未定不得结转进主营业务成本，也不自动代扣；确认只写业务事实、不改凭证",
            ROUTE_PROJECT_COST,
            {"project_id": project.id, "entry_id": entry.id,
             "labor_engagement": fact.value if fact is not None else None,
             "confirmed": False,
             "recorded_confirmed": fact.confirmed if fact is not None else None,
             "fact_record_missing": fact is None},
        ))
    return items


def _unallocated_repayments(db: Any, account_id: int) -> list:
    """待分配偿还：金额取剩余待分配额（偿还金额 − 活跃分配合计，#305），
    不由"台账未还 − 2241 余额"反推；分配推进后待分配额随之递减。"""
    from crud.personal_advances import list_unallocated_repayments
    from services.repayment_facts import repayment_unallocated_total

    rows = list_unallocated_repayments(db, account_id)
    return [
        _item(
            EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
            f"待分配偿还 #{row.id} · {row.repayment_date_l1}",
            None,
            repayment_unallocated_total(db, row),
            "已入账的偿还款尚未分完到垫付单：垫付台账未还合计不变，不得再次付款",
            ROUTE_PERSONAL_ADVANCES,
            {"repayment_id": row.id,
             "repayment_date": str(row.repayment_date_l1),
             "repayment_amount": float(row.amount_l1)},
        )
        for row in rows
    ]


def _bank_pending(bank_info: dict) -> list:
    """银行对账待核：只把"未确认/未开始"列进来，已确认与无账户不出待核项。"""
    items = []
    state = bank_info.get("state")
    if state == BankReconciliationState.UNCONFIRMED:
        for row in bank_info.get("items", []):
            if row.get("confirmed"):
                continue
            items.append(_item(
                "bank_reconciliation",
                f"银行对账未确认 · {row.get('bank_name')}({row.get('account_number')})",
                None, row.get("adjusted_difference"),
                "调节表未确认：月结执行被阻断，请先完成银行对账",
                ROUTE_BANK_RECONCILE,
                {"bank_account_id": row.get("bank_account_id"),
                 "status": row.get("status")},
            ))
    elif state == BankReconciliationState.NOT_STARTED:
        items.append(_item(
            "bank_reconciliation",
            "银行对账未开始 · 本属期未建立调节表",
            None, None,
            "未对账不等于已对账：月结执行不被阻断，但银行对账尚未完成",
            ROUTE_BANK_RECONCILE,
            {"state": state, "account_count": bank_info.get("account_count")},
        ))
    return items


def _recurring_gaps(db: Any, account_id: int, period: str) -> list:
    """周期费用缺漏：只在用户登记过计划时才有提示，程序不猜该有什么支出。"""
    from commands.recurring_expense_commands import list_plan_gaps

    gaps = list_plan_gaps(db, account_id, period)
    return [
        _item(
            "recurring_expense_gap",
            f"周期费用未见落实 · {row['category']}（{row['amount_kind_label']}）",
            period,
            row["amount"],
            row["impact"],
            ROUTE_EXPENSES,
            {"plan_id": row["plan_id"], "state": row["state"],
             "amount_kind": row["amount_kind"]},
        )
        for row in gaps["items"] if row["state"] == "pending"
    ]


def _unclosed_projects(db: Any, account_id: int, period: str) -> list:
    from commands.month_end_read import collect_unclosed_project_costs

    unclosed = collect_unclosed_project_costs(db, account_id, period)
    if not unclosed:
        return []
    return [
        _item(
            EntityType.PROJECT_COST_ENTRY.value,
            f"项目「{row['project_name']}」· {row['entry_count']} 笔未结转成本",
            period,
            row["unclosed_amount"],
            "月结不自动结转项目成本；当期利润未包含该成本，确认后仍保留在 4001",
            ROUTE_PROJECT_COST,
            {"project_id": row["project_id"], "entry_count": row["entry_count"]},
        )
        for row in unclosed["items"]
    ]


def collect_pending_items(db: Any, account_id: int, period: str, bank_info: dict) -> dict:
    """汇总可识别的待核事项（只读）。任一来源失败即整体报错，不返回残缺清单。

    返回 {"items": [...], "total": int, "by_source": {来源类型: 条数},
          "amount_known_total": float | None, "coverage_gaps": [str],
          "note": str}
    amount_known_total 只累加金额已知的条目；全部未知时为 None（不填 0）。
    """
    try:
        items = []
        items += _pending_intakes(db, account_id)
        items += _labor_pending(db, account_id)
        items += _unallocated_repayments(db, account_id)
        items += _bank_pending(bank_info)
        items += _unclosed_projects(db, account_id, period)
        items += _recurring_gaps(db, account_id, period)
    except BusinessError:
        raise
    except Exception as error:
        raise BusinessError(
            code=ErrorCode.TODO_QUERY_FAILED,
            data={"details": f"月结待核事项查询失败，不能当作没有待核：{error}"},
        )

    by_source: dict = {}
    for item in items:
        by_source[item["source_type"]] = by_source.get(item["source_type"], 0) + 1

    known = [item["amount"] for item in items if item["amount"] is not None]
    return {
        "items": items,
        "total": len(items),
        "by_source": by_source,
        "amount_known_total": round(sum(known), 2) if known else None,
        "amount_unknown_count": len(items) - len(known),
        "coverage_gaps": list(COVERAGE_GAPS),
        "note": ("清单只含已结构化、可回查的待核项；未列出的资料不等于已核清，"
                 "也不代表外部未办理。月结完成只表示已录业务结转完毕。"),
    }
