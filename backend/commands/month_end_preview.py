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
      * 银行调节表 ← BankReconciliation.status（与 handle 前置同一读法：
        存在调节表且状态非 confirmed 才算未确认，无调节表记录不阻断）。

  - 资格待核（small_micro_unconfirmed）时预检仍可读，但 can_close=False，
    预计计提 delta 明确标注为参考值不可过账（postable=False），缺失字段进
    阻断原因——绝不伪装"核验通过"。qualification 字段名保持稳定；缺失字段/
    冲突说明由引擎结果结构化携带（IncomeTaxResult.qualification_status /
    qualification_missing_fields / qualification_conflict_notes），预检不再解析
    回显文本，也不在预检里另判优惠口径。
"""

from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.exc import OperationalError

from errors import BusinessError, ErrorCode
from commands.month_end import collect_unclosed_project_costs

SOURCE_UNCLOSED = "commands.month_end.collect_unclosed_project_costs"
SOURCE_TAX_ENGINE = "engine_income_tax.IncomeTaxEngine.calculate"
SOURCE_PNL_BALANCES = "engine_period_close.PeriodCloseEngine.list_subaccount_balances"
SOURCE_BANK_REC = "models_bank.BankReconciliation.status（与 MonthEndCloseHandler.handle 前置同一读法）"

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
    """银行调节表状态：与 handle 前置同一读法（同表同字段同一阻断语义）。"""
    import models
    import models_bank

    items = []
    blockers = []
    bank_accounts = db.query(models.BankAccount).filter(
        models.BankAccount.account_id == account_id,
    ).all()
    for ba in bank_accounts:
        rec = db.query(models_bank.BankReconciliation).filter(
            models_bank.BankReconciliation.bank_account_id == ba.id,
            models_bank.BankReconciliation.account_id == account_id,
            models_bank.BankReconciliation.period == period,
        ).first()
        confirmed = bool(rec) and rec.status == "confirmed"
        items.append({
            "bank_account_id": ba.id,
            "bank_name": ba.bank_name,
            "account_number": ba.account_number,
            "status": rec.status if rec else None,
            "confirmed": confirmed,
        })
        if rec and rec.status != "confirmed":
            blockers.append({
                "code": _BLOCKER_BANK_UNCONFIRMED.value,
                "message": f"银行对账未完成: {ba.bank_name}({ba.account_number}) "
                           f"调节表状态为 {rec.status}，请先完成银行对账并确认",
                "source": SOURCE_BANK_REC,
            })
    # all_confirmed 与 handle 的阻断语义一致：有调节表且非 confirmed 才算未确认，
    # 该属期还没有调节表记录的银行账户不拦（item.status=None）。
    return {
        "all_confirmed": all(item["confirmed"] or item["status"] is None
                             for item in items) if items else True,
        "items": items,
    }, blockers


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
    # 缺失/冲突字段由引擎结果结构化携带（P0-2 接线），不再解析回显文本；
    # 未接线（None）归一为空清单
    missing_fields = list(result.qualification_missing_fields or [])
    conflict_notes = list(result.qualification_conflict_notes or [])
    rate_trace = result.trace.get("rate", {}) or {}
    income_type = rate_trace.get("income_type", "")

    if unconfirmed:
        status = "unconfirmed"
        missing_label = "、".join(missing_fields) if missing_fields else "法定采集字段"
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
        "postable": not unconfirmed,
        "note": note,
    }
    blockers = []
    if unconfirmed:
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
    import models
    from models_finance import AccountMove, Ledger
    from engine_period_close import PeriodCloseEngine
    from operation_result import EntityType
    from utils import Q2
    from utils.price import ROUND_HALF_UP
    from utils.period import parse_period
    from account_codes import PROFIT_FOR_YEAR

    period_start, close_dt = parse_period(period)
    engine = PeriodCloseEngine(db)
    ledger = db.query(Ledger).join(
        models.Account, Ledger.code == models.Account.code
    ).filter(models.Account.id == account_id).first()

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


def preview_month_close(db: Any, account_id: int, period: str) -> dict:
    """月结预检入口：纯读函数，一个调用返回整包预检结果。

    返回 dict 键：period / account_id / readonly / can_close / blockers /
    qualification / projected_income_tax / projected_pnl_carry /
    unclosed_projects / bank_reconciliation / sources。
    can_close 仅在没有任何阻断项时为 True；待核/阻断一律 False，不伪装通过。

    数据库本身异常（无表/锁定等 OperationalError）也返回阻断包而不是抛异常，
    让预检在异常账态下仍可读。
    """
    try:
        return _build_preview(db, account_id, period)
    except OperationalError as error:
        message = f"数据库无法读取（异常账态，预检降级为阻断包）：{error}"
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
            "bank_reconciliation": {"all_confirmed": True, "items": []},
            "sources": ["database（异常账态降级：各块读数不可用）"],
        }


def _build_preview(db: Any, account_id: int, period: str) -> dict:
    bank_info, bank_blockers = _bank_reconciliation_status(db, account_id, period)
    qualification, projected_tax, tax_blockers = _projected_income_tax(
        db, account_id, period)
    pnl, pnl_blockers = _projected_pnl_carry(db, account_id, period)

    unclosed = collect_unclosed_project_costs(db, account_id, period)
    unclosed_blockers = []
    if unclosed:
        unclosed_blockers.append({
            "code": _BLOCKER_UNCLOSED_PROJECTS.value,
            "message": "存在未结转项目成本（#168）：require_confirm=True 时月结阻断在 "
                       "409 MONTH_END_CONFIRM_REQUIRED；月结确认不会自动结转项目成本，"
                       "也不会改变用工性质（两套校验分离）",
            "source": SOURCE_UNCLOSED,
        })

    blockers = bank_blockers + tax_blockers + pnl_blockers + unclosed_blockers
    return {
        "period": period,
        "account_id": account_id,
        "readonly": True,
        "can_close": not blockers,
        "blockers": blockers,
        "qualification": qualification,
        "projected_income_tax": projected_tax,
        "projected_pnl_carry": pnl,
        "unclosed_projects": unclosed,
        "bank_reconciliation": bank_info,
        "sources": [
            SOURCE_UNCLOSED + "（待确认项目判据真相源）",
            SOURCE_TAX_ENGINE + "（资格状态与预计计提，只算不写）",
            SOURCE_PNL_BALANCES + "（预计损益结转余额读法，与执行同一读法）",
            SOURCE_BANK_REC,
        ],
    }
