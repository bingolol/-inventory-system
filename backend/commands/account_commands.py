from dataclasses import dataclass
from typing import Any

import models

from .base import Command, CommandHandler, register
from finance_integration import get_or_create_ledger_id
from lineage import writes, TIER_L3
from services.taxpayer_history import record_initial_history


@dataclass
class CreateAccount(Command):
    name: str = ""
    type: str = "company"
    code: str = ""
    taxpayer_type: str = "small_scale"


@register(CreateAccount)
class CreateAccountHandler(CommandHandler):
    @writes("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
    def handle(self, cmd: CreateAccount, db: Any) -> Any:
        code = cmd.code
        if not code:
            import time
            code = f"acc_{int(time.time() * 1000) % 1000000}"
        account = models.Account(
            name=cmd.name, type=cmd.type, code=code,
            taxpayer_type_l3=cmd.taxpayer_type,
        )
        db.add(account)
        db.flush()
        get_or_create_ledger_id(db, account.id)
        record_initial_history(db, account, cmd.taxpayer_type)
        return account
