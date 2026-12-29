"""月结 Command — 封装税务计提逻辑，处理事务和幂等；结账后自动对账"""

from __future__ import annotations

import logging
from utils.dataclass_compat import dataclass
from decimal import Decimal
from utils.price import ROUND_HALF_UP
from typing import Any, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .confirmation import ConfirmationDecl
from .contract import AuditRecord, CommandContract, ValidationCheck
from crud.base import log_op
from engine_period_close import PeriodCloseEngine
from engine_tax import TaxAccrualEngine
from engine_tax_check import TaxCheckEngine
from errors import BusinessError, ErrorCode
from uow import begin_immediate

logger = logging.getLogger("inventory")

# 银行对账读法的来源标识：预检阻断项与执行前置报同一个出处，便于回查
BANK_RECONCILIATION_SOURCE = (
    "commands.month_end.read_bank_reconciliation_status"
    "（月结执行前置与只读预检同一读法）")



# 银行调节表读取的唯一实现：月结执行前置（MonthEndCloseHandler.handle）与只读预检
# （commands.month_end_preview）都调本函数，展示语义与执行门禁共用同一份判据。
# 返回结构：
#   {"state": 聚合状态, "all_confirmed": 全部账户已确认,
#    "blocking": 是否存在"有调节表但未确认"的执行阻断, "items": [...], "note": str}
# 聚合状态取值（enums.BankReconciliationState 真相源）：
#   no_accounts    没有适用的银行账户（期间无从对账，执行同样不拦）
#   not_started    有账户但本属期一张调节表都没有（未对账，不阻断执行）
#   unconfirmed    有调节表且存在未确认的（执行阻断）
#   confirmed      适用账户的调节表全部已确认
#   unavailable    读取失败（调用方给不出结论时不冒充已对账）
def read_bank_reconciliation_status(db: Any, account_id: int, period: str) -> dict:
    """银行对账状态（只读）：逐账户读本属期调节表，聚合状态与阻断分开表达。

    关键口径：没有调节表 = 未对账，不是"已确认"。执行门禁只拦"有调节表且未确认"，
    与既有月结执行口径一致；展示层不得把"未开始"说成"已完成"。
    """
    import models
    import models_bank
    from enums import BankReconciliationState

    bank_accounts = db.query(models.BankAccount).filter(
        models.BankAccount.account_id == account_id,
    ).order_by(models.BankAccount.id).all()

    items = []
    blockers = []
    unconfirmed_count = 0
    started_count = 0
    for ba in bank_accounts:
        rec = db.query(models_bank.BankReconciliation).filter(
            models_bank.BankReconciliation.bank_account_id == ba.id,
            models_bank.BankReconciliation.account_id == account_id,
            models_bank.BankReconciliation.period == period,
        ).first()
        confirmed = bool(rec) and rec.status == "confirmed"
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
            # 未建调节表 = 未对账（状态词与 confirmed 分开，前端不靠 status is None 猜）
            "state": (BankReconciliationState.CONFIRMED if confirmed
                      else BankReconciliationState.UNCONFIRMED if rec is not None
                      else BankReconciliationState.NOT_STARTED),
        })
        if rec is not None and not confirmed:
            blockers.append({
                "code": ErrorCode.VALIDATION_ERROR.value,
                "message": f"银行对账未完成: {ba.bank_name}({ba.account_number}) "
                           f"调节表状态为 {rec.status}，请先完成银行对账并确认",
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


def assert_bank_reconciliation_ready(db: Any, account_id: int, period: str) -> None:
    """月结执行前置：有调节表且未确认即拒绝（与预检共用同一读法）。"""
    try:
        _info, blockers = read_bank_reconciliation_status(db, account_id, period)
    except BusinessError:
        raise
    except Exception as error:  # noqa: BLE001 - 读取失败要阻断并留日志，不落到 500
        logger.exception("银行对账状态读取失败，账户=%s 属期=%s", account_id, period)
        raise BusinessError(
            code=ErrorCode.MONTH_END_PRECHECK_FAILED,
            data={
                "details": "银行对账状态读取失败，无法判断本属期是否已对账",
                "period": period,
                "stage": "pre_check",
            },
        ) from error
    if blockers:
        raise BusinessError(
            code=ErrorCode.MONTH_END_PRECHECK_FAILED,
            data={"details": blockers[0]["message"]},
        )


def evaluate_month_end_release(db: Any, account_id: int, period: str, *,
                               business: Optional[dict] = None) -> dict:
    """月结放行核对（只读）：预览、执行与强制重算共用同一判断。

    与报表页共用同一份业务核对（commands.reconciliation_summary.build_business_check：
    独立核对 + 当前余额历史错误），按属期末日与属期取数，经
    services.observation_period.evaluate_release_conditions(enforce=True) 生成
    放行阻断项并写明原因。银行对账沿用 BR-12 既有门禁
    （read_bank_reconciliation_status），不在此重复列阻断，避免同一原因重复出现。
    """
    from commands.reconciliation_summary import build_business_check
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


def assert_month_end_releasable(db: Any, account_id: int, period: str, *,
                                stage: str = "pre_check") -> dict:
    """月结执行放行闸：重新读取当前数据执行同一核对，有阻断项即拒绝并写明原因。

    stage=pre_check 在计提/结转之前核对；stage=pre_commit 在计提/结转完成后、
    提交之前再核对本次变动，失败由 dispatch 事务整体回滚。
    """
    result = evaluate_month_end_release(db, account_id, period)
    blockers = result["blockers"]
    if not blockers:
        return result
    messages = "；".join(blocker["message"] for blocker in blockers)
    prefix = "提交前复核失败" if stage == "pre_commit" else "月结放行核对未通过"
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={
            "details": f"{prefix}：{messages}",
            "period": period,
            "stage": stage,
            "blockers": blockers,
        },
        ai_instruction=(
            "STOP_RETRYING. 按 blockers 逐项写明的原因处理（补冲红、更正或补齐关键事实）"
            "后重新核对月结，不要跳过阻断项。"
        ),
    )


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
    from models_finance import Ledger
    from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
    from enums import ProjectStatus

    _, close_dt = parse_period(period)

    # ── 判据 1：4001 期末借方余额（余额为 0 → 无未结转留存，直接不提示）──
    ledger = db.query(Ledger).join(
        models.Account, Ledger.code == models.Account.code
    ).filter(models.Account.id == account_id).first()
    # ledger 缺失时 list_subaccount_balances 返回空列表；无总账即无归集凭证，
    # 月结本身会在后续步骤拒绝（"总账未初始化"），此处不提示也不猜测。
    balances = PeriodCloseEngine(db).list_subaccount_balances(
        ledger, PRODUCTION_COST, close_dt)
    balance = sum((d - c for _, d, c in balances), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    if balance < Q2:
        return None

    # ── 判据 2：active/closed 项目的未结转归集行（已被有效结转批次消费的行不计）──
    from commands.project_transfer_commands import consumed_entry_ids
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


@dataclass(kw_only=True)
class MonthEndClose(Command):
    business_date_field = NO_BUSINESS_DATE  # 月结状态操作自身，闸门判据就是它维护的状态
    """月结命令。

    所得税正规更正路径（fixture 已核实的机制，见
    tests/integration/test_income_tax_correction_flow.py）：小微资格经
    「期间资格资料维护」录入并核实后，按属期升序对每个受影响属期重跑本命令
    （force=True, require_confirm=False）。计提引擎按「重算目标 − 已计提净额
    （缴款 payment 来源不计入，#295）」的差额自动生成冲回/补提凭证，
    source_id 带「目标:差额:同向次数」后缀幂等：同一状态重复执行不叠加调整，
    差额变化时出新键入账、累计收敛到目标；force 同时冲红旧
    period_close/year_close 凭证后重做（12 月含 4103→4104 年结），原始凭证
    保留，审计可回查。跨年更正必须从最早受影响属期开始按时间顺序逐期重跑
    （后续属期的已计提净额依赖前期更正结果）；补结历史属期仍记属期日期，
    不走 6901（is_prior_year=False）。历史申报/实缴/垫付/银行流水是外部
    事实，本命令不读取也不改写。资格待核时重跑被资格闸门拦截且无凭证副作用。
    """
    period: str = ""                   # YYYY-MM
    force: bool = False                # 强制重跑 period_close(冲红旧凭证后重做)
    require_confirm: bool       # #168：存在未结转项目时阻断在"需确认"步；确认后传 False 重跑


@register(MonthEndClose)
class MonthEndCloseHandler(CommandHandler):
    def handle(self, cmd: MonthEndClose, db: Any) -> Any:
        # 月结本身不经过业务日期检查。先排队再读取期间与凭证，避免并发重复计提或取号。
        begin_immediate(db)
        # ── 前置: 有调节表且未确认 → 拒绝（与只读预检共用 read_bank_reconciliation_status）──
        # 本属期还没有调节表的账户不拦：执行规则允许先月结后补对账，
        # 但"未开始对账"不得在展示层冒充"已对账"。
        assert_bank_reconciliation_ready(db, cmd.account_id, cmd.period)

        # ── 前置: #168 未结转项目提示（只提示不自动结转）──
        # 存在尚未结转到 6401 的项目归集成本时，月结被阻断在"需确认"这一步，
        # 提示项挂在既有确认通道 MONTH_END_CONFIRM_REQUIRED(409, USER_CONFIRM) 上；
        # 用户确认后重传 require_confirm=False，月结照常完成且不做任何自动结转。
        unclosed = collect_unclosed_project_costs(db, cmd.account_id, cmd.period)
        if unclosed and cmd.require_confirm:
            raise BusinessError(
                code=ErrorCode.MONTH_END_CONFIRM_REQUIRED,
                data={
                    "user_message": "月结前置提示——" + "；".join(unclosed["warnings"])
                                    + f"。月结 {cmd.period} 不会自动结转项目成本，"
                                      "请用户明确确认后重传 require_confirm=False 继续月结。",
                    "require_confirm": True,
                    "period": cmd.period,
                    "unclosed_projects": unclosed,
                },
            )

        from finance_orchestrator import FinanceOrchestrator
        orch = FinanceOrchestrator(db, cmd.account_id)

        # ── 前置: 小微资格待核闸门（P0-1，先于折旧/摊销/计提/结转）──
        # 折旧影响利润→影响所得税测算，资格待核且测算差额非零时必须在产生任何
        # 凭证（含折旧/摊销）之前失败；TaxAccrualEngine.execute 内还有第二道同
        # 闸门兜底（同一事务，后面的 raise 同样整体回滚）。
        from engine_income_tax import IncomeTaxEngine, assert_income_tax_postable
        assert_income_tax_postable(
            IncomeTaxEngine(db).calculate(cmd.account_id, cmd.period), cmd.period)

        # ── 前置: 月结放行核对（与预览共用同一判断，重新读取当前数据）──
        # 不信任旧预览：预览之后新增的错账、重复入账、对象错配、无法解释差异、
        # 关键事实缺失或读取失败都在这里重新核对并拦下，写明原因。
        assert_month_end_releasable(db, cmd.account_id, cmd.period, stage="pre_check")

        # ── 折旧/摊销计提（影响利润 → 影响所得税）──
        depreciations = orch.batch_depreciate(cmd.period)
        amortizations = orch.batch_amortize(cmd.period)

        engine = TaxAccrualEngine(db)
        # 月结凭证的记账日就是属期期末；即使次年才补结，也属于该会计年度，不能走 6901。
        # 纳税人身份一律由引擎按属期身份段解析，调用方不再传 taxpayer_type（#88 死参数清理）。
        result = engine.execute(cmd.account_id, cmd.period, is_prior_year=False)

        result["depreciation_count"] = len(depreciations)
        result["amortization_count"] = len(amortizations)
        # #168：确认后的月结结果同样携带提示项，前端/助手按既有 warnings 字符串清单消费
        result["unclosed_projects"] = unclosed

        # ── 损益结转（月结最后一步，在税务计提之后）──
        # 将收入/费用科目余额结转到 4103（本年利润），12月额外年结 4103→4104
        # force=True 时冲红旧 period_close/year_close 凭证后重做(用于补录附加税后重算)
        close_result = orch.close_period(cmd.period, force=cmd.force)
        result["period_close"] = close_result

        # ── 提交前复核：完成计提、结转后重新读取本次变动，失败整体回滚 ──
        # 与预览、执行前置共用同一放行核对；此处失败由 dispatch 事务回滚，
        # 折旧/摊销/计提/结转/期间关闭状态与操作日志全部不落库。
        assert_month_end_releasable(db, cmd.account_id, cmd.period, stage="pre_commit")

        # 执行响应与预览共用同一份月结状态读数（无损益月份也会关闭期间）
        from commands.month_end_preview import read_closed_state
        result["closed_state"] = read_closed_state(db, cmd.account_id, cmd.period)

        # ── 月结后自动税务核对（必须在日志 flush 前执行）──
        check_engine = TaxCheckEngine(db, cmd.account_id)
        check_result = check_engine.execute(cmd.period)
        result["tax_check"] = {
            "all_passed": check_result["all_passed"],
            "checks": check_result["checks"],
            "warnings": check_result["warnings"],
        }

        log_op(db, cmd.account_id, "close", "month_end", cmd.account_id,
             f"月结 {cmd.period}: {result.get('status')} — {'; '.join(result.get('lines', [])) or result.get('msg', '')}",
             operator=cmd.operator)
        db.flush()

        return result


# ═══════════════════════════════════════════════════════════
# 反月结 — 有审计记录的期间重开
# ═══════════════════════════════════════════════════════════

def _require_reopen_period(cmd: "ReopenPeriod", db: Any) -> None:
    from utils.period import validate_period
    validate_period(cmd.period)


def _require_reopen_reason(cmd: "ReopenPeriod", db: Any) -> None:
    if not (cmd.reason or "").strip():
        raise BusinessError(
            code=ErrorCode.REOPEN_REASON_REQUIRED,
            data={"details": "反月结必须填写原因（审计会记录谁在何时为何反月结）",
                  "field": "reason"},
            ai_instruction="STOP_RETRYING. 先问用户为什么要反月结，再带原因重试。",
        )


def _reopen_audit(cmd: "ReopenPeriod", db: Any, result: dict) -> tuple:
    reversed_text = "、".join(
        f"#{item['reversal_id']}（冲原 #{item['original_id']}）"
        for item in result["reversed_vouchers"]
    ) or "无"
    reason = cmd.reason.strip()
    return (AuditRecord(
        operation="reopen",
        entity_type="accounting_period",
        entity_id=result["account_period_id"],
        detail=f"反月结 {cmd.period}：原因={reason}；冲红结转凭证={reversed_text}",
        business_source={
            "period": cmd.period,
            "reason": reason,
            "reversed_vouchers": result["reversed_vouchers"],
        },
    ),)


@dataclass(kw_only=True)
class ReopenPeriod(Command):
    """反月结：冲红本期结转/年结凭证并恢复未月结，必须写明原因并留审计记录。

    普通更正（取消、红冲、补期初）在已月结月份由 dispatch 月结闸门拒绝；
    需要回写原月时只能先走本命令重开期间，更正后再重新月结。
    """
    business_date_field = NO_BUSINESS_DATE  # 期间状态操作自身，与 MonthEndClose 同口径
    period: str = ""      # YYYY-MM
    reason: str = ""      # 反月结原因（必填，写入审计）

    contract = CommandContract(
        validation=(
            ValidationCheck("period_format", _require_reopen_period),
            ValidationCheck("reason_required", _require_reopen_reason),
        ),
        audit=_reopen_audit,
        confirmation=ConfirmationDecl(summary="反月结 {period}（原因：{reason}）"),
    )


@register(ReopenPeriod)
class ReopenPeriodHandler(CommandHandler):
    def handle(self, cmd: ReopenPeriod, db: Any) -> Any:
        from services.accounting_periods import reopen_period
        begin_immediate(db)
        result = reopen_period(db, cmd.account_id, cmd.period)
        result["reason"] = cmd.reason.strip()
        return result
