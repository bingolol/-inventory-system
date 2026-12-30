"""月结预检 — 真正只读的 preview/precheck（P0-3）

与正式月结（MonthEndCloseHandler.handle）的分工：
  - 预检只读：不派发写命令、不进 unit_of_work、不生成凭证/折旧/摊销/项目结转、
    不写业务确认记录、不更新任何状态和余额。正式执行重新校验一切前置条件，
    不信任过时的预检结果——本模块的输出只是"此刻如果月结会发生什么"的读数。
  - 共享同一套判据与读法，不另实现公式：
      * 资格状态与预计计提 ← IncomeTaxEngine.calculate（纯计算，只算不写）；
      * 预计损益结转 ← PeriodCloseEngine.list_subaccount_balances（与执行
        同一余额读法），方向/净额映射沿用 execute 的结转规则；
      * 待确认项目 ← collect_unclosed_project_costs（判据逻辑原样复用）；
      * 银行调节表 ← commands.month_end.read_bank_reconciliation_status（与执行前置
        同一函数）：聚合状态区分无适用账户/未开始/未确认/已确认/读取失败，
        执行门禁只拦"有调节表且未确认"，展示上未建调节表一律"未对账"；
      * 待核事项 ← commands.month_end_pending.collect_pending_items（只汇总既有
        结构化读法，不新建账本、不按备注关键字冒充完整扫描）。

  展示状态（closed_state / can_close / bank_reconciliation / pending_items）与
  执行权限分开表达：can_close 只由阻断项决定，已月结与资料核清各自独立成字段。

  - 资格待核（small_micro_unconfirmed）时仍明确显示待核。预计计提/冲回是否阻断
    沿用 IncomeTaxResult.postable：非零 delta 为参考值不可过账，缺失字段进阻断
    原因；零 delta 不新增计提或冲回，仍须核实资格但不凭空阻断月结。
    qualification 字段名保持稳定；缺失字段/
    冲突说明由引擎结果结构化携带（IncomeTaxResult.qualification_status /
    qualification_missing_fields / qualification_conflict_notes），预检不再解析
    回显文本，也不在预检里另判优惠口径。
"""

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.exc import OperationalError

from enums import BankReconciliationState
from errors import BusinessError, ErrorCode
from commands.month_end import (
    BANK_RECONCILIATION_SOURCE,
    collect_unclosed_project_costs,
    evaluate_month_end_release,
    read_bank_reconciliation_status,
)
from commands.month_end_pending import collect_pending_items
from commands.reconciliation_summary import (
    build_business_check,
    build_reconciliation_summary,
    degraded_reconciliation_summary,
)
from utils.period import period_end_date

logger = logging.getLogger("inventory")

SOURCE_UNCLOSED = "commands.month_end.collect_unclosed_project_costs"
SOURCE_TAX_ENGINE = "engine_income_tax.IncomeTaxEngine.calculate"
SOURCE_PNL_BALANCES = "engine_period_close.PeriodCloseEngine.list_subaccount_balances"
SOURCE_BANK_REC = BANK_RECONCILIATION_SOURCE
SOURCE_CLOSED_STATE = "services.accounting_periods.is_period_closed（月结状态唯一判据）"
SOURCE_PENDING = "commands.month_end_pending.collect_pending_items"
SOURCE_RECONCILIATION = "commands.reconciliation_summary.build_reconciliation_summary"
SOURCE_RELEASE_CHECK = (
    "commands.month_end.evaluate_month_end_release（与执行、强制重算共用放行核对）")

# 阻断项 code 用现有错误码语义组织，不在预检引入新错误码
_BLOCKER_BANK_UNCONFIRMED = ErrorCode.VALIDATION_ERROR
# 与执行闸同一错误码（T1 assert_income_tax_postable 抛 INCOME_TAX_QUALIFICATION_PENDING），
# 预检与执行对同一资格待核事实报同一个 code
_BLOCKER_QUALIFICATION_PENDING = ErrorCode.INCOME_TAX_QUALIFICATION_PENDING
_BLOCKER_UNCLOSED_PROJECTS = ErrorCode.MONTH_END_CONFIRM_REQUIRED
_BLOCKER_LEDGER_MISSING = ErrorCode.VALIDATION_ERROR


def _f(value: Optional[Decimal]) -> Optional[float]:
    """Decimal → float（两位小数已在引擎内定影）；None 原样返回。"""
    return None if value is None else float(value)


