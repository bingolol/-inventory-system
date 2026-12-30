"""月结 Command — 封装税务计提逻辑，处理事务和幂等；结账后自动对账"""

from __future__ import annotations

import logging
from utils.dataclass_compat import dataclass
from decimal import Decimal
from utils.price import ROUND_HALF_UP
from typing import Any, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register, dispatch
from .confirmation import ConfirmationDecl
from .contract import AuditRecord, CommandContract, ValidationCheck, IdempotencyDecl
from engine_period_close import PeriodCloseEngine
from engine_tax_check import TaxCheckEngine
from errors import BusinessError, ErrorCode
from uow import begin_immediate
from commands.impact_period_control import MONTH_END_IMPACT,PERIOD_CONTROL_IMPACT,MONTH_PHASE_IMPACT,PERIOD_VOUCHER_IMPACT
from commands.impact_asset_depreciation import INTANGIBLE_AMORTIZATION_IMPACT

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
    from commands.bank_reconcile import assert_reconciliation_source_current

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
        evidence_reason = None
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


def _validate_period(cmd,db):
    from utils.period import validate_period
    validate_period(cmd.period)


def _history_admin(cmd,db):
    from ledger_authority import require_account_admin
    return require_account_admin(db,account_id=cmd.account_id,check_write_intent=True)


def _validate_month_end(cmd,db):
    _validate_period(cmd,db)
    if cmd.force:
        _history_admin(cmd,db)
        if (not isinstance(cmd.expected_close_move_ids,list) or
            any(type(i) is not int or i<=0 for i in cmd.expected_close_move_ids) or
            len(cmd.expected_close_move_ids)!=len(set(cmd.expected_close_move_ids)) or
            (cmd.expected_period_id is not None and (type(cmd.expected_period_id) is not int or cmd.expected_period_id<=0))):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'强制重算原期间/原券ID需明确严格整数，不猜'})
        from services.accounting_periods import force_review
        review=force_review(db,cmd.account_id,cmd.period)
        if (not review['can_force'] or not cmd.reason or not cmd.reason.strip() or cmd.expected_close_move_ids is None
                or sorted(cmd.expected_close_move_ids)!=sorted(review['original_move_ids'])
                or cmd.expected_period_id!=review['account_period_id']):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':review.get('reason') or
                '强制重算须由用户明确原因及当前实际期间与全部原结转ID','force_review':review})
    assert_bank_reconciliation_ready(db,cmd.account_id,cmd.period)
    unclosed=collect_unclosed_project_costs(db,cmd.account_id,cmd.period)
    if unclosed and cmd.require_confirm:
        raise BusinessError(code=ErrorCode.MONTH_END_CONFIRM_REQUIRED,data={
            'user_message':"月结前置提示——"+"；".join(unclosed["warnings"])+
              f"。月结 {cmd.period} 不会自动结转项目成本，请用户确认后继续。",
            'require_confirm':True,'period':cmd.period,'unclosed_projects':unclosed})
    from engine_income_tax import IncomeTaxEngine,assert_income_tax_postable
    assert_income_tax_postable(IncomeTaxEngine(db).calculate(cmd.account_id,cmd.period),cmd.period)
    assert_month_end_releasable(db,cmd.account_id,cmd.period,stage='pre_check')
    cmd._month_unclosed=unclosed


def _month_audit(cmd,db,result):
    return (AuditRecord('close','month_end',cmd.account_id,
        f"月结 {cmd.period}：本期实际关闭；{'明确强制重算' if cmd.force else '正常月结'}；"+'；'.join(result.get('lines',[])),
        business_source={'period':cmd.period,'account_period_id':result['account_period_id'],'force':cmd.force,
                         'reason':cmd.reason if cmd.force else None,'original_move_ids':cmd.expected_close_move_ids if cmd.force else []}),)


def _month_read_prior(cmd,db):
    if cmd.force:return None
    from services.accounting_periods import get_ledger,get_period_row,is_period_closed
    from commands.month_end_preview import read_closed_state
    from utils.period import period_end_date
    if not is_period_closed(db,cmd.account_id,period_end_date(cmd.period)):return None
    ledger=get_ledger(db,cmd.account_id)
    row=get_period_row(db,ledger.id,cmd.period) if ledger else None
    return {'status':'ok','idempotent_replay':True,'period':cmd.period,'account_period_id':row.id if row else None,
        'closed_state':read_closed_state(db,cmd.account_id,cmd.period),'period_close':{'status':'skipped','period':cmd.period,
        'msg':'本期原状态已关闭，本次未重复计提或结转'},'lines':['本期已月结；此次仅查询原关闭状态。'],
        'depreciation_count':0,'amortization_count':0,'curr_vat':None,'cumulative_profit':None,
        'target_income_tax':None,'posted_income_tax':None,'income_tax_unconfirmed':None,'income_tax_note':None,
        'unclosed_projects':None,'tax_check':{'all_passed':None,'checks':[],'warnings':['本次只是原关闭状态回读，未重跑税务核对']}}


