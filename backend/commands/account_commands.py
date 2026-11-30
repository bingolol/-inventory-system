from utils.dataclass_compat import dataclass
from typing import Any

import models

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import CommandContract, ValidationCheck
from enums import URBAN_TAX_RATE_TIER_VALUES
from errors import BusinessError, ErrorCode
from finance_integration import get_or_create_ledger_id
from lineage import writes
from services.taxpayer_history import record_initial_history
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

    contract = CommandContract(
        validation=(
            ValidationCheck("urban_tax_rate_tier_legal", _require_urban_tax_rate_tier),
        ),
        audit_waiver=(
            "建账是账本自身的创建：此时还没有可挂审计的账本，OperationLog 的 "
            "account_id 外键指向正在创建的这一行；身份事实由 taxpayer_history 的"
            "初始记录承载。"),
    )


@register(CreateAccount)
class CreateAccountHandler(CommandHandler):
    @writes(Account.taxpayer_type_l3)
    @writes(Account.urban_tax_rate_tier_l3)
    def handle(self, cmd: CreateAccount, db: Any) -> Any:
        # 档次合法性由声明单的 urban_tax_rate_tier_legal 步骤把关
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
