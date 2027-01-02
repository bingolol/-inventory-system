"""银行对账 Command — 导入对账单、执行对账、强制匹配、生成凭证、确认"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, List, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import CommandContract, ValidationCheck, IdempotencyDecl, AuditRecord
from .impact_bank_statement import IMPORT_STATEMENT_IMPACT, RECONCILIATION_EVIDENCE_IMPACT
from .impact_bank_fee import FEE_PARENT_IMPACT, FEE_CHILD_IMPACT
from services.bank_fee_source import require_unposted_fee
from commands.bank_reconciliation_observations import fee_confirmation_facts, fee_parent_sources
from services.bank_statement_source import prepare_statement_import
from services.bank_reconciliation_source import resolve_new_reconciliation_source
from commands.bank_reconciliation_observations import (assert_reconciliation_source_current,
    prepare_reconciliation_creation, require_current_reconciliation, prepare_existing_reconciliation)
from engine_bank_reconcile import BankReconcileEngine
from enums import EVIDENCE_SOURCE_TYPE_LABELS
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from models_bank import BankReconciliation, BankStatement, BankStatementLine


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
    contract = CommandContract(
        validation=(ValidationCheck("actual_bank_original", lambda cmd,db: prepare_statement_import(cmd,db)),),
        audit=lambda cmd,db,result: _statement_audit(cmd,db,result),
        idempotency=IdempotencyDecl(lambda cmd,db: prepare_statement_import(cmd,db)[1:7], "同账户、真实原件元数据和逐行原文完全一致"),
        impact=IMPORT_STATEMENT_IMPACT,
    )

    def replay_if_already_applied(self, db):
        bank, *_facts, prior = prepare_statement_import(self,db)
        if prior:
            return {"id": prior.id, "bank_account_id": bank.id, "status": "imported", "idempotent_replay": True}
        return None


def _statement_audit(cmd, db, result):
    ba, period_start, period_end, opening, closing, _basis, _facts, stmt = prepare_statement_import(cmd, db)
    if stmt is None or stmt.id != result["id"]:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "原件审计回读不一致"})
    return (AuditRecord("import", "bank_statement", stmt.id,
               f"导入银行原件 #{stmt.id}：银行 #{ba.id} {ba.bank_name} {period_start}~{period_end}"
               f"；期初 {opening if opening is not None else '未给'}／期末 {closing if closing is not None else '未给'}"
               f"；依据 {EVIDENCE_SOURCE_TYPE_LABELS[stmt.basis_source_type]}：{stmt.basis_source_detail}"
               f"；已核对确认 {'是' if stmt.basis_confirmed else '否'}",
               business_source={"statement_id": stmt.id, "bank_account_id": ba.id}),)

@register(ImportBankStatement)
class ImportBankStatementHandler(CommandHandler):
    @writes(BankStatement.opening_balance_l1)
    @writes(BankStatement.closing_balance_l1)
    @writes(BankStatementLine.amount_l1)
    @writes(BankStatementLine.transaction_date_l1)
    def handle(self, cmd: ImportBankStatement, db: Any):
        from uow import begin_immediate

        begin_immediate(db)
        ba, period_start, period_end, opening, closing, basis_detail, facts, exact = prepare_statement_import(cmd, db)
        if exact is not None:
            return {"id": exact.id, "bank_account_id": ba.id, "status": "imported", "idempotent_replay": True}

        stmt = BankStatement(
            bank_account_id=ba.id, account_id=cmd.account_id,
            period_start=period_start, period_end=period_end,
            opening_balance_l1=opening, closing_balance_l1=closing,
            basis_source_type=cmd.basis_source_type, basis_source_detail=basis_detail,
            basis_confirmed=cmd.basis_confirmed, operator=cmd.operator,
        )
        db.add(stmt)
        db.flush()
        for day, amount, description in facts:
            db.add(BankStatementLine(statement_id=stmt.id, transaction_date_l1=day,
                                     amount_l1=amount, description=description))
        db.flush()
        return {"id": stmt.id, "bank_account_id": ba.id, "status": "imported", "idempotent_replay": False}



@dataclass
class ReconcileBank(Command):
    business_date_field = NO_BUSINESS_DATE  # 原件匹配和调节证据，不新增银行/总账业务
    period: str = ""
    bank_account_id: Optional[int] = None
    statement_id: Optional[int] = None
    seed: List[dict] = None
    replaces_id: Optional[int] = None
    correction_reason: Optional[str] = None
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", prepare_reconciliation_creation),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



@register(ReconcileBank)
class ReconcileBankHandler(CommandHandler):
    @reads(BankReconciliation.statement_balance_l1)
    @reads(BankReconciliation.book_balance_l4)
    @reads(BankReconciliation.adjusted_book_l4)
    @reads(BankReconciliation.adjusted_statement_l4)
    def handle(self, cmd: ReconcileBank, db: Any):
        from uow import begin_immediate

        begin_immediate(db)
        ba, statement = resolve_new_reconciliation_source(cmd, db)
        engine = BankReconcileEngine(db, cmd.account_id, ba.id, cmd.period, statement.id)
        rec = engine.create_reconciliation(cmd.seed or [], cmd.replaces_id, cmd.correction_reason, cmd.operator)
        replay = not engine.created_new_reconciliation
        if replay:
            assert_reconciliation_source_current(db, rec)
        else:
            engine.run_matching()
            db.flush()
        return {
            "id": rec.id, "period": rec.period, "bank_account_id": ba.id,
            "statement_id": statement.id, "book_balance_scope": "bank_account", "supersedes_id": rec.supersedes_id,
            "book_balance": float(rec.book_balance_l4),
            "statement_balance": float(rec.statement_balance_l1),
            "adjusted_book": float(rec.adjusted_book_l4),
            "adjusted_statement": float(rec.adjusted_statement_l4),
            "balanced": rec.balanced, "status": rec.status, "idempotent_replay": replay,
        }

@dataclass
class ForceMatchBankReconciliation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    reconciliation_id: int = 0
    stmt_line_ids: List[int] = None
    bank_tx_ids: List[int] = None
    reason: str = ""
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", prepare_existing_reconciliation),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



@register(ForceMatchBankReconciliation)
class ForceMatchBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ForceMatchBankReconciliation, db: Any):
        rec, _statement = require_current_reconciliation(cmd, db)
        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period, rec.statement_id)
        changed = engine.force_match(cmd.reconciliation_id, cmd.stmt_line_ids or [],
                                     cmd.bank_tx_ids or [], cmd.reason)
        db.flush()
        return {"status": "matched", "idempotent_replay": not changed}


@dataclass
class ConfirmBankReconciliation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    reconciliation_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", prepare_existing_reconciliation),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



@register(ConfirmBankReconciliation)
class ConfirmBankReconciliationHandler(CommandHandler):
    def handle(self, cmd: ConfirmBankReconciliation, db: Any):
        rec, _statement = require_current_reconciliation(cmd, db)
        if rec.status == "confirmed":
            return {"status": rec.status, "idempotent_replay": True}
        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period, rec.statement_id)
        engine.confirm(cmd.reconciliation_id, cmd.operator)

        db.flush()
        return {"status": rec.status}


def _reconciliation_audit(cmd, db, result):
    if result.get("idempotent_replay"):
        return ()
    rec = db.get(BankReconciliation, result["id"] if type(cmd) is ReconcileBank else cmd.reconciliation_id)
    if type(cmd) is ReconcileBank:
        operation="revise" if cmd.replaces_id else "reconcile"
        return (AuditRecord(operation, "bank_reconciliation", rec.id, f"银行 #{rec.bank_account_id} 对账 {rec.period} 原件 #{rec.statement_id}；更正前版本 {cmd.replaces_id or '-'}，原因 {cmd.correction_reason or '-'}",
            business_source={"bank_account_id":rec.bank_account_id,"statement_id":rec.statement_id,"supersedes_id":cmd.replaces_id}),)
    if type(cmd) is ForceMatchBankReconciliation:
        return (AuditRecord("force_match","bank_reconciliation",rec.id,f"强制匹配: {cmd.reason}",
            business_source={"statement_id":rec.statement_id,"bank_account_id":rec.bank_account_id,"stmt_line_ids":cmd.stmt_line_ids,"bank_tx_ids":cmd.bank_tx_ids}),)
    return (AuditRecord("confirm","bank_reconciliation",rec.id,f"确认调节表 {rec.period}"),)



def _fee_confirmation_audit(cmd,db,result):
    if result["idempotent_replay"]:return ()
    return (AuditRecord("confirm_fee_kind","bank_reconciliation",cmd.reconciliation_id,
        f"人工核实原件流水 #{cmd.statement_line_id} 性质为 {cmd.fee_kind}",
        business_source={"item_id":cmd.item_id,"statement_line_id":cmd.statement_line_id,"fee_kind":cmd.fee_kind,"basis":cmd.basis.strip()}),)


from .impact_bank_statement import CONFIRM_FEE_KIND_IMPACT

@dataclass
class ConfirmReconciliationFee(Command):
    business_date_field = NO_BUSINESS_DATE
    reconciliation_id:int=0
    item_id:int=0
    statement_line_id:int=0
    fee_kind:str=""
    basis:str=""
    contract=CommandContract(validation=(ValidationCheck("confirm_original_fee_kind",fee_confirmation_facts),),
        audit=_fee_confirmation_audit,impact=CONFIRM_FEE_KIND_IMPACT)

@register(ConfirmReconciliationFee)
class ConfirmReconciliationFeeHandler(CommandHandler):
    def handle(self,cmd,db):
        rec,item,line,replay=fee_confirmation_facts(cmd,db)
        if not replay:
            item.fee_kind=cmd.fee_kind;item.fee_basis=cmd.basis.strip();item.fee_confirmed_by=cmd.operator
            item.action="generate_entry"
            db.flush()
        return {"id":rec.id,"item_id":item.id,"statement_line_id":line.id,"fee_kind":item.fee_kind,"idempotent_replay":replay}


def _fee_actual_dates(cmd,db):
    from services.bank_fee_source import actual_fee_source
    return actual_fee_source(db,cmd.account_id,cmd.item_id)[3]


def _fee_batch_audit(cmd,db,result):
    if not result["generated"]:return ()
    return (AuditRecord("generate_entry","bank_reconciliation",cmd.reconciliation_id,
            f"按真实银行原件生成手续费/利息凭证及资金流水 {result['generated']} 笔"),)


def _fee_child_audit(cmd,db,result):
    from services.bank_fee_source import KIND
    return (AuditRecord("create",KIND,cmd.item_id,"按唯一明确银行原件登记手续费/利息",
            business_source={"item_id":cmd.item_id,"voucher_id":result["voucher_id"],"bank_transaction_id":result["bank_transaction_id"]}),)



@dataclass
class GenerateReconciliationEntry(Command):
    business_date_field = NO_BUSINESS_DATE # 每个真实原件子命令检查各自实际发生日；父不直接过账
    reconciliation_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("owned_original_fee_sources", fee_parent_sources),),
        audit=_fee_batch_audit, impact=FEE_PARENT_IMPACT)


@register(GenerateReconciliationEntry)
class GenerateReconciliationEntryHandler(CommandHandler):
    def handle(self,cmd,db):
        from .base import dispatch
        from datetime import datetime
        rec,pending,existing=fee_parent_sources(cmd,db)
        generated=[]
        for item in pending:
            generated.append(dispatch(PostReconciliationFee(account_id=cmd.account_id,operator=cmd.operator,item_id=item.id),db))
        if generated:
            engine=BankReconcileEngine(db,cmd.account_id,rec.bank_account_id,rec.period,rec.statement_id)
            from services.reconciliation_inputs import book_rows, freeze_inputs, original_seed
            # Finish all source reads before updating the single reconciliation row.
            inputs = freeze_inputs(original_seed(rec), book_rows(db, rec.account_id, rec.bank_account_id, rec.period))
            balance = engine._read_book_balance(datetime.combine(engine.period_end, datetime.max.time()))
            engine._recalc_balances(rec)
            rec.book_balance_l4 = balance
            rec.seed_payload = inputs
            rec.status="balanced" if rec.balanced else "matching"
            db.flush()
        return {"generated":len(generated),"entries":existing+generated}


@dataclass
class PostReconciliationFee(Command):
    business_date_field = _fee_actual_dates
    period_closed_action = "按真实原件登记手续费/利息"
    item_id:int=0
    contract=CommandContract(validation=(ValidationCheck("unique_actual_bank_fee_original",lambda cmd,db: require_unposted_fee(db,cmd.account_id,cmd.item_id)),),
        audit=_fee_child_audit,impact=FEE_CHILD_IMPACT)


@register(PostReconciliationFee)
class PostReconciliationFeeHandler(CommandHandler):
    def handle(self,cmd,db):
        from datetime import datetime
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        from services.bank_fee_source import require_unposted_fee,KIND
        from engine_bank import BankEngine
        from enums import FlowBusinessKind
        from finance_integration import post_bank_fee_journal
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame is None or type(frame.cmd) is not PostReconciliationFee or frame.parent is None or type(frame.parent.cmd) is not GenerateReconciliationEntry:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"手续费只能经正式调节表原件父命令执行"})
        item,rec,line,day,amount,direction=require_unposted_fee(db,cmd.account_id,cmd.item_id)
        tx=BankEngine(db,cmd.account_id).record_transaction(rec.bank_account_id,"outflow" if direction=="out" else "inflow",amount,
            datetime.combine(day,datetime.min.time()),description=line.description or "银行原件手续费/利息",business_kind=FlowBusinessKind.BANK_FEE_INTEREST,
            source_type=KIND,source_id=item.id)
        voucher=post_bank_fee_journal(db,cmd.account_id,amount,direction,day.isoformat(),KIND,item.id)
        if voucher is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"未生成实际手续费凭证"})
        item.resolved=True;item.generated_move_id=voucher.id;line.matched_tx_ids=[tx.id]
        db.flush()
        return {"item_id":item.id,"voucher_id":voucher.id,"bank_transaction_id":tx.id}