@dataclass(kw_only=True)
class MonthEndClose(Command):
    """Normal close or explicitly approved exact force recalculation."""
    business_date_field=NO_BUSINESS_DATE  # control parent; all actual dates belong to formal children
    period:str=''
    force:bool=False
    require_confirm:bool=False
    reason:str=''
    expected_period_id:Optional[int]=None
    expected_close_move_ids:Optional[list[int]]=None
    @property
    def action_summary(self):
        if not self.force:return f'正常月结 {self.period}；已关时仅回读'
        return (f'强制重算 {self.period}；当前原期间ID={self.expected_period_id}；'
                f'真实原结转={self.expected_close_move_ids}；原因：{self.reason}')
    contract=CommandContract(validation=(ValidationCheck('actual_month_end_preconditions_and_force_original',_validate_month_end),),
        idempotency=IdempotencyDecl('period','同真实账套同所属期普通月结原关闭状态只读；force显式新周期，原券列表变化不重放'),
        audit=_month_audit,confirmation=ConfirmationDecl(summary='{action_summary}'),impact=MONTH_END_IMPACT)
    def replay_if_already_applied(self,db):
        return _month_read_prior(self,db)


def _state_audit(cmd,db,result):
    name=type(cmd).__name__
    operation={'EnsureOpenPeriod':'open','CloseOpenPeriod':'close','ReopenPeriodForRecalculation':'reopen'}[name]
    return (AuditRecord(operation,'accounting_period',result['account_period_id'],
        f'正式期间状态 {cmd.period}：{operation}',business_source={'period':cmd.period,
            'reason':getattr(cmd,'reason',None),'reversed_vouchers':result.get('reversed_vouchers',[])}),)


def _state_contract():
    return CommandContract(validation=(ValidationCheck('actual_selected_period',_validate_period),),audit=_state_audit,impact=PERIOD_CONTROL_IMPACT)


@dataclass(kw_only=True)
class EnsureOpenPeriod(Command):
    business_date_field=NO_BUSINESS_DATE  # actual initial/open state only inside normal parent
    period:str
    contract=_state_contract()


@dataclass(kw_only=True)
class CloseOpenPeriod(Command):
    business_date_field=NO_BUSINESS_DATE  # exact last state transition, no journal
    period:str
    contract=_state_contract()


@dataclass(kw_only=True)
class ReopenPeriodForRecalculation(Command):
    business_date_field=NO_BUSINESS_DATE  # internal approved original-period control
    period:str
    reason:str
    expected_move_ids:list[int]
    contract=_state_contract()


@register(EnsureOpenPeriod)
class EnsureOpenPeriodHandler(CommandHandler):
    def handle(self,cmd,db):
        from services.accounting_periods import ensure_open_period,get_ledger
        row=ensure_open_period(db,get_ledger(db,cmd.account_id).id,cmd.period)
        return {'account_period_id':row.id,'period':cmd.period,'closed':False}


@register(CloseOpenPeriod)
class CloseOpenPeriodHandler(CommandHandler):
    def handle(self,cmd,db):
        from services.accounting_periods import mark_period_closed,get_ledger
        row=mark_period_closed(db,get_ledger(db,cmd.account_id).id,cmd.period)
        return {'account_period_id':row.id,'period':cmd.period,'closed':True}


def _execute_reopen(cmd,db,*,monthly):
    from services.accounting_periods import reopen_period
    def reverse_one(original,row):
        result=dispatch(ReverseMonthEndVoucher(account_id=cmd.account_id,operator=cmd.operator,
            period=cmd.period,original_move_id=original.id),db)
        return result['voucher_id']
    result=reopen_period(db,cmd.account_id,cmd.period,include_monthly_exemption=monthly,
        expected_move_ids=list(cmd._period_control['targets']),reverse_one=reverse_one)
    result['reason']=cmd.reason.strip()
    return result


