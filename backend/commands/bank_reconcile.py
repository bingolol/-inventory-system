"""银行对账 Command — 导入对账单、执行对账、强制匹配、生成凭证、确认"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from .base import Command, CommandHandler, register
from crud.base import log_op
from engine_bank_reconcile import BankReconcileEngine
from errors import BusinessError, ErrorCode, NO_BANK_ACCOUNT_MSG
from lineage import reads, writes
from models_bank import BankReconciliation, BankStatement, BankStatementLine


@dataclass
class ImportBankStatement(Command):
    period_start: str = ""      # YYYY-MM-DD
    period_end: str = ""        # YYYY-MM-DD
    opening_balance: float = 0
    closing_balance: float = 0
    lines: List[dict] = None    # [{transaction_date, amount, description}]


@register(ImportBankStatement)
class ImportBankStatementHandler(CommandHandler):
    # 对账单期初/期末余额与逐行发生额、交易日期在此录入：银行对账单原文数字，
    # 是调节表起点与勾对计算的输入真相源。
    @writes(BankStatement.opening_balance_l1)
    @writes(BankStatement.closing_balance_l1)
    @writes(BankStatementLine.amount_l1)
    @writes(BankStatementLine.transaction_date_l1)
    def handle(self, cmd: ImportBankStatement, db: Any):
        import models, models_bank
        from datetime import datetime

        ba = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == cmd.account_id,
        ).first()
        if not ba:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                message=NO_BANK_ACCOUNT_MSG)

        stmt = models_bank.BankStatement(
            bank_account_id=ba.id, account_id=cmd.account_id,
            period_start=datetime.strptime(cmd.period_start, "%Y-%m-%d").date(),
            period_end=datetime.strptime(cmd.period_end, "%Y-%m-%d").date(),
            opening_balance_l1=cmd.opening_balance, closing_balance_l1=cmd.closing_balance,
        )
        db.add(stmt); db.flush()

        for line in cmd.lines or []:
            # 交易日期缺失/格式坏是调用方可修正的输入错误：422 + 可读字段名，
            # 不以 KeyError/ValueError 裸抛成 500
            raw_date = str(line.get("transaction_date") or "").strip()
            if not raw_date:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "对账单行缺少交易日期 transaction_date（YYYY-MM-DD），"
                                     "请按银行对账单原文逐行补齐后重新导入",},
                )
            try:
                transaction_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"对账单行交易日期 transaction_date「{raw_date}」不是 YYYY-MM-DD 格式，"
                                     "请按银行对账单原文核对后重新导入",},
                )
            # 金额缺失按 0 入账会把「没对上账」伪装成「平账」：0 是金额值不是空值
            # （AP-7.3），缺金额与缺交易日期同款 422 显式拒绝；0 本身是合法金额
            raw_amount = line.get("amount")
            if raw_amount is None or (isinstance(raw_amount, str) and not raw_amount.strip()):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "对账单行缺少金额 amount，请按银行对账单原文逐行补齐后重新导入",},
                )
            try:
                amount = Decimal(str(raw_amount))
            except (InvalidOperation, ValueError, TypeError):
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"对账单行金额 amount「{raw_amount}」不是有效金额，"
                                     "请按银行对账单原文核对后重新导入",},
                )
            db.add(models_bank.BankStatementLine(
                statement_id=stmt.id,
                transaction_date_l1=transaction_date,
                amount_l1=amount, description=line.get("description", ""),
            ))

        log_op(db, cmd.account_id, "import", "bank_statement", stmt.id,
             f"导入对账单 {cmd.period_start}~{cmd.period_end}", operator=cmd.operator)
        db.flush()
        return {"id": stmt.id, "status": "imported"}


@dataclass
class ReconcileBank(Command):
    period: str = ""            # YYYY-MM
    seed: List[dict] = None     # 期初未达种子


@register(ReconcileBank)
class ReconcileBankHandler(CommandHandler):
    # 回执要把引擎算好的三个 L4 展示值读出去：出口层（commands/ 的回执装配）允许
    # 这样声明，同一个列在引擎层读仍然按 TS02/AS-08 判错（作域分层见 lineage.SCOPES）
    @reads(BankReconciliation.statement_balance_l1)
    @reads(BankReconciliation.book_balance_l4)
    @reads(BankReconciliation.adjusted_book_l4)
    @reads(BankReconciliation.adjusted_statement_l4)
    def handle(self, cmd: ReconcileBank, db: Any):
        import models, models_bank

        ba = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == cmd.account_id,
        ).first()
        if not ba:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                message=NO_BANK_ACCOUNT_MSG)

        engine = BankReconcileEngine(db, cmd.account_id, ba.id, cmd.period)
        rec = engine.create_reconciliation(cmd.seed or [])
        engine.run_matching()

        log_op(db, cmd.account_id, "reconcile", "bank_reconciliation", rec.id,
             f"银行对账 {cmd.period}", operator=cmd.operator)
        db.flush()

        return {
            "id": rec.id,
            "period": rec.period,
            "book_balance": float(rec.book_balance_l4),
            "statement_balance": float(rec.statement_balance_l1),
            "adjusted_book": float(rec.adjusted_book_l4),
            "adjusted_statement": float(rec.adjusted_statement_l4),
            "balanced": rec.balanced,
            "status": rec.status,
        }


@dataclass
class ForceMatchBankReconciliation(Command):
    reconciliation_id: int = 0
    stmt_line_ids: List[int] = None
    bank_tx_ids: List[int] = None
    reason: str = ""


@register(ForceMatchBankReconciliation)
class ForceMatchBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ForceMatchBankReconciliation, db: Any):
        import models, models_bank

        rec = db.query(models_bank.BankReconciliation).filter(
            models_bank.BankReconciliation.id == cmd.reconciliation_id,
            models_bank.BankReconciliation.account_id == cmd.account_id,
        ).first()
        if not rec:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "调节表", "order_id": cmd.reconciliation_id})

        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period)
        engine.force_match(cmd.reconciliation_id, cmd.stmt_line_ids or [],
                           cmd.bank_tx_ids or [], cmd.reason)
        log_op(db, cmd.account_id, "force_match", "bank_reconciliation", cmd.reconciliation_id,
             f"强制匹配: {cmd.reason}", operator=cmd.operator)
        db.flush()
        return {"status": "matched"}


@dataclass
class ConfirmBankReconciliation(Command):
    reconciliation_id: int = 0


@register(ConfirmBankReconciliation)
class ConfirmBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ConfirmBankReconciliation, db: Any):
        import models, models_bank

        rec = db.query(models_bank.BankReconciliation).filter(
            models_bank.BankReconciliation.id == cmd.reconciliation_id,
            models_bank.BankReconciliation.account_id == cmd.account_id,
        ).first()
        if not rec:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "调节表", "order_id": cmd.reconciliation_id})

        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period)
        engine.confirm(cmd.reconciliation_id, cmd.operator)

        log_op(db, cmd.account_id, "confirm", "bank_reconciliation", cmd.reconciliation_id,
             f"确认调节表 {rec.period}", operator=cmd.operator)
        db.flush()
        return {"status": rec.status}


@dataclass
class GenerateReconciliationEntry(Command):
    reconciliation_id: int = 0


@register(GenerateReconciliationEntry)
class GenerateReconciliationEntryHandler(CommandHandler):
    def handle(self, cmd: GenerateReconciliationEntry, db: Any):
        import models, models_bank

        rec = db.query(models_bank.BankReconciliation).filter(
            models_bank.BankReconciliation.id == cmd.reconciliation_id,
            models_bank.BankReconciliation.account_id == cmd.account_id,
        ).first()
        if not rec:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "调节表", "order_id": cmd.reconciliation_id})

        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period)
        result = engine.generate_entries(cmd.reconciliation_id)

        log_op(db, cmd.account_id, "generate_entry", "bank_reconciliation", cmd.reconciliation_id,
             f"生成手续费凭证 {len(result)}笔", operator=cmd.operator)
        db.flush()
        return {"generated": len(result)}
