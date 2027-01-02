"""Read-only application policy shared by month-end execution and precheck.

This is not a command dispatcher; the same authoritative read selectors and
gate conditions are consumed by the transaction before and after posting.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from engine_period_close import PeriodCloseEngine
from errors import BusinessError, ErrorCode
from utils.price import ROUND_HALF_UP

BANK_RECONCILIATION_SOURCE = (
    "commands.month_end_read.read_bank_reconciliation_status"
    "（月结执行前置与只读预检同一读法）")

SOURCE_CLOSED_STATE = "services.accounting_periods.is_period_closed（月结状态唯一判据）"


def read_bank_reconciliation_status(db: Any, account_id: int, period: str) -> dict:
    """银行对账状态（只读）：逐账户读本属期调节表，聚合状态与阻断分开表达。

    关键口径：没有调节表 = 未对账，不是"已确认"。执行门禁只拦"有调节表且未确认"，
    与既有月结执行口径一致；展示层不得把"未开始"说成"已完成"。
    """
    import models
    from enums import BankReconciliationState
    from commands.bank_reconciliation_observations import assert_reconciliation_source_current
    from services.bank_reconciliation_source import active_reconciliations

    bank_accounts = db.query(models.BankAccount).filter(
        models.BankAccount.account_id == account_id,
    ).order_by(models.BankAccount.id).all()

    items = []
    blockers = []
    unconfirmed_count = 0
    started_count = 0
    for ba in bank_accounts:
        active=active_reconciliations(db,account_id,ba.id,period)
        rec=active[0] if active else None
        confirmed=len(active)==1 and rec.status=="confirmed"
        evidence_reason="reconciliation_history_conflict" if len(active)>1 else None
        if confirmed:
            try:
                assert_reconciliation_source_current(db, rec)
            except BusinessError as exc:
                confirmed = False
                evidence_reason = exc.data.get("reason_code", "bank_statement_or_book_source_unverified")
        if rec is not None:
            started_count += 1
        if rec is not None and not confirmed:
            unconfirmed_count += 1
        items.append({
            "bank_account_id": ba.id,
            "bank_name": ba.bank_name,
            "account_number": ba.account_number,
            "status": rec.status if rec else None,
            "confirmed": confirmed,
            "evidence_reason": evidence_reason,
            # 未建调节表 = 未对账（状态词与 confirmed 分开，前端不靠 status is None 猜）
            "state": (BankReconciliationState.CONFIRMED if confirmed
                      else BankReconciliationState.UNCONFIRMED if rec is not None
                      else BankReconciliationState.NOT_STARTED),
        })
        if rec is not None and not confirmed:
            blockers.append({
                "code": ErrorCode.VALIDATION_ERROR.value,
                "message": f"银行对账未完成: {ba.bank_name}({ba.account_number}) "
                           f"调节表或来源尚未核实（{evidence_reason or rec.status}），请先完成银行对账并确认",
                "source": BANK_RECONCILIATION_SOURCE,
            })

    # 聚合优先级：未确认（阻断）> 未开始（有账户没建表）> 全部已确认。
    # 部分账户没建调节表时不能说"已对账"，也不能按"已确认"计数。
    missing_count = len(bank_accounts) - started_count
    if not bank_accounts:
        state = BankReconciliationState.NO_ACCOUNTS
        note = "本账本没有银行账户，本属期无银行对账适用"
    elif unconfirmed_count:
        state = BankReconciliationState.UNCONFIRMED
        note = (f"{unconfirmed_count} 个银行账户的调节表尚未确认，月结执行被阻断"
                + (f"；另有 {missing_count} 个账户本属期未建调节表" if missing_count else ""))
    elif missing_count:
        state = BankReconciliationState.NOT_STARTED
        note = (f"{missing_count} 个银行账户本属期未建立调节表：银行对账未开始；"
                "月结执行规则不因未建调节表阻断，但银行对账不算完成")
    else:
        state = BankReconciliationState.CONFIRMED
        note = f"{len(bank_accounts)} 个银行账户的调节表均已确认"

    return {
        "state": state,
        # 只有"适用账户全部已确认"才是 True；未开始、无账户、未确认都是 False。
        # 读取失败由调用方包装成 unavailable，这里不伪造结论。
        "all_confirmed": bool(bank_accounts) and unconfirmed_count == 0 and started_count == len(bank_accounts),
        "blocking": bool(blockers),
        "unconfirmed_count": unconfirmed_count,
        "started_count": started_count,
        "account_count": len(bank_accounts),
        "items": items,
        "note": note,
    }, blockers


def evaluate_month_end_release(db: Any, account_id: int, period: str, *,
                               business: Optional[dict] = None) -> dict:
    """月结放行核对（只读）：预览、执行与强制重算共用同一判断。

    与报表页共用同一份业务核对（commands.reconciliation_observations.build_business_check：
    独立核对 + 当前余额历史错误），按属期末日与属期取数，经
    services.observation_period.evaluate_release_conditions(enforce=True) 生成
    放行阻断项并写明原因。银行对账沿用 BR-12 既有门禁
    （read_bank_reconciliation_status），不在此重复列阻断，避免同一原因重复出现。
    """
    from commands.reconciliation_observations import build_business_check
    from services.observation_period import evaluate_release_conditions
    from utils.period import period_end_date

    if business is None:
        business = build_business_check(
            db, account_id, as_of_date=period_end_date(period), period=period)
    release = evaluate_release_conditions(
        business=business,
        history_error=business.get("history_error"),
        include_bank=False,
        enforce=True,
    )
    blockers = []
    for blocker in release["blockers"]:
        blockers.append({
            "code": blocker["code"],
            "message": blocker["message"],
            "source": blocker["source"],
            "condition": blocker["condition"],
            "condition_label": blocker["condition_label"],
            "detail_kind": blocker.get("detail_kind"),
            "enforced": blocker.get("enforced", True),
            "item_keys": list(blocker.get("item_keys") or []),
            "items": list(blocker.get("items") or []),
        })
    return {
        "release_conditions": release,
        "blockers": blockers,
        "business": business,
    }


def collect_unclosed_project_costs(db: Any, account_id: int, period: str) -> Optional[dict]:
    """月结前置检查（#168 第二片）：存在尚未结转到 6401 的项目归集成本时给出提示项。

    拍板口径（ADR-0007，设计 §8/§11 BR-12）：月结**不做**自动项目结转，只提示；
    用户确认后月结照常完成，4001 也不进损益结转清单。

    判据来源（全部真相源，不估算、不顶替，G-40）：
      - Project：本账本 status ∈ active/closed 的项目（enums.ProjectStatus 真相源）；
      - ProjectCostEntry：项目归集行。「未结转 = 尚未被有效结转批次消费的行」——
        行级过滤走 #166 结转命令落地的共用判据 consumed_entry_ids（结转批次表 +
        明细表，status=posted 的批次才算已结转；红冲批次不计），本函数不复制判据。
      - 科目 4001 生产成本期末借方余额（含子科目）：余额留存的书证，口径复用
        PeriodCloseEngine.list_subaccount_balances（与损益结转同一余额读法）。
        借方余额不足一分钱即视为无未结转成本，不再提示（防止空库/已结转永真提示）。

    返回 None 表示无需提示；否则返回
    {"items": [{"project_id", "project_name", "entry_count", "unclosed_amount"}, ...],
     "total_unclosed": float, "production_cost_balance": float,
     "warnings": [str, ...]}（warnings 沿用月结既有 warning 形态：字符串清单）。
    """
    from utils import _d, Q2
    from utils.period import parse_period
    import models
    from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
    from enums import ProjectStatus

    _, close_dt = parse_period(period)

    # ── 判据 1：4001 期末借方余额（余额为 0 → 无未结转留存，直接不提示）──
    from finance_integration import get_existing_ledger
    ledger = get_existing_ledger(db, account_id)
    # ledger 缺失时 list_subaccount_balances 返回空列表；无总账即无归集凭证，
    # 月结本身会在后续步骤拒绝（"总账未初始化"），此处不提示也不猜测。
    balances = PeriodCloseEngine(db).list_subaccount_balances(
        ledger, PRODUCTION_COST, close_dt)
    balance = sum((d - c for _, d, c in balances), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    if balance < Q2:
        return None

    # ── 判据 2：active/closed 项目的未结转归集行（已被有效结转批次消费的行不计）──
    from services.project_transfer_facts import consumed_entry_ids
    consumed = consumed_entry_ids(db, account_id)
    entry_query = (
        db.query(models.ProjectCostEntry, models.Project)
        .join(models.Project, models.ProjectCostEntry.project_id == models.Project.id)
        .filter(
            models.ProjectCostEntry.account_id == account_id,
            models.Project.status.in_([ProjectStatus.ACTIVE, ProjectStatus.CLOSED]),
        )
    )
    if consumed:
        entry_query = entry_query.filter(models.ProjectCostEntry.id.notin_(consumed))
    entries = entry_query.order_by(
        models.ProjectCostEntry.project_id, models.ProjectCostEntry.id).all()

    grouped: dict[int, dict] = {}
    for entry, project in entries:
        if entry.amount_l1 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "project_cost_entry.amount_l1",
                      "field_label": f"项目「{project.name}」归集行 ID={entry.id} 的归集金额"},
            )
        if project.name is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "project.name",
                      "field_label": f"项目 ID={project.id} 的项目名称"},
            )
        item = grouped.setdefault(project.id, {
            "project_id": project.id,
            "project_name": project.name,
            "entry_count": 0,
            "unclosed_amount": Decimal("0"),
        })
        item["entry_count"] += 1
        item["unclosed_amount"] += _d(entry.amount_l1)

    items = [g for g in grouped.values() if g["unclosed_amount"].quantize(Q2, rounding=ROUND_HALF_UP) >= Q2]
    if not items:
        return None

    total = sum((g["unclosed_amount"] for g in items), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 提示文案：可核对的数字来自真相源（行金额合计 + 总账 4001 余额）──
    # P1-2：未结转项目确认与人工成本结转是两套校验，提示必须把口径说全——
    # 月结确认不自动结转、不改变用工性质；4001 留存与利润口径；确认流程入口。
    warnings = [
        f"项目「{g['project_name']}」有 {g['entry_count']} 笔归集成本 "
        f"{g['unclosed_amount'].quantize(Q2, rounding=ROUND_HALF_UP):,.2f} 元尚未结转到 {MAIN_BUSINESS_COST} 主营业务成本"
        for g in items
    ]
    warnings.append(
        f"未结转项目成本合计 {total:,.2f} 元，{PRODUCTION_COST} 生产成本期末借方余额 "
        f"{balance:,.2f} 元；月结不自动结转项目成本（ADR-0007），确认可继续后月结照常完成"
    )
    warnings.append(
        "月结确认不会自动结转项目成本，也不会改变用工性质；"
        "人工成本结转另行受用工性质待核限制，两套校验分离"
    )
    warnings.append(
        f"在制/项目成本将保留在 {PRODUCTION_COST}，当期利润未包含该成本；"
        "继续月结即接受该留存口径"
    )
    warnings.append(
        "请先核对所属期该成本应否继续留存，再按已授权确认流程"
        "（require_confirm=False）继续月结；不强选工资/劳务性质"
    )

    return {
        "items": [{**g, "unclosed_amount": float(g["unclosed_amount"].quantize(Q2, rounding=ROUND_HALF_UP))}
                  for g in items],
        "total_unclosed": float(total),
        "production_cost_balance": float(balance),
        "warnings": warnings,
    }


def _closed_state(db: Any, account_id: int, period: str) -> dict:
    """本属期是否已月结：判据只取 services.accounting_periods.is_period_closed。

    与"能否执行""资料是否核清"分开：已月结不等于无待核事项，也不等于不能再重跑
    （force=True 冲红重做走既有机制）。
    """
    from datetime import datetime

    from services.accounting_periods import is_period_closed

    probe = datetime.strptime(f"{period}-01", "%Y-%m-%d").date()
    closed = bool(is_period_closed(db, account_id, probe))
    return {
        "period": period,
        "closed": closed,
        "label": "已月结" if closed else "未月结",
        "note": ("本属期已存在结转凭证或期间已关闭；补录与更正走既有期间锁与审计流程"
                 if closed else "本属期尚未月结"),
        "source": SOURCE_CLOSED_STATE,
    }


def read_closed_state(db: Any, account_id: int, period: str) -> dict:
    """执行响应与只读预检共用的月结状态读数（同一形状、同一判据来源）。"""
    return _closed_state(db, account_id, period)
