"""银行对账 Command — 导入对账单、执行对账、强制匹配、生成凭证、确认"""

from utils.price import ROUND_HALF_UP
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import CommandContract, ValidationCheck, IdempotencyDecl, AuditRecord
from .impact_bank_statement import IMPORT_STATEMENT_IMPACT, RECONCILIATION_EVIDENCE_IMPACT, reconciliation_source
from .impact_bank_fee import FEE_PARENT_IMPACT, FEE_CHILD_IMPACT
from services.bank_fee_source import require_unposted_fee
from engine_bank_reconcile import BankReconcileEngine
from errors import BusinessError, ErrorCode, legal_values_text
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



def _statement_amount(value, label):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}不是有效金额"}) from exc
    if (not amount.is_finite() or abs(amount) > Decimal("999999999999.99")
            or amount != amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}必须是有效、精确到分的金额"})
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _statement_date(value, label):
    from datetime import datetime
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"对账单{label}应为 YYYY-MM-DD"}) from exc


def prepare_statement_import(cmd, db):
    """Actual statement originals and exact replay lookup; no DML."""
    import models
    ba = db.query(models.BankAccount).filter_by(
        id=cmd.bank_account_id, account_id=cmd.account_id).first()
    if not ba:
        raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                            data={"bank_account_id": cmd.bank_account_id})
    period_start = _statement_date(cmd.period_start, "期间起点")
    period_end = _statement_date(cmd.period_end, "期间终点")
    if period_start > period_end:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "对账单期间起点不得晚于终点"})
    opening = _statement_amount(cmd.opening_balance, "期初余额")
    closing = _statement_amount(cmd.closing_balance, "期末余额")
    if opening is None and closing is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "opening_balance/closing_balance",
                                  "field_label": "对账单期初余额或期末余额（至少给出银行原文的一端）"})
    if cmd.basis_source_type not in EVIDENCE_SOURCE_TYPE_LABELS:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"余额依据录入方式不合法；合法值：{legal_values_text(EVIDENCE_SOURCE_TYPE_LABELS.values())}"})
    basis_detail = (cmd.basis_source_detail or "").strip()
    if not basis_detail:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "basis_source_detail",
                                  "field_label": "余额依据正文（原件路径与指纹、观察时点）"})
    if not isinstance(cmd.basis_confirmed, bool):
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "basis_confirmed",
                                  "field_label": "余额依据是否已人工核对确认"})

    facts = []
    for line in cmd.lines or []:
        raw_date = str(line.get("transaction_date") or "").strip()
        day = _statement_date(raw_date, "行交易日期 transaction_date")
        if not period_start <= day <= period_end:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "对账单行交易日期超出所报对账单起止期间"})
        raw_amount = line.get("amount")
        if raw_amount is None or (isinstance(raw_amount, str) and not raw_amount.strip()):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "对账单行缺少金额 amount，请按银行原文补齐"})
        facts.append((day, _statement_amount(raw_amount, "行金额"), line.get("description", "")))

    # 只复用同银行、同元数据、同逐行原文的同一次证据。冲突或不同来源
    # 保留独立原件，不能按相同金额/月份随意覆盖或认领。
    old = db.query(BankStatement).filter_by(
        bank_account_id=ba.id, account_id=cmd.account_id,
        period_start=period_start, period_end=period_end,
        opening_balance_l1=opening, closing_balance_l1=closing,
        basis_source_type=cmd.basis_source_type, basis_source_detail=basis_detail,
        basis_confirmed=cmd.basis_confirmed,
    ).order_by(BankStatement.id).all()
    exact = []
    for row in old:
        lines = db.query(BankStatementLine).filter_by(statement_id=row.id).order_by(BankStatementLine.id).all()
        if [(l.transaction_date_l1, l.amount_l1, l.description or "") for l in lines] == facts:
            exact.append(row)
    if len(exact) > 1:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": "已有多份同事实的历史银行原件，请核对原件ID，不能盲选或重复导入"})
    return ba, period_start, period_end, opening, closing, basis_detail, facts, exact[0] if exact else None