def _bank_reconciliation_status(db: Any, account_id: int, period: str):
    """银行对账状态：直接复用执行前置的同一读法，读取失败返回 unavailable。

    读取失败时给不出结论：state=unavailable、all_confirmed=False（不是 True），
    并附阻断项；绝不用"空清单/True"冒充"全部已确认"。
    """
    try:
        return read_bank_reconciliation_status(db, account_id, period)
    except BusinessError:
        raise
    except Exception:  # noqa: BLE001 - 异常原文不进用户文案（Error-AP1），只进日志
        logger.exception("银行对账状态读取失败，账户=%s 属期=%s", account_id, period)
        message = "银行对账状态读取失败，无法判断本属期是否已对账"
        return {
            "state": BankReconciliationState.UNAVAILABLE,
            "all_confirmed": False,
            "blocking": True,
            "unconfirmed_count": None,
            "started_count": None,
            "account_count": None,
            "items": [],
            "note": message,
        }, [{
            "code": _BLOCKER_BANK_UNCONFIRMED.value,
            "message": message,
            "source": SOURCE_BANK_REC,
        }]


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


def _projected_income_tax(db: Any, account_id: int, period: str):
    """资格状态 + 预计计提：全部取自 IncomeTaxEngine.calculate，不另判优惠。

    异常账态（总账缺失、身份未确认、真相源字段缺失等）返回阻断项而不是抛
    异常，让预检在异常账态下也可读；此时金额字段为 None、postable=False。
    """
    from engine_income_tax import IncomeTaxEngine

    try:
        result = IncomeTaxEngine(db).calculate(account_id, period)
    except BusinessError as error:
        note = f"所得税资格/计提信息无法读取：{error.message}"
        qualification = {
            "status": "unavailable",
            "small_micro_unconfirmed": None,
            "missing_fields": [],
            "conflict_notes": [],
            "qualification_status": "",
            "income_type": None,
            "reduction_item": "",
            "note": note,
        }
        projected = {"profit": None, "target": None, "posted": None, "delta": None,
                     "postable": False, "note": note}
        blockers = [{
            "code": error.code.value,
            "message": note,
            "source": SOURCE_TAX_ENGINE,
        }]
        return qualification, projected, blockers

    unconfirmed = bool(result.small_micro_unconfirmed)
    # 预检与执行共用所得税引擎的实际资格闸判据，不把零差额待核误作硬阻断。
    postable = result.postable
    # 缺失/冲突字段由引擎结果结构化携带（P0-2 接线），不再解析回显文本；
    # 未接线（None）归一为空清单
    missing_fields = list(result.qualification_missing_fields or [])
    conflict_notes = list(result.qualification_conflict_notes or [])
    rate_trace = result.trace.get("rate", {}) or {}
    income_type = rate_trace.get("income_type", "")

    if unconfirmed:
        status = "unconfirmed"
        missing_label = "、".join(missing_fields) if missing_fields else "法定采集字段"
        if postable:
            note = (f"小微资格待核（{missing_label}待核实）：本次计提差额为零，无需计提或冲回，"
                    "该事项不阻断月结；资格仍未确认，请到账本设置补录，实际执行时会重新核对")
        else:
            note = (f"小微资格待核（{missing_label}待核实）：预计计提 delta 为参考值，"
                    "不可过账；请到账本设置补录后重读预检")
    elif income_type == "personal":
        status = "not_applicable"
        note = "个体工商户缴个税，不计提企业所得税；预计计提 delta=0，无需过账"
    else:
        status = "confirmed"
        note = "资格已确认，delta 可在月结执行时过账"

    qualification = {
        "status": status,
        "small_micro_unconfirmed": unconfirmed,
        "missing_fields": missing_fields,
        "conflict_notes": conflict_notes,
        "qualification_status": result.qualification_status or "",
        "income_type": income_type,
        "reduction_item": result.small_micro_reduction_item or "",
        "note": note,
    }
    projected = {
        "profit": _f(result.profit_l2),
        "target": _f(result.tax_payable_l2),
        "posted": _f(result.posted_l2),
        "delta": _f(result.delta_l2),
        "postable": postable,
        "note": note,
    }
    blockers = []
    if not postable:
        blockers.append({
            "code": _BLOCKER_QUALIFICATION_PENDING.value,
            "message": f"所得税小微资格待核（{missing_label}未采集）："
                       "月结计提与损益结转会被资格待核闸阻断；"
                       "预计计提 delta 仅为参考值，不可过账",
            "source": SOURCE_TAX_ENGINE + "（small_micro_unconfirmed）",
        })
    return qualification, projected, blockers


