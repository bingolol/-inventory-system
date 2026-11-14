"""所得税计算引擎 — 纯计算，不写入。"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from models import Account, TaxpayerTypeHistory
from models_finance import AccountMoveLine
from errors import BusinessError, ErrorCode
from crud.finance._snapshot import LedgerSnapshot
from crud.finance._profit import (
    REVENUE_CODES, COST_CODES, EXPENSE_CODES, SURCHARGE_SUB_CODES,
    NON_OP_INCOME_CODES, NON_OP_EXPENSE_CODES,
    compute_cumulative_profit,
)
from lineage import reads
from operation_result import EntityType
from policy.entity_profile import build_profile
from policy.qualification import resolve_qualification
from services.taxpayer_history import resolve_identity_for_period
from policy.policy_engine import calculate_income_tax as policy_income_tax
from utils import Q2
from utils.price import ROUND_HALF_UP
from utils.period import parse_period
from account_codes import INCOME_TAX_PAYABLE, TAXES_AND_SURCHARGES_EXPENSE

# 缴款及其红冲共用 source_type=payment（reverse_journal 保留原 source_model），
# 是现金结算事实不是计提：「已计提」只认 222105 上的计提族净发生（tax_income*），
# 排除缴款族——否则缴款借方会压低净额，被下次月结当成缺口再补提一遍（#295）。
# 其余来源（含人工/迁移凭证）保持计入，人工调整是刻意计提，不得被引擎重复补提。
PAYMENT_SOURCE_TYPES = frozenset({EntityType.PAYMENT.value})


@dataclass
class IncomeTaxResult:
    """所得税计算结果 — 全部 _l2 后缀

    delta_l2 在小微资格待核（postable=False）时只是按 25% 预缴口径出的参考值，
    不是可执行金额：调用方必须先过 assert_income_tax_postable 闸门才能据其过账。
    """
    profit_l2: Decimal
    tax_rate_l2: Decimal
    tax_payable_l2: Decimal
    posted_l2: Decimal
    delta_l2: Decimal
    trace: dict
    """{profit, rate, posted} 三组明细，可 JSON 序列化"""
    # GT-D10：小微资格未确认（从业人数/资产总额未采集）时，调用方必须回显
    small_micro_unconfirmed: bool = False
    small_micro_reduction_item: str = ""
    # 待核时未采集/待核实的法定条件中文名（顿号分隔，可能含冲突说明），供闸门错误定位
    small_micro_missing_item: str = ""
    # P0-2 接线：按属期解析的资格三态与结构化缺失/冲突说明（预检直接读字段，
    # 不再解析回显文本；未接线为 ""/None，形状只增不改；G-46：清单字段默认
    # 只允许显式空形态，用 None 表示未接线）
    qualification_status: str = ""  # qualified/disqualified/pending_review，未接线为 ""
    qualification_missing_fields: Optional[List[str]] = None
    qualification_conflict_notes: Optional[List[str]] = None

    @property
    def postable(self) -> bool:
        """「不可过账」显式可判：小微资格待核且 delta≠0 时为 False。

        正反两个方向都拦：计提与冲回本身都未经资格核实，目标值还是参考值。
        消费方一律以本属性为准，不自己拿 delta_l2 重新判——判定集中一处，
        避免各调用点口径漂移。派生属性恒与字段一致，不存在被顶替的存量默认。
        """
        return not (self.small_micro_unconfirmed
                    and self.delta_l2 != Decimal("0"))


# 资格事实补充入口指引：与 policy_engine 的「请到账本设置补录」口径一致
QUALIFICATION_SUPPLEMENT_ENTRY = "账本设置（期间资格资料维护）"


def assert_income_tax_postable(result: IncomeTaxResult, period: str) -> None:
    """资格待核闸门（P0-1）：小微资格未确认且测算差额非零时拒绝计提/冲回入账。

    待核时 delta_l2 只是参考值，正反两个方向都不能过账（计提与冲回本身都未经
    核实）；delta==0（亏损/零税）放行，月结照常结转损益，结果仍带
    income_tax_unconfirmed 供展示。硬阻断没有确认通道，不提供绕过参数；
    唯一出口是补录资格事实后重算。
    """
    if result.postable:
        return
    missing_items = [item for item in (result.small_micro_missing_item or "").split("、") if item]
    raise BusinessError(
        code=ErrorCode.INCOME_TAX_QUALIFICATION_PENDING,
        data={
            "period": period,
            "missing_fields": missing_items,
            "missing_fields_text": result.small_micro_missing_item or "资格资料",
            "delta_l2": str(result.delta_l2.quantize(Q2, rounding=ROUND_HALF_UP)),
            "supplement_entry": QUALIFICATION_SUPPLEMENT_ENTRY,
            "income_tax_unconfirmed": True,
        },
    )


class IncomeTaxEngine:
    """只算不写。caller 拿 delta_l2 决定是否过账。"""

    def __init__(self, db: Session):
        self.db = db

    @reads(AccountMoveLine.debit_l2)
    @reads(AccountMoveLine.credit_l2)
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    @reads(Account.surcharge_halved_l3)
    def calculate(self, account_id: int, period: str) -> IncomeTaxResult:
        period_start, close_dt = parse_period(period)
        year_start = datetime(period_start.year, 1, 1)

        import models
        account = self.db.query(models.Account).filter(models.Account.id == account_id).first()
        identity = resolve_identity_for_period(
            self.db, account, period_start.date(), close_dt.date()) if account else None
        vat_ov = identity["taxpayer_type_l3"] if identity else None
        profile = build_profile(account, period_start.date(), vat_type_override=vat_ov,
                                surcharge_halved_l3=account.surcharge_halved_l3 if account else None)

        sn = LedgerSnapshot(self.db, account_id, bs_cutoff=close_dt,
                            period_start=period_start, period_end=close_dt)

        # ── 1. 利润 + 科目明细 ──
        profit_trace = {}
        for code in REVENUE_CODES:
            d, c, _ = sn.trace_pnl_dc(code, year_start, close_dt)
            profit_trace[code] = {"debit": float(d), "credit": float(c), "net": float(c - d)}
        for code in COST_CODES:
            d, c, _ = sn.trace_pnl_dc(code, year_start, close_dt)
            profit_trace[code] = {"debit": float(d), "credit": float(c), "net": float(d - c)}
        for code in EXPENSE_CODES:
            d, c, _ = sn.trace_pnl_dc(code, year_start, close_dt)
            net = d - c
            if code == TAXES_AND_SURCHARGES_EXPENSE and net == Decimal("0"):
                for sub in SURCHARGE_SUB_CODES:
                    sd, sc, _ = sn.trace_pnl_dc(sub, year_start, close_dt)
                    net += sd - sc
            profit_trace[code] = {"debit": float(d), "credit": float(c), "net": float(net)}
        for code in NON_OP_INCOME_CODES:
            d, c, _ = sn.trace_pnl_dc(code, year_start, close_dt)
            profit_trace[code] = {"debit": float(d), "credit": float(c), "net": float(c - d)}
        for code in NON_OP_EXPENSE_CODES:
            d, c, _ = sn.trace_pnl_dc(code, year_start, close_dt)
            profit_trace[code] = {"debit": float(d), "credit": float(c), "net": float(d - c)}

        cumulative_profit = compute_cumulative_profit(sn, year_start, close_dt)

        # ── 2. 已计提（缴款借方不计入：缴款清负债，不回冲计提）──
        posted_d, posted_c, move_ids = sn.trace_per_dc(
            INCOME_TAX_PAYABLE, year_start, close_dt, exclude=PAYMENT_SOURCE_TYPES)
        posted = (posted_c - posted_d).quantize(Q2, rounding=ROUND_HALF_UP)
        posted_trace = {
            "科目": "222105 应交所得税",
            "贷方": float(posted_c), "借方": float(posted_d),
            "净额": float(posted), "凭证ID": [int(mid) for mid in move_ids],
        }

        # ── 3. 税率判定 ──
        # 小微优惠判定统一在 policy.calculate_income_tax 内完成（月结与 A200000
        # 申报表同一真相源），这里不再单独 refine；回显用结果里的实际口径。
        income_type = profile.income_type

        if income_type == "personal":
            return IncomeTaxResult(
                profit_l2=cumulative_profit, tax_rate_l2=Decimal("0"),
                tax_payable_l2=Decimal("0"), posted_l2=posted,
                delta_l2=Decimal("0"),
                trace={"profit": profit_trace,
                       "rate": {"income_type": "personal", "rate": 0, "reason": "个体工商户缴个税"},
                       "posted": posted_trace},
            )

        # P0-2 接线：小微资格按属期事实解析（12 月→annual，其余月份→季度预缴），
        # 资格三态以 assessment 为唯一权威，Account.employee_count_l3/total_assets_l3
        # 不再参与所得税判定（缺事实行即待核，不拿账本当前值顶数）。
        assessment = resolve_qualification(self.db, account_id, period_start.date())
        result = policy_income_tax(profile=profile, profit=cumulative_profit,
                                   qualification=assessment)

        return IncomeTaxResult(
            profit_l2=cumulative_profit, tax_rate_l2=result.tax_rate,
            tax_payable_l2=result.tax_payable, posted_l2=posted,
            delta_l2=(result.tax_payable - posted).quantize(Q2, rounding=ROUND_HALF_UP),
            small_micro_unconfirmed=result.small_micro_unconfirmed,
            small_micro_reduction_item=result.reduction_item or "",
            small_micro_missing_item=result.small_micro_missing or "",
            qualification_status=result.qualification_status,
            qualification_missing_fields=result.qualification_missing_fields,
            qualification_conflict_notes=result.qualification_conflict_notes,
            trace={
                "profit": profit_trace,
                "rate": {"income_type": result.applied_income_type,
                         "final_type": result.applied_income_type,
                         "rate": float(result.tax_rate),
                         "reduction": result.reduction_item or "",
                         "profit_l2": float(cumulative_profit)},
                "posted": posted_trace,
            },
        )
