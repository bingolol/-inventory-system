"""手工现金流水命令；所有写入口共用既有停用合同。"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from typing import Any, Optional

import models

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck
from commands.impact_readonly import READONLY_MUTATION_IMPACT
from crud.base import log_op
import errors
from errors import BusinessError, ErrorCode
from enums import derive_flow_category, flow_business_kind_for_counter_account
from lineage import writes
from account_codes import (
    CHART_OF_ACCOUNTS, account_code_exists, ACCOUNTS_PAYABLE,
    ASSET_DISPOSAL_GAINS, FIXED_ASSETS, LONG_TERM_LOANS,
    MAIN_BUSINESS_INCOME, SELLING_EXPENSES, SHORT_TERM_LOANS,
)
from operation_result import EntityType
from services.manual_cash_policy import require_manual_cash_writes_enabled
from models import CashFlowTransaction


def _validate_manual_cash_disabled(cmd, db):
    require_manual_cash_writes_enabled()


_MANUAL_CASH_DISABLED_CONTRACT = CommandContract(
    validation=(ValidationCheck("manual_cash_disabled", _validate_manual_cash_disabled),),
    audit=lambda cmd,db,result: (),  # no successful manual cash mutation exists
    impact=READONLY_MUTATION_IMPACT,
)


@dataclass(kw_only=True)
class CreateCashFlowTransaction(Command):
    contract = _MANUAL_CASH_DISABLED_CONTRACT
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    type: str = ""                          # inflow / outflow
    amount: Any = None                      # Decimal
    description: str = ""
    transaction_date: str = ""              # YYYY-MM-DD
    counter_account_code: str      # 对方科目编码（分类按它派生，#216）
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None


@register(CreateCashFlowTransaction)
class CreateCashFlowTransactionHandler(CommandHandler):
    @writes(CashFlowTransaction.amount_l1)
    @writes(CashFlowTransaction.flow_category_l2)
    @writes(CashFlowTransaction.transaction_date_l1)
    def handle(self, cmd: CreateCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
        # 1. 分类按业务事实（对方科目）派生（#216）：命令层不再接受调用方传分类字面量，
        #    未传也不再静默兑默认；派生判定唯一入口在 enums
        flow_category = derive_flow_category(
            flow_business_kind_for_counter_account(cmd.counter_account_code))
        transaction = models.CashFlowTransaction(
            account_id=cmd.account_id,
            type=cmd.type,
            amount_l1=cmd.amount,
            flow_category_l2=flow_category,
            description=cmd.description,
            transaction_date_l1=datetime.strptime(cmd.transaction_date, "%Y-%m-%d"),
            source_type=cmd.related_entity_type,
            source_id=cmd.related_entity_id,
        )
        db.add(transaction)
        db.flush()

        # 2. 过账到总账：对方科目就是这笔流水的业务事实，直接用它，不按分类再猜一次。
        #    缺值即拒（TRUTH_SOURCE_FIELD_MISSING），不存在即拒（给合法值清单）。
        from finance_integration import post_journal
        counter_account = cmd.counter_account_code
        if not counter_account:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "counter_account_code", "field_label": "对方科目"},
            )
        if not account_code_exists(counter_account):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "counter_account_code", "field_label": "对方科目",
                      "details": errors.legal_values_text(
                          [entry[0] for entry in CHART_OF_ACCOUNTS])},
            )
        post_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, {
            "amount": cmd.amount,
            "direction": cmd.type,
            "flow_category": flow_category,
            "counter_account": counter_account,
            "date": cmd.transaction_date,
            "source_model": EntityType.CASH_FLOW.value,
            "source_id": transaction.id,
        })

        # 3. 日志
        log_op(db, cmd.account_id, "create", EntityType.CASH_FLOW.value, transaction.id,
             f"创建现金流水: {cmd.type} {cmd.amount}", operator=cmd.operator)
        db.flush()
        return transaction


# ═══════════════════════════════════════════════════════════
# 4. UpdateCashFlowTransaction — 更新现金流水
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateCashFlowTransaction(Command):
    contract = _MANUAL_CASH_DISABLED_CONTRACT
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    transaction_id: int = 0
    type: Optional[str] = None
    amount: Any = None                      # Optional[Decimal]
    description: Optional[str] = None
    transaction_date: Optional[str] = None  # YYYY-MM-DD
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None
    # flow_category 入参已随 #216 撤销：分类由引擎按业务事实派生，命令层
    # 不再接受调用方传分类字面量；更新不改业务事实，分类维持原派生值


@register(UpdateCashFlowTransaction)
class UpdateCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: UpdateCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
        # 1. 查记录
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "现金流水", "order_id": cmd.transaction_id})

        if getattr(transaction, "is_reversed", False):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已冲红，禁止更新"},
                ai_instruction="STOP_RETRYING. 已冲红的现金流水不能更新，如需调整请创建新记录。",
            )

        # 2. 冲红原总账凭证（不修改 AccountMove，只 INSERT 反向凭证）
        from finance_integration import reverse_journal, post_journal
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)

        # 3. 更新业务字段
        if cmd.type is not None:
            transaction.type = cmd.type
        if cmd.amount is not None:
            transaction.amount_l1 = cmd.amount
        if cmd.description is not None:
            transaction.description = cmd.description
        if cmd.transaction_date is not None:
            try:
                transaction.transaction_date_l1 = datetime.strptime(cmd.transaction_date, "%Y-%m-%d")
            except ValueError:
                raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": cmd.transaction_date})
        if cmd.related_entity_type is not None:
            transaction.source_type = cmd.related_entity_type
        if cmd.related_entity_id is not None:
            transaction.source_id = cmd.related_entity_id

        # 4. 重新生成总账凭证
        counter_account = getattr(cmd, "counter_account_code", None)
        if not counter_account:
            counter_account = ACCOUNTS_PAYABLE
        if not counter_account or counter_account == ACCOUNTS_PAYABLE:
            mapping = {
                ("operating", "inflow"): MAIN_BUSINESS_INCOME,
                ("operating", "outflow"): SELLING_EXPENSES,
                ("investing", "inflow"): ASSET_DISPOSAL_GAINS,
                ("investing", "outflow"): FIXED_ASSETS,
                ("financing", "inflow"): SHORT_TERM_LOANS,
                ("financing", "outflow"): LONG_TERM_LOANS,
            }
            counter_account = mapping.get((transaction.flow_category_l2, transaction.type), ACCOUNTS_PAYABLE)
        post_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, {
            "amount": transaction.amount_l1,
            "direction": transaction.type,
            "flow_category": transaction.flow_category_l2,
            "counter_account": counter_account,
            "date": transaction.transaction_date_l1.strftime("%Y-%m-%d"),
            "source_model": EntityType.CASH_FLOW.value,
            "source_id": transaction.id,
        })

        # 5. 日志
        log_op(db, cmd.account_id, "update", EntityType.CASH_FLOW.value, cmd.transaction_id,
             f"更新现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return transaction


# ═══════════════════════════════════════════════════════════
# 5. DeleteCashFlowTransaction — 删除现金流水
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteCashFlowTransaction(Command):
    contract = _MANUAL_CASH_DISABLED_CONTRACT
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    transaction_id: int = 0


@register(DeleteCashFlowTransaction)
class DeleteCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: DeleteCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
        # 1. 查记录
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "现金流水", "order_id": cmd.transaction_id})

        if getattr(transaction, "is_reversed", False):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已被冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该现金流水已冲红。",
            )

        # 2. 冲红总账凭证 + 标记已冲红（不物理删除，保留审计轨迹）
        from finance_integration import reverse_journal
        from datetime import datetime
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)
        transaction.is_reversed = True
        transaction.reversed_at = datetime.now()

        log_op(db, cmd.account_id, "delete", EntityType.CASH_FLOW.value, cmd.transaction_id,
             f"删除(冲红)现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return True


@dataclass
class ReverseCashFlowTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """红冲现金流水：冲红总账凭证 + 标记已冲红（不物理删除，保留审计轨迹）。

    展示层（routers/cash_flows）只 dispatch，凭证冲红原语不得在路由层直调——
    命令层才是校验、幂等与审计的落点。
    """
    contract = _MANUAL_CASH_DISABLED_CONTRACT
    transaction_id: int = 0


@register(ReverseCashFlowTransaction)
class ReverseCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(
                code=ErrorCode.CASH_FLOW_NOT_FOUND,
                data={"transaction_id": cmd.transaction_id},
            )

        if transaction.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已被冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该现金流水已冲红。",
            )

        # 冲红总账凭证（reverse_journal 自带幂等）
        from finance_integration import reverse_journal
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)

        transaction.is_reversed = True
        transaction.reversed_at = datetime.now()

        log_op(db, cmd.account_id, "reverse", EntityType.CASH_FLOW.value, cmd.transaction_id,
               f"红冲现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return {"transaction_id": cmd.transaction_id, "is_reversed": True}
