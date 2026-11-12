"""层 2：主体画像（Entity Profile）— 一次计算处处复用

统一的小规模↔小微映射、纳税人类型归类。
surcharge_halved_l3（附加税减半）来自 Account 配置，独立于 income_type，消除循环依赖。
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional, TYPE_CHECKING

from enums import ACCOUNT_KIND_INDIVIDUAL_BUSINESS, ACCOUNT_KIND_PERSONAL
from errors import BusinessError, ErrorCode
from lineage import reads
from models import Account
from policy.taxpayer_context import context_for_taxpayer_type
from services.taxpayer_history import resolve_historical_taxpayer_type

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


# GT-D10：小型微利企业法定条件（财政部 税务总局公告 2023 年第 12 号）
SMALL_MICRO_MAX_EMPLOYEES = 300
SMALL_MICRO_MAX_TOTAL_ASSETS = Decimal("50000000")


@dataclass(frozen=True)
class EntityProfile:
    vat_type: str        # small_scale / general
    income_type: str     # personal / small_micro / general（仅用于所得税）
    surcharge_halved_l3: bool  # 来自 Account.surcharge_halved_l3，独立于 income_type
    effective_date: date
    urban_tax_rate_tier: Optional[str] = None  # 来自 Account.urban_tax_rate_tier_l3；缺值由附加税计算处报错
    # True = 调用方没给属期，effective_date 是「按今天」取的（§2.9 禁止的回落形态，
    # 保留只为 #196 的参考计算用途；真实计算必须显式传属期）
    ref_date_assumed: bool = False
    # GT-D10：小型微利另两项法定条件；None＝未采集，不当作 0（见 small_micro_disqualifier）
    employee_count: Optional[int] = None
    total_assets: Optional[Decimal] = None


def resolve_taxpayer_type_by_date(account: "Account", db: "Session", ref_date: date) -> str:
    """根据身份历史确定指定日期适用的纳税人类型；缺初始记录时明确报错。"""
    return resolve_historical_taxpayer_type(db, account, ref_date)


@reads(Account.taxpayer_type_l3)
def vat_deduction_enabled(account: "Account") -> bool:
    """下单前按账本当前身份判断进项抵扣资格；凭证过账仍按业务日期解析。

    身份段与抵扣口径的对应关系集中定义在 policy.taxpayer_context，
    本函数只做取数，不在调用点另写 `== "general"`（#83）。
    """
    if account is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "账本信息缺失，无法判断进项税抵扣资格"})
    taxpayer_type = account.taxpayer_type_l3
    if not taxpayer_type:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "Account.taxpayer_type_l3", "field_label": "纳税人类型"},
        )
    return context_for_taxpayer_type(taxpayer_type).enable_vat_deduction


@reads(Account.employee_count_l3)
@reads(Account.total_assets_l3)
def build_profile(account: "Account", ref_date: Optional[date] = None,
                  vat_type_override: Optional[str] = None,
                  surcharge_halved_l3: Optional[bool] = None) -> EntityProfile:
    """从 Account 构建主体画像。

    surcharge_halved_l3 与 income_type 独立：
    - surcharge_halved_l3 来自 Account 配置（创建账本时设定，年末评估更新）
    - income_type 由纳税人类型 + 利润精炼决定，仅用于所得税

    vat_type_override: 覆盖纳税人类型（用于历史月份回溯）。
    surcharge_halved_l3: 覆盖附加税减半标志。为 None 时使用 account.surcharge_halved_l3。
    """
    if account is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "账本信息缺失，无法构建主体画像"})
    # 审查 H2（#89 收尾）：与 vat_deduction_enabled 同口径，身份缺值不猜小规模。
    # 传了 vat_type_override（历史回溯）就不读 account 的身份字段。
    if vat_type_override is None and not account.taxpayer_type_l3:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "Account.taxpayer_type_l3", "field_label": "纳税人类型"},
        )
    # 画像里的税率、起征点、附加税减半全按属期取档。真实计算必须传属期；
    # 不传时按今天取，并把 ref_date_assumed 标记为 True（§2.9 禁止静默回落，
    # 但 #196 的参考计算用途要保留，所以让「按今天算的」可被上层识别）。
    ref_date_assumed = ref_date is None
    effective_date = ref_date or date.today()
    vat_type = vat_type_override if vat_type_override is not None else account.taxpayer_type_l3
    # Account.type 列 nullable=False（models.py），直接读；旧猜值 "company" 已随开头守卫失去意义。
    entity_type = account.type

    if entity_type in (ACCOUNT_KIND_PERSONAL, ACCOUNT_KIND_INDIVIDUAL_BUSINESS):
        # 个人流水账与个体工商户都不缴企业所得税，同归 personal 所得税口径；
        # 经营所得个税不在这里算（按经营者申报，另属经营所得模块）。
        income_type = "personal"
    elif vat_type == "small_scale":
        income_type = "small_micro"
    else:
        income_type = "general"

    # surcharge_halved_l3 从 Account 配置读取，不依赖 income_type
    if surcharge_halved_l3 is None:
        surcharge_halved_l3 = account.surcharge_halved_l3 if account else False

    return EntityProfile(
        vat_type=vat_type,
        income_type=income_type,
        surcharge_halved_l3=surcharge_halved_l3,
        effective_date=effective_date,
        urban_tax_rate_tier=getattr(account, "urban_tax_rate_tier_l3", None) if account else None,
        ref_date_assumed=ref_date_assumed,
        employee_count=getattr(account, "employee_count_l3", None) if account else None,
        total_assets=getattr(account, "total_assets_l3", None) if account else None,
    )


def _historical_vat_type(account, db: "Session", ref_date: Optional[date]) -> Optional[str]:
    if account is None or ref_date is None:
        return None
    return resolve_taxpayer_type_by_date(account, db, ref_date)


def load_profile(db: "Session", account_id: int,
                 ref_date: Optional[date] = None) -> EntityProfile:
    """一次加载 Account 并构建画像；给 ref_date 时按历史纳税人身份。"""
    account = db.query(Account).filter(Account.id == account_id).first()
    return build_profile(
        account, ref_date,
        vat_type_override=_historical_vat_type(account, db, ref_date),
    )


def load_account_with_profile(db: "Session", account_id: int,
                              ref_date: Optional[date] = None):
    """需要 ORM 账本对象时的一次加载入口，同时返回画像。"""
    account = db.query(Account).filter(Account.id == account_id).first()
    return account, build_profile(
        account, ref_date,
        vat_type_override=_historical_vat_type(account, db, ref_date),
    )


def small_micro_disqualifier(profile: EntityProfile, profit: "Decimal",
                             threshold: "Decimal") -> Optional[str]:
    """返回不符合小型微利条件的原因；全部满足时返回 None（GT-D10）。

    三项法定条件必须同时满足：年应纳税所得额、从业人数、资产总额。
    缺采集值不代填 0，返回明确原因，由调用方按法定税率计算并回显。
    """
    if profit > threshold:
        return f"年应纳税所得额超过 {threshold}"
    if profile.employee_count is None:
        return "从业人数未采集（不能确认≤300人）"
    if profile.employee_count > SMALL_MICRO_MAX_EMPLOYEES:
        return f"从业人数 {profile.employee_count} 人超过 {SMALL_MICRO_MAX_EMPLOYEES} 人"
    if profile.total_assets is None:
        return "资产总额未采集（不能确认≤5000万元）"
    if Decimal(str(profile.total_assets)) > SMALL_MICRO_MAX_TOTAL_ASSETS:
        return f"资产总额 {profile.total_assets} 元超过 5000 万元"
    return None


def refine_small_micro(profile: EntityProfile, profit: "Decimal", threshold: "Decimal") -> EntityProfile:
    """对一般纳税人进一步判定小型微利企业身份（利润 + 人数 + 资产三项门槛）。

    仅影响 income_type（所得税税率），不影响 surcharge_halved_l3。
    """
    if profile.income_type != "general":
        return profile
    if small_micro_disqualifier(profile, profit, threshold) is not None:
        return profile
    return EntityProfile(
        vat_type=profile.vat_type,
        income_type="small_micro",
        surcharge_halved_l3=profile.surcharge_halved_l3,  # 保持原值，不覆盖
        effective_date=profile.effective_date,
        urban_tax_rate_tier=profile.urban_tax_rate_tier,
        ref_date_assumed=profile.ref_date_assumed,
        employee_count=profile.employee_count,
        total_assets=profile.total_assets,
    )