def _statement_audit(cmd, db, result):
    ba, period_start, period_end, opening, closing, _basis, _facts, stmt = prepare_statement_import(cmd, db)
    if stmt is None or stmt.id != result["id"]:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "原件审计回读不一致"})
    return (AuditRecord("import", "bank_statement", stmt.id,
               f"导入银行原件 #{stmt.id}：银行 #{ba.id} {ba.bank_name} {period_start}~{period_end}"
               f"；期初 {opening if opening is not None else '未给'}／期末 {closing if closing is not None else '未给'}"
               f"；已核对确认 {'是' if cmd.basis_confirmed else '否'}",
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

@reads(BankReconciliation.book_balance_l4)
def assert_reconciliation_source_current(db, rec):
    """Real bank original and current posted book side; no action on stale/unknown scope."""
    from services.bank_statement_source import require_reconciliation_statement
    from services.bank_book_balance import require_bank_book_balance
    from utils.period import period_bounds

    from engine_bank_reconcile import active_reconciliations
    active=active_reconciliations(db,rec.account_id,rec.bank_account_id,rec.period)
    if rec.superseded_by_id or len(active)!=1 or active[0].id!=rec.id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史调节表只读；请使用当前更正版本","reason_code":"reconciliation_superseded"})
    statement = require_reconciliation_statement(db, rec)
    _start, cutoff = period_bounds(rec.period)
    current = require_bank_book_balance(db, rec.account_id, rec.bank_account_id, cutoff)
    from services.reconciliation_inputs import current_inputs
    if rec.book_balance_l4 != current or not current_inputs(db, rec):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "原调节表登记后实际账载来源已经变化；核对并正式更正，不在旧表重复生成或确认",
            "reason_code": "bank_book_source_changed",
        })
    return statement


@dataclass
class ReconcileBank(Command):
    business_date_field = NO_BUSINESS_DATE  # 原件匹配和调节证据，不新增银行/总账业务
    period: str = ""
    bank_account_id: Optional[int] = None
    statement_id: Optional[int] = None
    seed: List[dict] = None
    replaces_id: Optional[int] = None
    correction_reason: Optional[str] = None
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", lambda cmd,db: reconciliation_source(cmd,db)),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



@register(ReconcileBank)
class ReconcileBankHandler(CommandHandler):
    @reads(BankReconciliation.statement_balance_l1)
    @reads(BankReconciliation.book_balance_l4)
    @reads(BankReconciliation.adjusted_book_l4)
    @reads(BankReconciliation.adjusted_statement_l4)
    def handle(self, cmd: ReconcileBank, db: Any):
        from services.bank_statement_source import resolve_bank_scope, require_statement
        from uow import begin_immediate
        from utils.period import period_bounds

        begin_immediate(db)
        try:
            period_bounds(cmd.period)
        except ValueError as exc:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "对账期间不是有效月份"}) from exc
        ba = resolve_bank_scope(db, cmd.account_id, cmd.bank_account_id)
        if ba is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field": "bank_account_id", "field_label": "当前账本明确银行账户（多户不得默认）"})
        statement = require_statement(db, cmd.account_id, ba.id, cmd.period, cmd.statement_id)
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
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", lambda cmd,db: reconciliation_source(cmd,db)),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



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

        assert_reconciliation_source_current(db, rec)
        engine = BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period, rec.statement_id)
        changed = engine.force_match(cmd.reconciliation_id, cmd.stmt_line_ids or [],
                                     cmd.bank_tx_ids or [], cmd.reason)
        db.flush()
        return {"status": "matched", "idempotent_replay": not changed}


