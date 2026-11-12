"""银行账户 / 银行流水 / 银行对账杂项 Command + Handler

原 routers/bank_accounts.py、routers/bank_transactions.py、routers/bank_reconcile.py
中的直接写端点下沉到本模块，router 只负责 HTTP 解析 + dispatch。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from commands.base import Command, CommandHandler, register
from crud.base import log_op
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode, NO_BANK_ACCOUNT_MSG
from enums import FlowBusinessKind
from finance_integration import post_bank_fee_journal
from lineage import writes
from models import BankAccount, BankTransaction
from operation_result import EntityType, OperationResult, OperationType
from schemas.bank import (
    BankAccountCreate,
    BankAccountUpdate,
    BankTransactionCreate,
    BankAccountOut,
    BankTransactionOut,
)
from utils import _d
from utils.price import ROUND_HALF_UP


# ═══════════════════════════════════════════════════════════
# BankAccount Commands
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankAccount(Command):
    data: Optional[BankAccountCreate] = None


@register(CreateBankAccount)
class CreateBankAccountHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    def handle(self, cmd: CreateBankAccount, db: Any) -> Any:
        import models as _models

        data = cmd.data
        if data.balance is not None and data.balance > 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "开户时不支持直接录入期初余额。请先创建银行账户（余额为0），"
                        "再通过「期初余额」功能录入银行存款期初，系统会自动过账到总账 1002 科目。"},
                ai_instruction="STOP_RETRYING. 期初余额必须走 OpeningBalance 流程，不能在开户时直接录入。"
            )

        # 期初银行余额只归属首个银行账户：开户前先数一次，第二个及以后的账户从 0 起
        is_first_bank_account = db.query(BankAccount).filter(
            BankAccount.account_id == cmd.account_id,
        ).count() == 0

        bank_account = BankAccount(
            account_id=cmd.account_id,
            bank_name=data.bank_name,
            account_number=data.account_number,
            balance_l4=Decimal('0'),
            description=data.description
        )
        db.add(bank_account)
        db.flush()

        # 反向同步：若账本已有期初余额中的 bank_balance 但此前无银行账户导致未同步。
        # 已有账户时不能再同步一次，否则同一笔期初被记进两个账户，账户子账合计翻倍。
        latest_ob = None if not is_first_bank_account else db.query(_models.OpeningBalance).filter(
            _models.OpeningBalance.account_id == cmd.account_id,
        ).order_by(_models.OpeningBalance.date_l1.desc()).first()
        if latest_ob and latest_ob.bank_balance_l1 and latest_ob.bank_balance_l1 > 0:
            bank_account.balance_l4 = Decimal(str(latest_ob.bank_balance_l1)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        log_op(db, cmd.account_id, "create", "bank_account", bank_account.id,
               f"创建银行账户: {data.bank_name} {data.account_number}", operator=cmd.operator)

        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


@dataclass
class UpdateBankAccount(Command):
    bank_account_id: int = 0
    data: Optional[BankAccountUpdate] = None


@register(UpdateBankAccount)
class UpdateBankAccountHandler(CommandHandler):
    def handle(self, cmd: UpdateBankAccount, db: Any) -> Any:
        data = cmd.data
        bank_account = db.query(BankAccount).filter(
            BankAccount.id == cmd.bank_account_id,
            BankAccount.account_id == cmd.account_id,
        ).first()
        if not bank_account:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": cmd.bank_account_id})

        if data.bank_name is not None:
            bank_account.bank_name = data.bank_name
        if data.account_number is not None:
            bank_account.account_number = data.account_number
        if data.description is not None:
            bank_account.description = data.description

        db.flush()
        log_op(db, cmd.account_id, "update", "bank_account", bank_account.id,
               f"更新银行账户: {bank_account.bank_name}", operator=cmd.operator)

        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


@dataclass
class DeleteBankAccount(Command):
    bank_account_id: int = 0


@register(DeleteBankAccount)
class DeleteBankAccountHandler(CommandHandler):
    def handle(self, cmd: DeleteBankAccount, db: Any) -> Any:
        import models as _models

        bank_account = db.query(BankAccount).filter(
            BankAccount.id == cmd.bank_account_id,
            BankAccount.account_id == cmd.account_id,
        ).first()
        if not bank_account:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": cmd.bank_account_id})

        transactions_count = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == cmd.bank_account_id
        ).count()
        payments_count = db.query(_models.Payment).filter(
            _models.Payment.bank_account_id == cmd.bank_account_id
        ).count()
        receipts_count = db.query(_models.Receipt).filter(
            _models.Receipt.bank_account_id == cmd.bank_account_id
        ).count()

        if transactions_count + payments_count + receipts_count > 0:
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"details": f"该银行账户存在关联的银行流水({transactions_count})、付款({payments_count})、收款({receipts_count})记录，无法删除"},
                ai_instruction="STOP_RETRYING. 该银行账户有关联数据，无法删除。如需删除，请先清理关联的银行流水、付款、收款记录。"
            )

        log_op(db, cmd.account_id, "delete", "bank_account", bank_account.id,
               f"删除银行账户: {bank_account.bank_name}", operator=cmd.operator)
        db.delete(bank_account)
        db.flush()
        return {"message": "银行账户已删除"}


# ═══════════════════════════════════════════════════════════
# BankTransaction Commands
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankTransaction(Command):
    data: Optional[BankTransactionCreate] = None


@register(CreateBankTransaction)
class CreateBankTransactionHandler(CommandHandler):
    # BankTransaction 字段实际由 BankEngine.record_transaction 写入，
    # 已在 engine_bank.py 声明 @writes；Handler 仅做编排，不再重复声明。
    def handle(self, cmd: CreateBankTransaction, db: Any) -> Any:
        data = cmd.data
        transaction = BankEngine(db, cmd.account_id).record_transaction(
            bank_account_id=data.bank_account_id,
            transaction_type=data.transaction_type,
            amount=data.amount,
            transaction_date=data.transaction_date,
            description=data.description,
            reference_no=data.reference_no,
            # 手动银行流水（无关联单据、无对方科目）按经营收付口径派生（#216）；
            # 投资/筹资类现金流应经关联单据路径（固定资产购置、借款）录入
            business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
        )

        log_op(db, cmd.account_id, "create", "bank_transaction", transaction.id,
               f"录入银行流水: {data.transaction_type} {transaction.amount_l1}", operator=cmd.operator)

        db.refresh(transaction)
        return BankTransactionOut.model_validate(transaction)


# ═══════════════════════════════════════════════════════════
# Bank Entry Commands（利息收入 / 手续费）
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankEntry(Command):
    entry_type: str = ""           # "interest_income" | "bank_fee"
    amount: float = 0.0
    transaction_date: str = ""     # YYYY-MM-DD
    description: str = ""
    bank_account_id: Optional[int] = None  # None 时使用首个银行账户（兼容 BR-9）


@register(CreateBankEntry)
class CreateBankEntryHandler(CommandHandler):
    # BankTransaction 由 BankEngine.record_transaction 写入；
    # AccountMove 由 post_bank_fee_journal / post_journal 写入；Handler 仅编排。
    def handle(self, cmd: CreateBankEntry, db: Any) -> Any:
        import models as _models

        if cmd.entry_type not in ("interest_income", "bank_fee"):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"无效 entry_type: {cmd.entry_type}，仅支持 interest_income / bank_fee"}
            )

        amt = _d(cmd.amount)
        direction = "in" if cmd.entry_type == "interest_income" else "out"

        if cmd.bank_account_id is None:
            ba = db.query(_models.BankAccount).filter(
                _models.BankAccount.account_id == cmd.account_id,
            ).first()
            if not ba:
                raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                    message=NO_BANK_ACCOUNT_MSG)
            bank_account_id = ba.id
        else:
            bank_account_id = cmd.bank_account_id

        tx = BankEngine(db, cmd.account_id).record_transaction(
            bank_account_id=bank_account_id,
            transaction_type="inflow" if direction == "in" else "outflow",
            amount=amt,
            transaction_date=datetime.strptime(cmd.transaction_date, "%Y-%m-%d"),
            description=cmd.description or cmd.entry_type,
            business_kind=FlowBusinessKind.BANK_FEE_INTEREST,
        )

        post_bank_fee_journal(
            db, cmd.account_id, amt, direction, cmd.transaction_date,
            EntityType.BANK_ENTRY.value, tx.id,
        )

        entry_label = "利息收入" if cmd.entry_type == "interest_income" else "手续费"
        log_op(db, cmd.account_id, "create", EntityType.BANK_ENTRY.value, tx.id,
               f"{entry_label}: {cmd.amount}", operator=cmd.operator)

        changes = {"cash": {"amount": f"+{cmd.amount}" if direction == "in" else f"-{cmd.amount}"}}

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.BANK_ENTRY,
            entity_id=tx.id,
            summary=f"{entry_label}录入成功，金额 {cmd.amount}",
            ai_hint=f"{entry_label}已录入，银行存款余额已更新。",
            changes=changes,data={}, success=True).to_dict()