def _ledger_account_names(db: Any, ledger_id: int, prefixes) -> dict:
    """科目代码 → 名称（供预检 items 展示，余额仍走引擎读法）。"""
    from sqlalchemy import or_

    from models_finance import LedgerAccount

    rows = db.query(LedgerAccount.code, LedgerAccount.name).filter(
        LedgerAccount.ledger_id == ledger_id,
        or_(*[LedgerAccount.code.like(f"{prefix}%") for prefix in prefixes]),
    ).all()
    return {code: name for code, name in rows}


def _projected_pnl_carry(db: Any, account_id: int, period: str):
    """预计损益结转：复用 PeriodCloseEngine 的余额读法，只读不写。

    方向与净额映射沿用 execute 的结转规则：收入类贷方余额→借方结转、费用类
    借方余额→贷方结转、差额进 4103（本年利润）；12 月额外 4103→4104（年结）。
    """
    from models_finance import AccountMove
    from engine_period_close import PeriodCloseEngine
    from operation_result import EntityType
    from utils import Q2
    from utils.price import ROUND_HALF_UP
    from utils.period import parse_period
    from account_codes import PROFIT_FOR_YEAR

    period_start, close_dt = parse_period(period)
    engine = PeriodCloseEngine(db)
    from finance_integration import get_existing_ledger
    ledger = get_existing_ledger(db, account_id)

    if not ledger:
        return {
            "items": [], "total_revenue": None, "total_expense": None,
            "net_profit": None,
            "year_end": period_start.month == 12,
            "year_end_transfer": None,
            "already_closed": False,
        }, [{
            "code": _BLOCKER_LEDGER_MISSING.value,
            "message": "总账未初始化：预计损益结转与计提无法预演"
                       "（与 PeriodCloseEngine.execute 的错误形态一致）",
            "source": SOURCE_PNL_BALANCES,
        }]

    name_by_code = _ledger_account_names(
        db, ledger.id, list(engine.INCOME_CODES) + list(engine.EXPENSE_CODES))

    items = []
    total_revenue = Decimal("0")
    total_expense = Decimal("0")

    for code in engine.INCOME_CODES:
        # 收入类：贷方余额 → 借方结转（与 execute 第 3 步同规则）
        for sub_code, d, c in engine.list_subaccount_balances(ledger, code, close_dt):
            balance = (c - d).quantize(Q2, rounding=ROUND_HALF_UP)
            if abs(balance) >= Q2:
                items.append({
                    "code": sub_code,
                    "name": name_by_code.get(sub_code, ""),
                    "amount": float(abs(balance)),
                    "direction": "debit" if balance > 0 else "credit",
                })
                total_revenue += balance

    for code in engine.EXPENSE_CODES:
        # 费用类：借方余额 → 贷方结转（与 execute 第 3 步同规则）
        for sub_code, d, c in engine.list_subaccount_balances(ledger, code, close_dt):
            balance = (d - c).quantize(Q2, rounding=ROUND_HALF_UP)
            if abs(balance) >= Q2:
                items.append({
                    "code": sub_code,
                    "name": name_by_code.get(sub_code, ""),
                    "amount": float(abs(balance)),
                    "direction": "credit" if balance > 0 else "debit",
                })
                total_expense += balance

    net_profit = (total_revenue - total_expense).quantize(Q2, rounding=ROUND_HALF_UP)
    if abs(net_profit) >= Q2:
        items.append({
            "code": PROFIT_FOR_YEAR,
            "name": name_by_code.get(PROFIT_FOR_YEAR, "本年利润"),
            "amount": float(abs(net_profit)),
            "direction": "credit" if net_profit > 0 else "debit",
        })

    # 已有 period_close 凭证 → 重跑会被幂等跳过（force=True 才冲红重做），
    # 与 execute 第 1 步同一判据；此时读到的损益余额已是结转后的余额。
    already_closed = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
        AccountMove.date_l1 >= period_start,
        AccountMove.date_l1 <= close_dt,
    ).first() is not None

    year_end = period_start.month == 12
    year_end_transfer = None
    if year_end:
        # 年结读 4103 余额（含本次结转将写入的净额）：与 _execute_year_close 同一读法
        rows = engine.list_subaccount_balances(ledger, PROFIT_FOR_YEAR, close_dt)
        current_4103 = ((rows[0][2] - rows[0][1]) if rows else Decimal("0")).quantize(
            Q2, rounding=ROUND_HALF_UP)
        projected_4103 = (current_4103 + net_profit).quantize(Q2, rounding=ROUND_HALF_UP)
        if abs(projected_4103) >= Q2:
            year_end_transfer = float(projected_4103)

    return {
        "items": items,
        "total_revenue": float(total_revenue.quantize(Q2, rounding=ROUND_HALF_UP)),
        "total_expense": float(total_expense.quantize(Q2, rounding=ROUND_HALF_UP)),
        "net_profit": float(net_profit),
        "year_end": year_end,
        "year_end_transfer": year_end_transfer,
        "already_closed": already_closed,
    }, []


