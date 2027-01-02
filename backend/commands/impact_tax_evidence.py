"""Exact tax payment-registration and historical external-evidence actual effects."""
from services.tax_payment_registration_facts import (
    _registration_payload_matches, validate_registration_input, prepare_registration_correction,
    load_registration, validate_convert_registration,
)
from operation_result import EntityType
from commands.impact_contract import (ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation,
    ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole)
from models_tax_evidence import HistoricalTaxEvidence
from models_finance import TaxPaymentRegistration
from models import Payment
from services.tax_declaration_versions import require_declaration_reference, registration_payment_version_matches
from errors import BusinessError, ErrorCode


def _target_ref(db, row):
    if row.declaration_id is None:
        return None
    declaration = require_declaration_reference(db,row.account_id,row.tax_type,row.tax_period,row.declaration_id)
    return RowRef(type(declaration).__tablename__,declaration.id)


def _audit_permit(entity,operation,slot):
    return WritePermit('business_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=(slot,),
                       expected_attrs=(('entity_type',entity),('operation',operation)),min_count=1,max_count=1)


def _reg_resolve(cmd,db,scope):
    name=type(cmd).__name__; slots={'registration'}; relation=set();permits=[]
    posting=False;children=frozenset();day=None
    if name=='RegisterTaxPayment':
        prior=cmd.replay_if_already_applied(db)
        if prior is not None:
            return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),(),frozenset(slots),
              no_financial_effect_reason='原缴款登记回执重放，不入账',proven_replay_refs=(('registration',RowRef('tax_payment_registrations',prior['id'])),))
        validate_registration_input(cmd,db)
        values={field:getattr(cmd,field) for field in ('tax_type','tax_period','declaration_id','amount_l1','declared_amount_l1','tax_office_query_date_l1','personal_payment_date_l1','payer_name_l1','source_evidence','declared_source_evidence','declared_date','idempotency_key')}
        if cmd.declaration_id is not None:
            source=require_declaration_reference(db,scope.account_id,cmd.tax_type,cmd.tax_period,cmd.declaration_id)
            relation.add(RowRef(type(source).__tablename__,source.id))
        permits.append(WritePermit('registration','tax_payment_registrations',Operation.INSERT,WriteRole.EVIDENCE,result_slot='registration',
            relation_refs=frozenset(relation),expected_attrs=tuple(values.items())+(('status','registered'),),min_count=1,max_count=1))
        permits.append(_audit_permit('tax_payment_registration','create','registration'))
    elif name=='CorrectTaxPaymentRegistration':
        registration,changes=prepare_registration_correction(cmd,db)
        ref=RowRef('tax_payment_registrations',registration.id)
        if changes.get('declaration_id') is not None:
            source=require_declaration_reference(db,scope.account_id,registration.tax_type,registration.tax_period,changes['declaration_id'])
            relation.add(RowRef(type(source).__tablename__,source.id))
        elif (source_ref:=_target_ref(db,registration)) is not None:
            relation.add(source_ref)
        permits.append(WritePermit('registration_changed','tax_payment_registrations',Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({ref}),
            relation_refs=frozenset(relation),fields=frozenset(changes)|frozenset({'verification_status','unverified_fields','updated_at'}),
            expected_attrs=tuple(changes.items()),min_count=0,max_count=1))
        permits.append(_audit_permit('tax_payment_registration','update','registration'))
    elif name=='ConvertTaxPaymentRegistration':
        registration=load_registration(db,scope.account_id,cmd.registration_id)
        ref=RowRef('tax_payment_registrations',registration.id);slots.add(EntityType.PAYMENT.value)
        if registration.status=='converted':
            result=cmd.replay_if_already_applied(db)
            return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),(),frozenset(slots),
               no_financial_effect_reason='已有真实转正付款仅回读原凭证',proven_replay_refs=(('registration',ref),(EntityType.PAYMENT.value,RowRef('payments',result['payment_id']))))
        validate_convert_registration(db,registration)
        source_ref=_target_ref(db,registration)
        if source_ref is not None: relation.add(source_ref)
        permits.append(WritePermit('conversion_link','tax_payment_registrations',Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({ref}),
            relation_refs=frozenset(relation),relation_slots=(EntityType.PAYMENT.value,),fields=frozenset({'status','payment_id','updated_at'}),
            expected_attrs=(('status','converted'),),min_count=1,max_count=1))
        permits.append(_audit_permit('tax_payment_registration','update','registration'))
        posting=True;day=registration.tax_office_query_date_l1;children=frozenset({'CreatePayment'})
    else:raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'税登记命令效果未声明。'})
    return ImpactPlan(name,scope,ImpactKind.POSTING if posting else ImpactKind.EVIDENCE,
        frozenset({day}) if posting else frozenset(),tuple(permits),frozenset(slots),children=children,required_children=children,
        required_child_counts=(('CreatePayment',1),) if posting else (),no_financial_effect_reason='' if posting else '税务事实登记/核实，不是正式付款、无凭证。')