@register(ReopenPeriodForRecalculation)
class ReopenPeriodForRecalculationHandler(CommandHandler):
    def handle(self,cmd,db):
        return _execute_reopen(cmd,db,monthly=False)


def _phase_contract():
    return CommandContract(validation=(ValidationCheck('actual_same_period_phase',_validate_period),),audit=lambda cmd,db,result:(),impact=MONTH_PHASE_IMPACT)


@dataclass(kw_only=True)
class MonthVATPhase(Command):
    business_date_field=NO_BUSINESS_DATE  # phase plan only; each posting has actual child date
    period:str
    contract=_phase_contract()


@dataclass(kw_only=True)
class MonthIncomeTaxPhase(MonthVATPhase):
    pass


@dataclass(kw_only=True)
class MonthProfitPhase(MonthVATPhase):
    pass


@dataclass(kw_only=True)
class MonthYearPhase(MonthVATPhase):
    pass


def _voucher_audit(cmd,db,result):
    original=result.get('original_id')
    return (AuditRecord('reverse' if original else 'create','period_voucher',result['voucher_id'],
        f'正式月结派生凭证 {cmd.period}；{type(cmd).__name__}',business_source={'period':cmd.period,
            'account_period_id':result['account_period_id'],'original_move_id':original}),)


def _post_contract():
    return CommandContract(validation=(ValidationCheck('actual_same_period_original_posting',_validate_period),),
        audit=_voucher_audit,impact=PERIOD_VOUCHER_IMPACT)


@dataclass(kw_only=True)
class PostMonthVATExemption(Command):
    business_date_field=NO_BUSINESS_DATE  # internal child actual date in PERIOD_VOUCHER_IMPACT only; central entry gate
    period:str
    contract=_post_contract()


@dataclass(kw_only=True)
class PostMonthVATTransfer(PostMonthVATExemption):
    pass


@dataclass(kw_only=True)
class PostMonthIncomeTax(PostMonthVATExemption):
    pass


@dataclass(kw_only=True)
class PostMonthProfitClose(PostMonthVATExemption):
    pass


@dataclass(kw_only=True)
class PostMonthYearClose(PostMonthVATExemption):
    pass


@dataclass(kw_only=True)
class ReverseMonthEndVoucher(PostMonthVATExemption):
    original_move_id:int


@register(PostMonthVATExemption)
@register(PostMonthVATTransfer)
@register(PostMonthIncomeTax)
@register(PostMonthProfitClose)
@register(PostMonthYearClose)
@register(ReverseMonthEndVoucher)
class PeriodVoucherHandler(CommandHandler):
    def handle(self,cmd,db):
        from finance_integration import post_journal,reverse_journal
        from services.period_voucher_source import invalid
        data=cmd._period_effect;original=data['original_id']
        if original is not None:
            move=reverse_journal(db,cmd.account_id,data['source_type'],data['source']['source_id'],
                reversal_date=data['source']['date'],force=True,account_period_id=data['period_id'],exact_original_move_id=original)
        else:
            move=post_journal(db,cmd.account_id,data['source_type'],data['source'],force=data['force'])
        if move is None:raise invalid('正式期间子命令没有真实凭证，整笔回滚')
        return {'voucher_id':move.id,'account_period_id':data['period_id'],'original_id':original}


@register(MonthVATPhase)
@register(MonthIncomeTaxPhase)
@register(MonthProfitPhase)
@register(MonthYearPhase)
class MonthPhaseHandler(CommandHandler):
    def handle(self,cmd,db):
        children={cls.__name__:cls for cls in (PostMonthVATExemption,PostMonthVATTransfer,
            PostMonthIncomeTax,PostMonthProfitClose,PostMonthYearClose)}
        voucher_ids=[]
        for name in cmd._phase_effects:
            result=dispatch(children[name](account_id=cmd.account_id,operator=cmd.operator,period=cmd.period),db)
            voucher_ids.append(result['voucher_id'])
        return {**{key:val for key,val in cmd._phase_data.items() if key!='effects'},
                'account_period_id':cmd._phase_period_id,'voucher_ids':voucher_ids}


@dataclass(kw_only=True)
class AmortizeIntangibleAsset(Command):
    business_date_field=NO_BUSINESS_DATE  # internal actual-date child, central period gate
    period:str
    asset_id:int
    contract=CommandContract(validation=(ValidationCheck('actual_amortization_period',_validate_period),),
        impact=INTANGIBLE_AMORTIZATION_IMPACT,audit=lambda cmd,db,result:() if result.get('replayed') or result['depreciation_id'] is None else (
            AuditRecord('create','depreciation',result['depreciation_id'],f'无形资产#{cmd.asset_id} 摊销 {cmd.period} 金额{result["amount"]}'),))


