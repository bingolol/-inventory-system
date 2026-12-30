from utils.dataclass_compat import dataclass
from typing import Any, Optional
from datetime import date
from decimal import Decimal

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import AuditRecord, CommandContract, ValidationCheck
from .impact_create_account import CREATE_ACCOUNT_IMPACT
from enums import URBAN_TAX_RATE_TIER_VALUES
from errors import BusinessError, ErrorCode
from finance_integration import initialize_new_ledger
from lineage import writes
from models import Account


def _require_urban_tax_rate_tier(cmd, db) -> None:
    """建账必须显式选城建税档次：档次决定附加税减半与税率，不能猜。"""
    if cmd.urban_tax_rate_tier in URBAN_TAX_RATE_TIER_VALUES:
        return
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"field": "urban_tax_rate_tier",
              "legal_values": list(URBAN_TAX_RATE_TIER_VALUES),
              "details": f"建账必须选择城建税档次：{cmd.urban_tax_rate_tier or '未提供'}"},
    )


@dataclass(kw_only=True)
class CreateAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    name: str = ""
    type: str
    code: str = ""
    taxpayer_type: str
    urban_tax_rate_tier: str = ""
    initial_effective_date: Optional[date] = None
    income_tax_method: Optional[str] = None
    vat_filing_cycle: Optional[str] = None
    employee_count: Optional[int] = None
    total_assets: Optional[Decimal] = None

    contract = CommandContract(
        validation=(
            ValidationCheck("urban_tax_rate_tier_legal", _require_urban_tax_rate_tier),
        ),
        audit=lambda cmd, db, result: (AuditRecord("create", "account", result.id, "明确创建新账套及标准零余额总账"),),
        impact=CREATE_ACCOUNT_IMPACT,
    )


@register(CreateAccount)
class CreateAccountHandler(CommandHandler):
    @writes(Account.taxpayer_type_l3)
    @writes(Account.urban_tax_rate_tier_l3)
    def handle(self, cmd: CreateAccount, db: Any) -> Any:
        from crud.base import create_account
        # Use the existing true input/identity creation exactly once. This
        # explicit administrator command owns empty GL initialization.
        account = create_account(db, name=cmd.name, type=cmd.type, code=cmd.code,
            taxpayer_type=cmd.taxpayer_type, urban_tax_rate_tier=cmd.urban_tax_rate_tier,
            initial_effective_date=cmd.initial_effective_date, income_tax_method=cmd.income_tax_method,
            vat_filing_cycle=cmd.vat_filing_cycle, employee_count=cmd.employee_count, total_assets=cmd.total_assets)
        initialize_new_ledger(db, account.id)
        return account