def preview_month_close(db: Any, account_id: int, period: str,
                        *, require_confirm: bool = True,
                        cutoff_date: Optional[date] = None) -> dict:
    """月结预检入口：纯读函数，一个调用返回整包预检结果。

    返回 dict 键：period / account_id / readonly / can_close / blockers /
    qualification / projected_income_tax / projected_pnl_carry /
    unclosed_projects / bank_reconciliation / reconciliation / sources。
    reconciliation 与报表页、助手读同一份核对结果（commands.reconciliation_summary）。
    can_close 仅在没有任何实际执行阻断项时为 True；待核资料独立显示，不伪装已核清。
    cutoff_date 给出且早于属期末日时，放行核对按该截止日取数（日报不借未来更正）。

    数据库本身异常（无表/锁定等 OperationalError）也返回阻断包而不是抛异常，
    让预检在异常账态下仍可读。
    """
    try:
        return _build_preview(db, account_id, period, require_confirm,
                              cutoff_date=cutoff_date)
    except OperationalError:  # noqa: BLE001 - 异常原文不进用户文案（Error-AP1），只进日志
        logger.exception("月结预检数据库读取失败，账户=%s 属期=%s", account_id, period)
        message = "数据库无法读取（异常账态，预检降级为阻断包）"
        return {
            "period": period,
            "account_id": account_id,
            "readonly": True,
            "can_close": False,
            "blockers": [{
                "code": _BLOCKER_LEDGER_MISSING.value,
                "message": message,
                "source": "database（schema/connection 异常）",
            }],
            "qualification": {"status": "unavailable", "small_micro_unconfirmed": None,
                              "missing_fields": [], "conflict_notes": [],
                              "qualification_status": "", "income_type": None,
                              "reduction_item": "", "note": message},
            "projected_income_tax": {"profit": None, "target": None, "posted": None,
                                     "delta": None, "postable": False, "note": message},
            "projected_pnl_carry": {"items": [], "total_revenue": None,
                                    "total_expense": None, "net_profit": None,
                                    "year_end": False, "year_end_transfer": None,
                                    "already_closed": False},
            "unclosed_projects": None,
            # 读取失败不能冒充"全部已确认"：明确不可用状态 + 空的确认值
            "closed_state": {"period": period, "closed": None, "label": "月结状态不可读",
                             "note": message, "source": SOURCE_CLOSED_STATE},
            "force_review":{"can_force":False,"reason_code":"read_failure","reason":message,"period":period,
                            "account_period_id":None,"original_move_ids":[],"original_moves":[]},
            "bank_reconciliation": {
                "state": BankReconciliationState.UNAVAILABLE,
                "all_confirmed": False,
                "blocking": True,
                "unconfirmed_count": None,
                "started_count": None,
                "account_count": None,
                "items": [],
                "note": message,
            },
            "pending_items": {
                "items": [], "total": None, "by_source": {},
                "amount_known_total": None, "amount_unknown_count": None,
                "coverage_gaps": [], "note": message,
            },
            "reconciliation": degraded_reconciliation_summary(period, message),
            "sources": ["database（异常账态降级：各块读数不可用）",
                        SOURCE_RECONCILIATION],
        }


