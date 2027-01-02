"""Canonical control commands for the one existing persistent attempt entity."""
from dataclasses import dataclass
from typing import Any

from commands.base import Command, CommandHandler, NO_BUSINESS_DATE, dispatch, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from services import business_attempts as attempts
from schemas.business_attempts import ATTEMPT_SCHEMAS
from models_facts import PendingNoInvoiceAttempt

def child_command_type(entry):
    """Application composition: select the real authorized child command."""
    from commands.orders import CreateNoInvoicePurchase, CreateNoInvoiceSale, ReturnOrder
    from commands.product_commands import AdjustInventory

    return {
        "sale": CreateNoInvoiceSale,
        "purchase": CreateNoInvoicePurchase,
        "sale_return": ReturnOrder,
        "purchase_return": ReturnOrder,
        "inventory_adjust": AdjustInventory,
    }[attempts.require_entry(entry)]


def child_command(row,scope,operator):
    data,_,_=attempts.stored_request(row)
    command=child_command_type(row.entry)
    schema=ATTEMPT_SCHEMAS[row.entry]
    account=scope.account_id
    if row.entry.endswith("_return"):
        order_id=data.pop("order_id")
        info=schema.model_validate(data)
        return command(account_id=account,operator=operator,order_type=row.entry.split("_")[0],
                       order_id=order_id,return_date=info.return_date,reason=info.reason,
                       items=[{"product_id":i.product_id,"quantity":i.quantity} for i in info.items],
                       idempotency_key=row.request_key,red_invoice_id=getattr(info,"red_invoice_id",None))
    if row.entry=="inventory_adjust":
        return command(account_id=account,operator=operator,**schema.model_validate(data).model_dump())
    return command(account_id=account,operator=operator,data=schema.model_validate(data))


TABLE="pending_no_invoice_attempts"


def _scope(db,cmd):
    return attempts.attempt_scope(db,cmd.account_id)


def _validate(cmd,db):
    attempts.require_entry(cmd.entry)


def _attempt_ref(row_or_key):
    return RowRef(TABLE,row_or_key.attempt_id if isinstance(row_or_key,PendingNoInvoiceAttempt) else row_or_key)


def _result(row,scope,db,*,replay=False,created=False):
    return {"created":created,"replay":replay,"attempt":attempts.describe_attempt(db,scope,row)}


def _same_prepared(db,cmd,scope):
    row=attempts.load_slot(db,scope,cmd.entry)
    if row is None:return None
    uncommitted_with_digest = row.result_order_id is None and row.request_fingerprint
    if uncommitted_with_digest or cmd.entry in ("sale", "purchase"):
        # 公共 POST 接受原始 dict，即使只回读已成功原次也不能把矛盾或
        # 不支持的购销输入当成合法请求。正常已成功回读仍不比较新旧摘要。
        _,expected,_=attempts.normalize_request(cmd.entry,cmd.payload,row.request_key)
        if uncommitted_with_digest and expected!=row.request_fingerprint:
            from errors import BusinessError,ErrorCode
            raise BusinessError(ErrorCode.DUPLICATE_ENTRY,data={
                "details":"当前已有真实未完成原次，变更事实不得覆盖或另录；请核对原次后明确放弃或继续",
                "attempt_id":row.attempt_id})
    return _result(row,scope,db,replay=True)


def _attrs(row,scope):
    return (("account_id",scope.account_id),("workspace_id",scope.workspace_id),
            ("ledger_uid",scope.ledger_uid),("user_id",int(scope.authenticated_user_id)),
            ("entry",row.entry),("request_key",row.request_key),
            ("membership_generation",row.membership_generation))


def _audit_permit(action):
    return WritePermit("attempt_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
                        relation_slots=("attempt",),expected_attrs=(("operation",action),),min_count=1,max_count=1)


def _audit(action,cmd,result):
    if result.get("replay"):
        return ()
    identity=result["attempt"]["attempt_id"] if result.get("attempt") else result["attempt_id"]
    return (AuditRecord(action,"account",cmd.account_id,"业务原次控制记录："+action,
                        business_source={"kind":"business_attempt_control","attempt_id":identity,"entry":cmd.entry}),)


def _audit_prepare(cmd,db,result):
    return _audit("prepare_business_attempt",cmd,result) if result.get("created") else ()


def _audit_execute(cmd,db,result):
    return _audit("execute_business_attempt",cmd,result)


