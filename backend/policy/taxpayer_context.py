"""身份段 → 增值税计算口径/申报期频率的唯一映射

"小规模纳税人 / 一般纳税人 / 小型微利企业"对应"能否抵扣进项 + 默认税率"只在这里定义。
订单录入、凭证过账、任何命令都从这里取，不得在各处另写 if/else，
否则同一张单据在不同链路会算出不同税额（#83）。

申报期频率（小规模按核定周期、一般纳税人按月）同样只在这里定义；红冲检查等调用方
不得直读 Account.taxpayer_type_l3 另写判断（G-36，审查 M7）。

注意：`small_micro` 是所得税优惠资格，不是增值税申报身份；它的增值税口径
与 `small_scale` 相同，这里显式登记而不是靠"非 general 即小规模"的隐式回落。
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from enums import ACCOUNT_KIND_INDIVIDUAL_BUSINESS, TaxpayerType, VatFilingCycle, VAT_FILING_CYCLE_VALUES
from errors import BusinessError, ErrorCode
from policy.vat_facts import VAT_GENERAL_DEFAULT_RATE, VAT_SMALL_SCALE_SYNDICATED_RATE
from utils.period import month_period_of, quarter_period_of
from lineage import reads
from models import Account


@dataclass(frozen=True)
class TaxpayerContext:
    """某一身份段适用的增值税计算口径。"""
    taxpayer_type: str
    enable_vat_deduction: bool
    default_vat_rate: Decimal


_TAXPAYER_RULES = {
    TaxpayerType.GENERAL: (True, VAT_GENERAL_DEFAULT_RATE),
    TaxpayerType.SMALL_SCALE: (False, VAT_SMALL_SCALE_SYNDICATED_RATE),
    TaxpayerType.SMALL_MICRO: (False, VAT_SMALL_SCALE_SYNDICATED_RATE),
}


def context_for_taxpayer_type(taxpayer_type: str) -> TaxpayerContext:
    """按身份段取计算口径；未知身份段明确报错，不猜默认值。"""
    if taxpayer_type not in _TAXPAYER_RULES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未知纳税人身份段：{taxpayer_type}"},
        )
    enable_vat_deduction, rate_fact = _TAXPAYER_RULES[taxpayer_type]
    return TaxpayerContext(
        taxpayer_type=taxpayer_type,
        enable_vat_deduction=enable_vat_deduction,
        default_vat_rate=rate_fact.value,
    )


def context_for_date(db, account, business_date: date) -> TaxpayerContext:
    """按业务日期解析身份段，再取该身份段的计算口径。

    身份历史无法判定（缺基线/未确认/早于基线）时由解析器明确报错，不回落当前身份。
    """
    from services.taxpayer_history import resolve_identity_record
    identity = resolve_identity_record(db, account, business_date)
    return context_for_taxpayer_type(identity["taxpayer_type_l3"])


@reads(Account.vat_filing_cycle_l3)
def vat_filing_cycle_for_type(account, taxpayer_type: str) -> str:
    """业务所属期身份 + 已明确采集的个体户申报周期，不由收入反推。

    公司小规模沿用既有按季度口径；一般纳税人沿用按月。
    个体户历史缺配置不猜。无具备有效日期的周期历史，已有业务禁止静默修改。
    """
    if taxpayer_type != TaxpayerType.SMALL_SCALE:
        return VatFilingCycle.MONTHLY
    if getattr(account, "type", None) != ACCOUNT_KIND_INDIVIDUAL_BUSINESS:
        return VatFilingCycle.QUARTERLY
    cycle = account.vat_filing_cycle_l3
    if cycle not in VAT_FILING_CYCLE_VALUES:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
            "field": "Account.vat_filing_cycle_l3", "field_label": "增值税申报周期",
            "details": "请根据主管税务机关核定的周期确认账本，不能推测周期",
        })
    return cycle


def vat_declaration_period_of(account, business_date: date, *, taxpayer_type=None) -> str:
    """所属期申报标签。调用方有历史身份时须显式传入，不从格式猜身份。"""
    identity = taxpayer_type if taxpayer_type is not None else (
        account.taxpayer_type_l3 if account is not None else None)
    if vat_filing_cycle_for_type(account, identity) == VatFilingCycle.QUARTERLY:
        return quarter_period_of(business_date)
    return month_period_of(business_date)