def _build_preview(db: Any, account_id: int, period: str,
                   require_confirm: bool,
                   *, cutoff_date: Optional[date] = None) -> dict:
    effective_date = period_end_date(period)
    if cutoff_date is not None and cutoff_date < effective_date:
        effective_date = cutoff_date
    bank_info, bank_blockers = _bank_reconciliation_status(db, account_id, period)
    qualification, projected_tax, tax_blockers = _projected_income_tax(
        db, account_id, period)
    pnl, pnl_blockers = _projected_pnl_carry(db, account_id, period)

    unclosed = collect_unclosed_project_costs(db, account_id, period)
    unclosed_blockers = []
    if unclosed and require_confirm:
        unclosed_blockers.append({
            "code": _BLOCKER_UNCLOSED_PROJECTS.value,
            "message": "存在未结转项目成本（#168）：require_confirm=True 时月结阻断在 "
                       "409 MONTH_END_CONFIRM_REQUIRED；月结确认不会自动结转项目成本，"
                       "也不会改变用工性质（两套校验分离）",
            "source": SOURCE_UNCLOSED,
        })

    closed_state = _closed_state(db, account_id, period)
    pending = collect_pending_items(db, account_id, period, bank_info)

    # 放行核对（与执行、强制重算共用同一判断）：业务核对只算一次，再传给
    # 报表页共用的核对结果，避免同一请求重复核对；银行对账由 bank_blockers
    # 按 BR-12 既有门禁表达，不在放行核对里重复列同一原因。
    business = build_business_check(
        db, account_id, as_of_date=effective_date, period=period)
    release = evaluate_month_end_release(
        db, account_id, period, business=business)
    release_blockers = release["blockers"]

    from services.vat_periods import conflicting_cycle_declarations, declaration_periods_for_window
    from utils.period import period_bounds, next_month_start
    from enums import ACCOUNT_KIND_INDIVIDUAL_BUSINESS, TaxpayerType
    from models import Account
    start, _ = period_bounds(period)
    conflicts = conflicting_cycle_declarations(db, account_id, start, next_month_start(start))
    cycle_blockers = [{
        "code": "VALIDATION_ERROR",
        "message": f"当前增值税申报周期与既存申报 {', '.join(conflicts)} 冲突；请核对原始依据",
        "source": "services.vat_periods.conflicting_cycle_declarations",
    }] if conflicts else []
    account = db.get(Account, account_id)
    if account is not None and account.type == ACCOUNT_KIND_INDIVIDUAL_BUSINESS and not conflicts:
        from commands.tax_declaration_commands import compute_vat_declaration_facts
        for item in declaration_periods_for_window(db, account_id, start, next_month_start(start)):
            if item["taxpayer_type"] != TaxpayerType.SMALL_SCALE or item["is_quarter"]:
                continue
            try:
                compute_vat_declaration_facts(db, account_id, item["period"], item)
            except BusinessError as error:
                cycle_blockers.append({
                    "code": error.code.value,
                    "message": error.message,
                    "source": "services.vat_periods.check_monthly_exemption_history",
                })
    blockers = (bank_blockers + tax_blockers + pnl_blockers + unclosed_blockers
                + release_blockers + cycle_blockers)
    from services.accounting_periods import force_review
    preview = {
        "period": period,
        "account_id": account_id,
        "readonly": True,
        # 执行权限：只由阻断项决定，与"已月结""资料是否核清"分开
        "can_close": not blockers,
        "blockers": blockers,
        # 展示状态：已月结 / 银行对账 / 待核事项各自独立，互不代替
        "closed_state": closed_state,
        "force_review":force_review(db,account_id,period),
        "qualification": qualification,
        "projected_income_tax": projected_tax,
        "projected_pnl_carry": pnl,
        "unclosed_projects": unclosed,
        "bank_reconciliation": bank_info,
        "pending_items": pending,
        "sources": [
            SOURCE_UNCLOSED + "（待确认项目判据真相源）",
            SOURCE_TAX_ENGINE + "（资格状态与预计计提，只算不写）",
            SOURCE_PNL_BALANCES + "（预计损益结转余额读法，与执行同一读法）",
            SOURCE_BANK_REC,
            SOURCE_CLOSED_STATE,
            SOURCE_PENDING,
            SOURCE_RECONCILIATION + "（与报表页、助手共用的核对结果）",
            SOURCE_RELEASE_CHECK,
        ],
    }
    # 核对结果与报表页、助手同源：传入本预检包与已算好的业务核对，避免重复计算与递归。
    preview["reconciliation"] = build_reconciliation_summary(
        db, account_id, as_of_date=effective_date, period=period,
        month_end_preview=preview,
        precomputed_business=business,
    )
    return preview