@register(AmortizeIntangibleAsset)
class AmortizeIntangibleAssetHandler(CommandHandler):
    def handle(self,cmd,db):
        from engine_intangible_asset import IntangibleAssetEngine
        engine=IntangibleAssetEngine(db,cmd.account_id)
        _asset,previous,_amount=engine.prepare_depreciation(cmd.asset_id,cmd.period)
        row=engine.record_amortization(cmd.asset_id,cmd.period)
        if row is None:return {'depreciation_id':None,'message':'无需摊销'}
        return {'depreciation_id':row.id,'amount':str(row.amount_l2),'replayed':previous is not None}


@register(MonthEndClose)
class MonthEndCloseHandler(CommandHandler):
    def handle(self,cmd,db):
        from commands.month_end_preview import read_closed_state
        from commands.fixed_asset_commands import DepreciateFixedAsset
        from services.accounting_periods import get_ledger,get_period_row
        from services.period_voucher_source import invalid
        from engine_income_tax import IncomeTaxEngine,assert_income_tax_postable
        common={'account_id':cmd.account_id,'operator':cmd.operator,'period':cmd.period}
        if cmd.force:
            dispatch(ReopenPeriodForRecalculation(**common,reason=cmd.reason,expected_move_ids=list(cmd._month_force_ids)),db)
        else:
            row=get_period_row(db,get_ledger(db,cmd.account_id).id,cmd.period)
            if row is None or row.state!='open':dispatch(EnsureOpenPeriod(**common),db)
        # Parent prevalidation already verified actual open scope/qualification.
        # After authorized exact reopen, verify those same actual facts again.
        if cmd.force:
            assert_income_tax_postable(IncomeTaxEngine(db).calculate(cmd.account_id,cmd.period),cmd.period)
        fixed,intang=cmd._month_asset_targets
        depreciations=0;amortizations=0
        for asset_id in fixed:
            actual=dispatch(DepreciateFixedAsset(**common,asset_id=asset_id),db)
            if actual['depreciation_id'] is not None:depreciations+=1
        for asset_id in intang:
            actual=dispatch(AmortizeIntangibleAsset(**common,asset_id=asset_id),db)
            if actual['depreciation_id'] is not None:amortizations+=1
        vat=dispatch(MonthVATPhase(**common),db)
        income=dispatch(MonthIncomeTaxPhase(**common),db)
        profit=dispatch(MonthProfitPhase(**common),db)
        year=dispatch(MonthYearPhase(**common),db) if cmd.period.endswith('-12') else None
        closed=dispatch(CloseOpenPeriod(**common),db)
        assert_month_end_releasable(db,cmd.account_id,cmd.period,stage='pre_commit')
        closed_state=read_closed_state(db,cmd.account_id,cmd.period)
        if not closed_state['closed']:raise invalid('实际期间尚未关闭，整笔回滚')
        check_result=TaxCheckEngine(db,cmd.account_id).execute(cmd.period)
        return {'status':'ok','period':cmd.period,'is_prior_year':False,'curr_vat':float(vat['curr_vat']),
            **{key:value for key,value in income.items() if key not in ('lines','voucher_ids','account_period_id')},
            'lines':vat['lines']+income['lines'],'depreciation_count':depreciations,'amortization_count':amortizations,
            'unclosed_projects':getattr(cmd,'_month_unclosed',None),'account_period_id':closed['account_period_id'],
            'period_close':{'status':'ok','period':cmd.period,**{k:v for k,v in profit.items() if k!='account_period_id'},'year_close':year},
            'closed_state':closed_state,'tax_check':{'all_passed':check_result['all_passed'],'checks':check_result['checks'],'warnings':check_result['warnings']}}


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
            ValidationCheck("actual_history_admin",_history_admin),
            ValidationCheck("period_format", _require_reopen_period),
            ValidationCheck("reason_required", _require_reopen_reason),
        ),
        audit=_reopen_audit,
        confirmation=ConfirmationDecl(summary="反月结 {period}（原因：{reason}）"),
        impact=PERIOD_CONTROL_IMPACT,
    )


@register(ReopenPeriod)
class ReopenPeriodHandler(CommandHandler):
    def handle(self, cmd: ReopenPeriod, db: Any) -> Any:
        begin_immediate(db)
        return _execute_reopen(cmd,db,monthly=True)