def _audit_resolve(cmd,db,result):
    evidence=cmd.resolution_evidence
    disposition=("明确放弃经核实未入账原次" if cmd.disposition=="discard_not_recorded"
                 else "明确核对已登记原次")
    detail=(f"{disposition} {cmd.attempt_id}；业务日期 {evidence['business_date']}；"
            f"账套版本 {evidence['source_lifecycle_revision']}→{evidence['reviewed_lifecycle_revision']}；"
            "保留真实原单与凭证")
    return (AuditRecord("resolve_business_attempt","account",cmd.account_id,detail,
                        business_source={"kind":"business_attempt_control","attempt_id":cmd.attempt_id,
                                         "entry":cmd.entry,**evidence}),)


def _prepare_plan(cmd,db,scope):
    prior=_same_prepared(db,cmd,scope)
    if prior:
        ref=_attempt_ref(prior["attempt"]["attempt_id"])
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),frozenset({"attempt"}),
                          no_financial_effect_reason="已有真实原次只读回，不新建、不改财务",
                          proven_replay_refs=(("attempt",ref),))
    identity=attempts.prepare_identity(scope,cmd.entry,cmd.payload)
    cmd.prepared_identity=identity
    key,request_key,_,fingerprint,day=identity
    permit=WritePermit("prepare","pending_no_invoice_attempts",Operation.INSERT,WriteRole.EVIDENCE,
        row_refs=frozenset({_attempt_ref(key)}),result_slot="attempt",min_count=1,max_count=1,
        expected_attrs=(("account_id",scope.account_id),("workspace_id",scope.workspace_id),
            ("ledger_uid",scope.ledger_uid),("user_id",int(scope.authenticated_user_id)),
            ("entry",cmd.entry),("request_key",request_key),("request_fingerprint",fingerprint),
            ("restore_epoch",scope.restore_epoch),("instance_id",scope.instance_id),
            ("session_uid",scope.session_uid),("lifecycle_revision",scope.lifecycle_revision),
            ("membership_generation",scope.membership_generation),("business_date",day)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(permit,_audit_permit("prepare_business_attempt")),
        frozenset({"attempt"}),no_financial_effect_reason="只保存首次经确认业务草稿原次；不记购销/退货、库存、凭证或资金")


def _committed(cmd,db,scope):
    row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
    if row.result_order_id is None:return None
    attempts.verify_committed(db,scope,row)
    return _result(row,scope,db,replay=True)


def _require_writable_attempt(cmd,scope,row,*,resolving=False):
    state=attempts.source_scope(row,scope)
    if state=="unknown":
        raise attempts.invalid("历史原次缺恢复代或明确请求摘要；只读待核，不自动重录或销毁")
    if state in attempts.RESOLUTION_ONLY_SCOPES:
        if not resolving:
            if state=="lifecycle_changed":
                raise attempts.invalid("账套停启前原次的旧执行批准已失效，不能重试原次；请重新核对后处理控制记录")
            raise attempts.invalid("成员原授权已变化或缺少原授权证据，不能继续执行旧原次；仅可重新核对后处理控制记录")
        if not (cmd.reconfirm_original and cmd.review_fingerprint==attempts.review_fingerprint(row,scope)):
            raise attempts.invalid("账套生命周期或成员授权已变化或待核，请在本次授权下重新核对原次并明确确认本次处理")
    if state=="session_changed" and not (
            cmd.reconfirm_original and cmd.review_fingerprint==attempts.review_fingerprint(row,scope)):
        raise attempts.invalid("会话已变化，请重新核对完整原次与本次会话摘要并明确重新授权，再沿用原键")


def _execute_plan(cmd,db,scope):
    row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
    ref=_attempt_ref(row)
    if row.result_order_id is not None:
        attempts.verify_committed(db,scope,row)
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),frozenset({"attempt"}),
            no_financial_effect_reason="已经成功的原次，当前只读原成功回执",
            proven_replay_refs=(("attempt",ref),))
    _require_writable_attempt(cmd,scope,row)
    actual=attempts.stored_request(row)
    child=child_command_type(row.entry).__name__
    permit=WritePermit("finalize","pending_no_invoice_attempts",Operation.UPDATE,WriteRole.RECEIPT,
        row_refs=frozenset({ref}),fields=frozenset({"request_json","result_order_id","result_entity_id",
                                                   "result_fingerprint","session_uid"}),
        expected_attrs=_attrs(row,scope)+(("request_fingerprint",row.request_fingerprint),
                   ("restore_epoch",scope.restore_epoch),("lifecycle_revision",scope.lifecycle_revision),
                   ("session_uid",scope.session_uid)),min_count=1,max_count=1)
    child_sources=()
    if row.entry.endswith("_return"):
        table="sale_orders" if row.entry=="sale_return" else "purchase_orders"
        child_sources=((child,RowRef(table,actual[0]["order_id"])),)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({actual[2]}),
        (permit,_audit_permit("execute_business_attempt")),frozenset({"attempt"}),
        children=frozenset({child}),required_children=frozenset({child}),required_child_counts=((child,1),),required_child_sources=child_sources)


