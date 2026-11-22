from dataclasses import dataclass
from typing import Any

import models

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from enums import URBAN_TAX_RATE_TIER_VALUES
from errors import BusinessError, ErrorCode
from finance_integration import get_or_create_ledger_id
from lineage import writes
from services.taxpayer_history import record_initial_history
from models import Account


@dataclass(kw_only=True)
class CreateAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    name: str = ""
    type: str
    code: str = ""
    taxpayer_type: str
    urban_tax_rate_tier: str = ""


@register(CreateAccount)
class CreateAccountHandler(CommandHandler):
    @writes(Account.taxpayer_type_l3)
    @writes(Account.urban_tax_rate_tier_l3)
    def handle(self, cmd: CreateAccount, db: Any) -> Any:
        if cmd.urban_tax_rate_tier not in URBAN_TAX_RATE_TIER_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "urban_tax_rate_tier",
                      "legal_values": list(URBAN_TAX_RATE_TIER_VALUES),
                      "details": f"建账必须选择城建税档次：{cmd.urban_tax_rate_tier or '未提供'}"},
            )
        code = cmd.code
        if not code:
            import time
            code = f"acc_{int(time.time() * 1000) % 1000000}"
        account = models.Account(
            name=cmd.name, type=cmd.type, code=code,
            taxpayer_type_l3=cmd.taxpayer_type,
            urban_tax_rate_tier_l3=cmd.urban_tax_rate_tier,
        )
        db.add(account)
        db.flush()
        get_or_create_ledger_id(db, account.id)
        record_initial_history(db, account, cmd.taxpayer_type)
        return account
