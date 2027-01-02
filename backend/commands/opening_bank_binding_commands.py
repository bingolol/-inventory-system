"""已记账的期初银行来源分配命令；不重复过账。"""

from utils.dataclass_compat import dataclass
from typing import Any


from .base import Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck
from commands.impact_opening_binding import OPENING_BANK_BIND_IMPACT
from lineage import writes
from operation_result import EntityType
from commands.contract import IdempotencyDecl
from commands.confirmation import ConfirmationDecl
from models import BankAccount, OpeningBalanceBankAllocation


def _opening_binding_date(cmd, db):
    from services.opening_bank_allocations import load_opening
    return load_opening(db, cmd.account_id, cmd.opening_id).date_l1


def _validate_opening_binding(cmd, db):
    from services.opening_bank_allocations import validate_binding
    _opening, plan = validate_binding(db, cmd.account_id, cmd.opening_id, cmd.bank_items)
    cmd.allocation_summary = "、".join(f"银行 #{f.bank_account_id} {f.amount}元" for f in plan)


def _audit_opening_binding(cmd, db, result):
    from commands.contract import AuditRecord
    return (AuditRecord(
        "bind_bank_allocations", EntityType.OPENING_BALANCE.value, cmd.opening_id,
        f"明确绑定期初银行分配：{cmd.allocation_summary}；没有再次过账",
        business_source={"opening_balance_id": cmd.opening_id, "bank_items": result["bank_items"]},
    ),)


@dataclass
class BindOpeningBankAllocations(Command):
    """明确分配已登记、未绑定银行期初；不重复登记总账凭证。"""
    business_date_field = _opening_binding_date
    period_closed_action = "绑定期初银行分配"
    opening_id: int = 0
    bank_items: Any = None

    contract = CommandContract(
        validation=(ValidationCheck("有效待分配原期初、实际逐户金额及期间和后续业务", _validate_opening_binding),),
        idempotency=IdempotencyDecl(
            key="opening_id", source="原有效期初ID同账唯一；同一分户事实返回原分配ID，变化走期初更正",
        ),
        audit=_audit_opening_binding, impact=OPENING_BANK_BIND_IMPACT,
        confirmation=ConfirmationDecl(summary="绑定期初 #{opening_id} 的实际银行分配：{allocation_summary}"),
    )

    def replay_if_already_applied(self, db):
        from services.opening_bank_allocations import binding_replay
        return binding_replay(db, self.account_id, self.opening_id, self.bank_items)


@register(BindOpeningBankAllocations)
class BindOpeningBankAllocationsHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    @writes(OpeningBalanceBankAllocation.amount_l1)
    def handle(self, cmd, db):
        from services.opening_bank_allocations import (
            validate_binding, require_zero_unallocated_banks, persist_allocations,
            read_allocations, binding_result,
        )
        opening, plan = validate_binding(db, cmd.account_id, cmd.opening_id, cmd.bank_items)
        banks = {bank.id: bank for bank in db.query(BankAccount).filter_by(account_id=cmd.account_id)}
        require_zero_unallocated_banks([(b.id, b.balance_l4) for b in banks.values()])
        persist_allocations(db, opening, plan)
        for f in plan:
            banks[f.bank_account_id].balance_l4 = f.amount
        db.flush()
        return binding_result(opening, read_allocations(db, opening))