@dataclass
class ConfirmBankReconciliation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    reconciliation_id: int = 0
    contract = CommandContract(validation=(ValidationCheck("actual_reconciliation_source", lambda cmd,db: reconciliation_source(cmd,db)),),
        audit=lambda cmd,db,result: _reconciliation_audit(cmd,db,result), impact=RECONCILIATION_EVIDENCE_IMPACT)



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

        assert_reconciliation_source_current(db, rec)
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

def fee_confirmation_facts(cmd, db):
    from services.accounting_periods import is_period_closed
    rec=db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id,account_id=cmd.account_id).one_or_none()
    item=db.get(ReconciliationItem,cmd.item_id)
    if not rec or not item or item.reconciliation_id!=rec.id or item.source_ids!=[cmd.statement_line_id]:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"须指定本调节表唯一原银行流水行和调节项"})
    stmt=assert_reconciliation_source_current(db,rec)
    line=db.get(BankStatementLine,cmd.statement_line_id)
    basis=(cmd.basis or "").strip()
    direction="out" if line and line.amount_l1<0 else "in"
    kind="bank_fee" if direction=="out" else "interest_income"
    if (not line or line.statement_id!=stmt.id or not line.transaction_date_l1
            or not stmt.period_start<=line.transaction_date_l1<=stmt.period_end or not line.amount_l1
            or item.amount_l2!=abs(line.amount_l1) or item.direction!=direction
            or item.item_type!=("bank_paid_not_book" if direction=="out" else "bank_received_not_book")
            or cmd.fee_kind!=kind or not basis or not (cmd.operator or "").strip()
            or basis.casefold()==(line.description or "").strip().casefold()
            or basis.casefold() in {"手续费","管理费","利息","结息","fee","interest","service charge","bank fee"}):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"逐行确认需银行原件事实、金额方向、明确银行手续费或利息性质及依据"})
    if item.fee_kind:
        if (item.fee_kind,item.fee_basis,item.fee_confirmed_by)==(kind,basis,cmd.operator):
            return rec,item,line,True
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"本原件已明确确认，不能改写原确认事实"})
    if rec.status=="confirmed" or item.resolved or item.generated_move_id or line.matched_tx_ids:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"已确认、已登记或已匹配的原行不可重新分类"})
    if is_period_closed(db,cmd.account_id,line.transaction_date_l1):
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={"period":rec.period,"action":"明确银行手续费或利息性质"})
    return rec,item,line,False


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


def _fee_parent_sources(cmd,db):
    from services.bank_fee_source import fee_receipt, require_unposted_fee
    rec=db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id,account_id=cmd.account_id).first()
    if rec is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,data={"order_type":"调节表","order_id":cmd.reconciliation_id})
    from services.bank_statement_source import require_reconciliation_statement
    require_reconciliation_statement(db,rec)
    pending=[]; existing=[]
    for item in db.query(ReconciliationItem).filter_by(reconciliation_id=rec.id,action="generate_entry").filter(ReconciliationItem.fee_kind.is_not(None)).order_by(ReconciliationItem.id):
        if item.resolved and not item.generated_move_id:continue
        receipt=fee_receipt(db,cmd.account_id,item.id)
        if receipt:
            existing.append({"item_id":item.id,"voucher_id":receipt[3].id,"bank_transaction_id":receipt[4].id})
        else:
            pending.append(item)
    if rec.superseded_by_id and (pending or not existing):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史调节表只读；不得生成凭证"})
    if pending:
        assert_reconciliation_source_current(db,rec)
        for item in pending: require_unposted_fee(db,cmd.account_id,item.id)
    return rec,pending,existing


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
    contract = CommandContract(validation=(ValidationCheck("owned_original_fee_sources", _fee_parent_sources),),
        audit=_fee_batch_audit, impact=FEE_PARENT_IMPACT)


@register(GenerateReconciliationEntry)
class GenerateReconciliationEntryHandler(CommandHandler):
    def handle(self,cmd,db):
        from .base import dispatch
        from datetime import datetime
        rec,pending,existing=_fee_parent_sources(cmd,db)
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