def _resolve_plan(cmd,db,scope):
    row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
    _require_writable_attempt(cmd,scope,row,resolving=True)
    if cmd.disposition=="acknowledge_recorded":
        if row.result_order_id is None:
            raise attempts.invalid("原次尚未成功，不得当作已记账确认")
        result=attempts.verify_committed(db,scope,row)
        if not result[2] or result[3]["current"]["posting_status"]=="needs_review":
            raise attempts.invalid("原次回执当前待核，不得清理该控制记录")
    elif cmd.disposition=="discard_not_recorded":
        attempts.require_unrecorded(db,scope,row)
    else:
        raise attempts.invalid("明确选择已核对的原次，或放弃确实未登记的原次")
    ref=_attempt_ref(row)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(
        WritePermit("resolve","pending_no_invoice_attempts",Operation.DELETE,WriteRole.EVIDENCE,
                   row_refs=frozenset({ref}),expected_attrs=_attrs(row,scope),min_count=1,max_count=1),
        _audit_permit("resolve_business_attempt"),
    ),frozenset({"attempt"}),no_financial_effect_reason="只清理原次控制记录，不删除任何真实业务或回执",
       absent_slots=frozenset({"attempt"}))


def _read_result(cmd,db,result,scope):
    if type(cmd).__name__=="ResolveBusinessAttempt":
        key=result["attempt_id"]
        absent=db.get(PendingNoInvoiceAttempt,key) is None
        return (ResultProof("attempt",_attempt_ref(key),scope,not absent,verified=absent),)
    key=result["attempt"]["attempt_id"]
    row=attempts.load_slot(db,scope,cmd.entry,key)
    current=attempts.describe_attempt(db,scope,row)
    exact=current==result["attempt"]
    if type(cmd).__name__=="ExecuteBusinessAttempt":
        exact=exact and row.result_order_id is not None
    return (ResultProof("attempt",_attempt_ref(row),scope,True,verified=exact),)


def _observe(db,records,scope):
    from models import OperationLog
    writes,failures=[],[]
    for rec in records:
        table,pk,operation=rec.get("table"),rec.get("row_id"),rec.get("operation")
        if table==TABLE and isinstance(pk,str) and operation in ("insert","update","delete"):
            before,after=rec.get("before",{}),rec.get("after",{})
            source=before if operation=="delete" else after
            key_values={"account_id":scope.account_id,"workspace_id":scope.workspace_id,
                        "ledger_uid":scope.ledger_uid,"user_id":int(scope.authenticated_user_id)}
            if any(source.get(k)!=v or (before and before.get(k)!=v) for k,v in key_values.items()):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,_attempt_ref(pk)));continue
            attrs=tuple((k,source.get(k)) for k in (*key_values,"entry","request_key","request_fingerprint",
                         "restore_epoch","instance_id","session_uid","lifecycle_revision","membership_generation","business_date"))
            writes.append(ObservedWrite(table,_attempt_ref(pk),Operation(operation),
                WriteRole.RECEIPT if operation=="update" else WriteRole.EVIDENCE,scope,
                changed_fields=rec["changed_fields"],attributes=attrs))
        elif table=="operation_logs" and operation=="insert" and type(pk) is int:
            log=db.get(OperationLog,pk)
            source=(log.business_source or {}) if log else {}
            key=source.get("attempt_id")
            if (log is None or log.account_id!=scope.account_id or log.entity_id!=scope.account_id
                    or log.entity_type!="account" or source.get("kind")!="business_attempt_control" or not isinstance(key,str)):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table));continue
            writes.append(ObservedWrite(table,RowRef(table,pk),Operation.INSERT,WriteRole.AUDIT,scope,
                changed_fields=rec["changed_fields"],related=frozenset({_attempt_ref(key)}),
                attributes=(("operation",log.operation),)))
        else:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table or "",detail="未声明原次控制写入"))
    return tuple(writes),tuple(failures)


def _prepare_prior(cmd,db,scope):
    return _same_prepared(db,cmd,scope) is not None


def _execute_prior(cmd,db,scope):
    return _committed(cmd,db,scope) is not None