def _reg_result(cmd,db,result,scope):
    data=result.get('registration',result);identity=data.get('id')
    if type(identity) is not int or identity<=0:return ()
    row=db.get(TaxPaymentRegistration,identity)
    valid=bool(row and row.account_id==scope.account_id)
    if type(cmd).__name__=='CorrectTaxPaymentRegistration' and valid:
        valid=all(getattr(row,field)==value for field,value in cmd.changes.items()) and row.id==cmd.registration_id
    if type(cmd).__name__=='RegisterTaxPayment' and valid:
        valid=_registration_payload_matches(row,cmd)
    if type(cmd).__name__=='ConvertTaxPaymentRegistration':
        payment_id=result.get('payment_id')
        if type(payment_id) is not int or payment_id<=0:return ()
        payment=db.get(Payment,payment_id)
        valid=valid and row.id==cmd.registration_id and row.status=='converted' and row.payment_id==payment_id and bool(payment and payment.account_id==scope.account_id and payment.tax_type==row.tax_type and payment.tax_period==row.tax_period and payment.amount_l1==row.amount_l1)
        if valid:
            valid=registration_payment_version_matches(db,row,payment)
        return (ResultProof('registration',RowRef('tax_payment_registrations',identity),scope,row is not None,verified=valid),
                ResultProof(EntityType.PAYMENT.value,RowRef('payments',payment_id),scope,payment is not None,verified=valid))
    return (ResultProof('registration',RowRef('tax_payment_registrations',identity),scope,row is not None,verified=valid),)


def _historical_resolve(cmd,db,scope):
    from schemas.tax_evidence import HistoricalTaxEvidenceInput
    data=HistoricalTaxEvidenceInput.model_validate(cmd.data)
    relations=set()
    if data.supersedes_id:
        prior=db.get(HistoricalTaxEvidence,data.supersedes_id)
        if prior is None or prior.account_id!=scope.account_id:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'原历史回执不属于当前账套。'})
        relations.add(RowRef('historical_tax_evidence',prior.id))
    permit=WritePermit('evidence','historical_tax_evidence',Operation.INSERT,WriteRole.EVIDENCE,result_slot='evidence',
       relation_refs=frozenset(relations),expected_attrs=tuple(data.model_dump().items()),min_count=1,max_count=1)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(permit,_audit_permit('historical_tax_evidence','create','evidence')),
                      frozenset({'evidence'}),no_financial_effect_reason='只录真实外部证明，不改变申报、支付、关期或会计状态。')


def _historical_result(cmd,db,result,scope):
    identity=result.get('id')
    if type(identity) is not int or identity<=0:return ()
    obj=db.get(HistoricalTaxEvidence,identity)
    from schemas.tax_evidence import HistoricalTaxEvidenceInput
    facts=HistoricalTaxEvidenceInput.model_validate(cmd.data).model_dump()
    good=bool(obj and obj.account_id==scope.account_id and all(getattr(obj,key)==value for key,value in facts.items()))
    return (ResultProof('evidence',RowRef('historical_tax_evidence',identity),scope,obj is not None,verified=good),)


def _observe(db,records,scope):
    writes,errors=[],[]
    for rec in records:
        table,identity,op=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or op not in ('insert','update'):
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        rowref=RowRef(table,identity);before,after=rec.get('before',{}),rec.get('after',{})
        if after.get('account_id')!=scope.account_id or (op=='update' and before.get('account_id')!=scope.account_id):
            errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,rowref));continue
        relations=set();role=WriteRole.EVIDENCE;attrs=tuple(after.items())
        if table=='tax_payment_registrations':
            row=db.get(TaxPaymentRegistration,identity)
            if row is None or row.account_id!=scope.account_id:
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,rowref));continue
            if (source:=_target_ref(db,row)) is not None:relations.add(source)
            if row.payment_id:
                payment=db.get(Payment,row.payment_id)
                if payment is None or payment.account_id!=scope.account_id:
                    errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,rowref));continue
                relations.add(RowRef('payments',payment.id))
        elif table=='historical_tax_evidence' and op=='insert':
            row=db.get(HistoricalTaxEvidence,identity)
            if row is None or row.account_id!=scope.account_id:
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,rowref));continue
            if row.supersedes_id:relations.add(RowRef(table,row.supersedes_id))
        elif table=='operation_logs' and op=='insert':
            entity=after.get('entity_type');model={'tax_payment_registration':TaxPaymentRegistration,'historical_tax_evidence':HistoricalTaxEvidence}.get(entity)
            row=db.get(model,after.get('entity_id')) if model else None
            if row is None or row.account_id!=scope.account_id:
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,rowref));continue
            role=WriteRole.AUDIT;relations.add(RowRef(model.__tablename__,row.id))
            attrs=(('entity_type',entity),('operation',after.get('operation')))
        else:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,rowref));continue
        writes.append(ObservedWrite(table,rowref,Operation(op),role,scope,changed_fields=rec['changed_fields'],related=frozenset(relations),attributes=attrs))
    return tuple(writes),tuple(errors)


TAX_REGISTRATION_IMPACT=ImpactDecl(_reg_resolve,_reg_result,_observe,read_prior=lambda cmd,db,scope: cmd.replay_if_already_applied(db) is not None)
HISTORICAL_TAX_EVIDENCE_IMPACT=ImpactDecl(_historical_resolve,_historical_result,_observe)
