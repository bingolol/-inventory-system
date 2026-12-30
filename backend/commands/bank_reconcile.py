"""银行对账 Command — 导入对账单、执行对账、强制匹配、生成凭证、确认"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
from engine_bank_reconcile import BankReconcileEngine
from errors import BusinessError, ErrorCode, NO_BANK_ACCOUNT_MSG, legal_values_text
from enums import EVIDENCE_SOURCE_TYPE_LABELS
from lineage import reads, writes
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem


@dataclass
class ImportBankStatement(Command):
    business_date_field = NO_BUSINESS_DATE  # 对账单原件证据录入，不改银行账载余额或总账
    bank_account_id: int = 0    # 必填：余额依据只归属显式指定的那个银行账户
    period_start: str = ""      # YYYY-MM-DD
    period_end: str = ""        # YYYY-MM-DD
    opening_balance: Optional[Decimal] = None   # 银行给的期初数；没给就空着，不是 0
    closing_balance: Optional[Decimal] = None   # 银行给的期末数；没给就空着，不是 0
    basis_source_type: str = ""     # 录入方式，取值见 enums.EvidenceSourceType
    basis_source_detail: str = ""   # 依据正文：原件路径与指纹、观察时点、勾稽说明
    basis_confirmed: Optional[bool] = None   # 必须显式声明是否已核对，不给默认
    lines: List[dict] = None    # [{transaction_date, amount, description}]


@register(ImportBankStatement)
class ImportBankStatementHandler(CommandHandler):
    # 对账单期初/期末余额与逐行发生额、交易日期在此录入：银行对账单原文数字，
    # 是调节表起点与勾对计算的输入真相源，也是读侧逐笔余额计算的锚点。
    @writes(BankStatement.opening_balance_l1)
    @writes(BankStatement.closing_balance_l1)
    @writes(BankStatementLine.amount_l1)
    @writes(BankStatementLine.transaction_date_l1)
    def handle(self, cmd: ImportBankStatement, db: Any):
        import models, models_bank
        from datetime import datetime

        ba = db.query(models.BankAccount).filter(
            models.BankAccount.id == cmd.bank_account_id,
            models.BankAccount.account_id == cmd.account_id,
        ).first()
        if not ba:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": cmd.bank_account_id})

        period_start = datetime.strptime(cmd.period_start, "%Y-%m-%d").date()
        period_end = datetime.strptime(cmd.period_end, "%Y-%m-%d").date()
        if period_start > period_end:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"对账单期间起点 {period_start} 晚于终点 {period_end}，"
                                 "期初/期末余额的生效边界无法确定"},
            )

        # 两端都空就是没有任何银行余额依据：这条记录不能当锚点，也不许拿 0 顶替
        if cmd.opening_balance is None and cmd.closing_balance is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "opening_balance/closing_balance",
                      "field_label": "对账单期初余额或期末余额（至少给出银行原文的一端）"},
            )
        if cmd.basis_source_type not in EVIDENCE_SOURCE_TYPE_LABELS:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"余额依据的录入方式不合法：{cmd.basis_source_type!r}，"
                                 f"合法值：{legal_values_text(EVIDENCE_SOURCE_TYPE_LABELS.values())}"},
            )
        basis_detail = (cmd.basis_source_detail or "").strip()
        if not basis_detail:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "basis_source_detail",
                      "field_label": "余额依据正文（原件路径与指纹、观察时点）"},
            )
        if cmd.basis_confirmed is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "basis_confirmed",
                      "field_label": "余额依据是否已人工核对确认"},
            )

        stmt = models_bank.BankStatement(
            bank_account_id=ba.id, account_id=cmd.account_id,
            period_start=period_start, period_end=period_end,
            opening_balance_l1=cmd.opening_balance, closing_balance_l1=cmd.closing_balance,
            basis_source_type=cmd.basis_source_type, basis_source_detail=basis_detail,
            basis_confirmed=cmd.basis_confirmed, operator=cmd.operator,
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
             f"导入对账单 {cmd.period_start}~{cmd.period_end}（银行账户 {ba.bank_name} {ba.account_number}）"
             f"；期初 {cmd.opening_balance if cmd.opening_balance is not None else '未给'}"
             f"／期末 {cmd.closing_balance if cmd.closing_balance is not None else '未给'}"
             f"；依据[{EVIDENCE_SOURCE_TYPE_LABELS[cmd.basis_source_type]}] {basis_detail}"
             f"；已核对确认 {'是' if cmd.basis_confirmed else '否'}",
             operator=cmd.operator)
        db.flush()
        return {"id": stmt.id, "bank_account_id": ba.id, "status": "imported"}


@dataclass
class ReconcileBank(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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
        import models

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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    reconciliation_id: int = 0
    stmt_line_ids: List[int] = None
    bank_tx_ids: List[int] = None
    reason: str = ""


@register(ForceMatchBankReconciliation)
class ForceMatchBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ForceMatchBankReconciliation, db: Any):
        import models_bank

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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    reconciliation_id: int = 0


@register(ConfirmBankReconciliation)
class ConfirmBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ConfirmBankReconciliation, db: Any):
        import models_bank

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


def _reconciliation_entry_date(cmd, db):
    rec = db.query(BankReconciliation).filter_by(
        id=cmd.reconciliation_id, account_id=cmd.account_id).first()
    if rec is None:
        return None
    pending = db.query(ReconciliationItem.id).filter_by(
        reconciliation_id=rec.id, resolved=False, action="generate_entry").first()
    # 同 generate_entries 真正过账的日期；无新增凭证则保留原有幂等行为。
    return rec.period + "-15" if pending is not None else None


@dataclass
class GenerateReconciliationEntry(Command):
    business_date_field = _reconciliation_entry_date
    period_closed_action = "生成银行调节凭证"
    reconciliation_id: int = 0


@register(GenerateReconciliationEntry)
class GenerateReconciliationEntryHandler(CommandHandler):
    def handle(self, cmd: GenerateReconciliationEntry, db: Any):
        import models_bank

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