PREPARE_IMPACT=ImpactDecl(_prepare_plan,_read_result,_observe,_prepare_prior)
EXECUTE_IMPACT=ImpactDecl(_execute_plan,_read_result,_observe,_execute_prior)
RESOLVE_IMPACT=ImpactDecl(_resolve_plan,_read_result,_observe)


@dataclass(kw_only=True)
class PrepareBusinessAttempt(Command):
    business_date_field=NO_BUSINESS_DATE
    entry:str
    payload:dict
    prepared_identity:Any=None
    contract=CommandContract(validation=(ValidationCheck("现有原次实际类型与事实",_validate),),
        idempotency=IdempotencyDecl(key="entry",source="授权账套UID、工作区、真实用户、业务入口现有唯一原次"),
        audit=_audit_prepare,impact=PREPARE_IMPACT)

    def replay_if_already_applied(self,db):
        return _same_prepared(db,self,_scope(db,self))


@register(PrepareBusinessAttempt)
class _Prepare(CommandHandler):
    def handle(self,cmd,db):
        scope=_scope(db,cmd)
        row=attempts.create_slot(db,scope,cmd.entry,cmd.prepared_identity)
        return _result(row,scope,db,created=True)


def _attempt_day(cmd,db):
    scope=_scope(db,cmd)
    row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
    return attempts.stored_request(row)[2]


@dataclass(kw_only=True)
class ExecuteBusinessAttempt(Command):
    business_date_field=_attempt_day
    entry:str
    attempt_id:str
    reconfirm_original:bool=False
    review_fingerprint:str=""
    contract=CommandContract(validation=(ValidationCheck("真实原次及授权",_validate),),
        idempotency=IdempotencyDecl(key="attempt_id",source="原次持久控制记录及实际成功原始单据回执"),
        audit=_audit_execute,impact=EXECUTE_IMPACT)

    def replay_if_already_applied(self,db):
        return _committed(self,db,_scope(db,self))


@register(ExecuteBusinessAttempt)
class _Execute(CommandHandler):
    def handle(self,cmd,db):
        scope=_scope(db,cmd)
        row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
        _require_writable_attempt(cmd,scope,row)
        child=child_command(row,scope,cmd.operator)
        outcome=dispatch(child,db)
        if row.entry=="inventory_adjust":
            if not getattr(outcome,"adjustment_receipt",None):
                raise attempts.invalid("实际库存盘点未返回真实原次回执")
        elif row.entry.endswith("_return"):
            if not getattr(outcome,"return_receipt",None):
                raise attempts.invalid("退货未返回真实原次回执")
        elif not isinstance(outcome,dict) or outcome.get("success") is not True:
            raise attempts.invalid("购销未返回真实原次成功")
        source=attempts.source_receipt(db,scope,row)
        if source is None or not source[2]:
            raise attempts.invalid("实际原业务回执未核实")
        row.result_order_id,row.result_entity_id,row.result_fingerprint=source[:3]
        row.request_json=None
        row.session_uid=scope.session_uid
        db.flush()
        return _result(row,scope,db,replay=False)


@dataclass(kw_only=True)
class ResolveBusinessAttempt(Command):
    business_date_field=NO_BUSINESS_DATE
    entry:str
    attempt_id:str
    disposition:str
    reconfirm_original:bool=False
    review_fingerprint:str=""
    resolution_evidence:dict|None=None
    contract=CommandContract(validation=(ValidationCheck("真实原次处理类型",_validate),),
                             audit=_audit_resolve,impact=RESOLVE_IMPACT)


@register(ResolveBusinessAttempt)
class _Resolve(CommandHandler):
    def handle(self,cmd,db):
        scope=_scope(db,cmd)
        row=attempts.load_slot(db,scope,cmd.entry,cmd.attempt_id)
        # The same database facts were validated by the declared plan under the
        # serialized authorized write lock. Delete only the existing control row.
        cmd.resolution_evidence={
            "disposition":cmd.disposition,
            "scope_state":attempts.source_scope(row,scope),
            "source_user_id":row.user_id,
            "request_key":row.request_key,
            "request_fingerprint":row.request_fingerprint,
            "business_date":str(row.business_date),
            "source_lifecycle_revision":row.lifecycle_revision,
            "reviewed_lifecycle_revision":scope.lifecycle_revision,
            "source_membership_generation":row.membership_generation,
            "reviewed_membership_generation":scope.membership_generation,
            "result_order_id":row.result_order_id,
            "result_entity_id":row.result_entity_id,
            "unrecorded_verified":cmd.disposition=="discard_not_recorded",
        }
        db.delete(row);db.flush()
        return {"resolved":True,"attempt_id":cmd.attempt_id}
