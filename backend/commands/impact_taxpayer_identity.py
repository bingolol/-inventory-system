"""Typed actual account policy/history scopes: never use caller identity or current reference as historical fact."""
from services.taxpayer_history import parse_effective_date
from datetime import date,timedelta,datetime
from commands.impact_contract import (ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole)
from errors import BusinessError,ErrorCode
from models import Account,TaxpayerTypeHistory
from services.accounts import prepare_account_profile,profile_actual_changes
from services.taxpayer_history import (prepare_identity_confirmation,prepare_identity_correction,resolve_identity_record,
    recorded_taxpayer_type,identity_record_payload)

ACCOUNTS='accounts';HISTORY='taxpayer_type_history'


def _account(db,scope):
    row=db.get(Account,scope.account_id)
    if row is None or row.ledger_uid!=scope.ledger_uid:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return row


def _audit(entity,operation,slot,name='business_audit'):
    return WritePermit(name,'operation_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=(slot,),
        expected_attrs=(('entity_type',entity),('operation',operation)),min_count=1,max_count=1)


def _account_snapshot_audit(min_count=0):
    return WritePermit('automatic_account_snapshot','audit_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=('account',),
        expected_attrs=(('entity_type',ACCOUNTS),('action','update')),min_count=min_count,max_count=1)


def _resolve_profile(cmd,db,scope):
    account=_account(db,scope);data=cmd.data
    prepare_account_profile(db,account.id,**data.model_dump())
    changes=profile_actual_changes(account,data)
    needs_switch=data.taxpayer_type is not None and data.taxpayer_type!=recorded_taxpayer_type(account)
    permits=[]
    if changes:
        permits.extend((WritePermit('profile_fields',ACCOUNTS,Operation.UPDATE,WriteRole.MASTER,row_refs=frozenset({RowRef(ACCOUNTS,account.id)}),
            fields=frozenset(changes),expected_attrs=tuple(changes.items()),min_count=1,max_count=1),
            _audit('account','update','account'),_account_snapshot_audit(1)))
    children=frozenset({'SwitchTaxpayerType'}) if needs_switch else frozenset()
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.MASTER_DATA,frozenset(),tuple(permits),frozenset({'account'}),children=children,
        required_children=children,required_child_counts=(('SwitchTaxpayerType',1),) if needs_switch else (),
        no_financial_effect_reason='真实管理员维护明确当前配置，不写凭证/不以当前参考倒填历史；身份变更独立已核事实子命令。')


def _read_profile(cmd,db,result,scope):
    account=_account(db,scope)
    return (ResultProof('account',RowRef(ACCOUNTS,account.id),scope,True,
        verified=result.get('account_id')==account.id and not profile_actual_changes(account,cmd.data)),)


def _actual_identity_input(cmd,db,scope):
    account=_account(db,scope);kind=type(cmd).__name__
    if kind=='SwitchTaxpayerType':
        effective=parse_effective_date(cmd.effective_date)
        return account,None,effective,cmd.taxpayer_type,cmd.basis.strip()
    if kind=='ConfirmTaxpayerIdentity':
        prior=prepare_identity_confirmation(db,cmd.record_id,account_id=account.id,basis=cmd.basis)
        return account,prior,prior.effective_date,identity_record_payload(prior)["taxpayer_type_l3"],cmd.basis.strip()
    prior,effective=prepare_identity_correction(db,cmd.record_id,account_id=account.id,effective_date=cmd.effective_date,
                                              taxpayer_type=cmd.taxpayer_type,basis=cmd.basis)
    return account,prior,effective,cmd.taxpayer_type,cmd.basis.strip()


def _resolve_identity(cmd,db,scope):
    account,prior,effective,taxpayer_type,basis=_actual_identity_input(cmd,db,scope);kind=type(cmd).__name__
    root=RowRef(ACCOUNTS,scope.account_id)
    if kind=='SwitchTaxpayerType' and recorded_taxpayer_type(account)==taxpayer_type:
        return ImpactPlan(kind,scope,ImpactKind.MASTER_DATA,frozenset(),(),frozenset({'account'}),no_financial_effect_reason='身份未改变，不增加历史或修改政策。')
    permits=[];rels={root}
    if prior is not None:rels.add(RowRef(HISTORY,prior.id))
    attrs=(('taxpayer_type_l3',taxpayer_type),('effective_date',effective),('basis',basis),('confirmation_status','confirmed'),('is_initial',bool(prior.is_initial) if prior else False))
    permits.append(WritePermit('identity_fact',HISTORY,Operation.INSERT,WriteRole.EVIDENCE,result_slot='identity',relation_refs=frozenset(rels),expected_attrs=attrs,min_count=1,max_count=1))
    if prior is not None:
        permits.append(WritePermit('mark_prior_superseded',HISTORY,Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({RowRef(HISTORY,prior.id)}),
            relation_slots=('identity',),fields=frozenset({'superseded_by_id'}),min_count=1,max_count=1))
    elif not db.query(TaxpayerTypeHistory.id).filter_by(account_id=scope.account_id,superseded_by_id=None).first():
        created=account.created_at.date() if isinstance(account.created_at,datetime) else account.created_at
        baseline=created if created<effective else effective-timedelta(days=1)
        permits.append(WritePermit('explicit_unconfirmed_baseline',HISTORY,Operation.INSERT,WriteRole.EVIDENCE,relation_refs=frozenset({root}),
            expected_attrs=(('taxpayer_type_l3',recorded_taxpayer_type(account)),('effective_date',baseline),('basis','变更前身份（推断，待确认）'),
                            ('is_initial',True),('confirmation_status','unconfirmed')),min_count=1,max_count=1))
    permits.extend((WritePermit('current_identity_projection',ACCOUNTS,Operation.UPDATE,WriteRole.MASTER,row_refs=frozenset({root}),
        fields=frozenset({'taxpayer_type_l3'}),min_count=0,max_count=1),_account_snapshot_audit(),
        _audit('taxpayer_identity' if kind=='SwitchTaxpayerType' else 'taxpayer_identity_history','update','account' if kind=='SwitchTaxpayerType' else 'identity')))
    return ImpactPlan(kind,scope,ImpactKind.MASTER_DATA,frozenset(),tuple(permits),frozenset({'account','identity'}),
        no_financial_effect_reason='登记实际纳税身份生效日和真实依据，不改已关/已报历史、不写会计凭证。')


def _read_identity(cmd,db,result,scope):
    account=_account(db,scope);root=RowRef(ACCOUNTS,account.id);kind=type(cmd).__name__
    if kind=='SwitchTaxpayerType' and not result.get('changed'):
        return (ResultProof('account',root,scope,True,verified=recorded_taxpayer_type(account)==cmd.taxpayer_type),)
    identity=result.get('history_id',result.get('record_id',result.get('correction_id')))
    if type(identity) is not int or identity<=0:return ()
    row=db.get(TaxpayerTypeHistory,identity)
    good=bool(row and row.account_id==scope.account_id and row.confirmation_status=='confirmed' and row.basis==cmd.basis.strip())
    if good and kind=='SwitchTaxpayerType':
        good=identity_record_payload(row)["taxpayer_type_l3"]==cmd.taxpayer_type and row.effective_date==parse_effective_date(cmd.effective_date)
    elif good:
        prior=db.get(TaxpayerTypeHistory,cmd.record_id)
        good=bool(prior and prior.account_id==scope.account_id and prior.superseded_by_id==row.id)
        if good and kind=='ConfirmTaxpayerIdentity':
            good=prior.confirmation_status=='unconfirmed' and identity_record_payload(row)["taxpayer_type_l3"]==identity_record_payload(prior)["taxpayer_type_l3"] and row.effective_date==prior.effective_date
        elif good:
            good=identity_record_payload(row)["taxpayer_type_l3"]==cmd.taxpayer_type and row.effective_date==cmd.effective_date
    if good:
        try:
            identity_today=resolve_identity_record(db,account,date.today())
            good=recorded_taxpayer_type(account)==identity_today['taxpayer_type_l3']
        except BusinessError:
            # A still-unknown current projection is not invented. Observation
            # will separately reject any attempted update to this projection.
            pass
    return (ResultProof('account',root,scope,True,verified=good),ResultProof('identity',RowRef(HISTORY,identity),scope,row is not None,verified=good))


def _observe(db,records,scope):
    root=RowRef(ACCOUNTS,scope.account_id);writes,errors=[],[]
    for rec in records:
        table,identity,op=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or op not in ('insert','update'):
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        ref=RowRef(table,identity);before,after=rec.get('before',{}),rec.get('after',{});related=set();attrs=tuple(after.items())
        if table==ACCOUNTS and op=='update':
            if identity!=scope.account_id or after.get('ledger_uid')!=scope.ledger_uid or before.get('ledger_uid')!=scope.ledger_uid:
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            role=WriteRole.MASTER
            if 'taxpayer_type_l3' in rec['changed_fields']:
                try: determined=resolve_identity_record(db,_account(db,scope),date.today())['taxpayer_type_l3']
                except BusinessError:
                    errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref,detail='身份当前投影未知，不能写值'));continue
                if determined!=after.get('taxpayer_type_l3'):
                    errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref,detail='身份投影与真实生效日不一致'));continue
        else:
            if after.get('account_id')!=scope.account_id or (op=='update' and before.get('account_id')!=scope.account_id):
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            if table==HISTORY:
                role=WriteRole.EVIDENCE;related.add(root)
                if op=='insert':
                    prior=db.query(TaxpayerTypeHistory).filter_by(account_id=scope.account_id,superseded_by_id=identity).first()
                    if prior:related.add(RowRef(HISTORY,prior.id))
                else:
                    child=db.get(TaxpayerTypeHistory,after.get('superseded_by_id'))
                    if child is None or child.account_id!=scope.account_id:
                        errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                    related.add(RowRef(HISTORY,child.id))
            elif table=='operation_logs' and op=='insert':
                role=WriteRole.AUDIT;entity=after.get('entity_type');target=after.get('entity_id')
                if entity in ('account','taxpayer_identity') and target==scope.account_id:related.add(root)
                elif entity=='taxpayer_identity_history':
                    row=db.get(TaxpayerTypeHistory,target)
                    if row is None or row.account_id!=scope.account_id:
                        errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                    related.add(RowRef(HISTORY,row.id))
                else:
                    errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
                attrs=(('entity_type',entity),('operation',after.get('operation')))
            elif table=='audit_logs' and op=='insert' and after.get('entity_type')==ACCOUNTS and after.get('entity_id')==scope.account_id:
                role=WriteRole.AUDIT;related.add(root);attrs=(('entity_type',ACCOUNTS),('action',after.get('action')))
            else:
                errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(op),role,scope,changed_fields=rec['changed_fields'],related=frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


ACCOUNT_TAX_PROFILE_IMPACT=ImpactDecl(_resolve_profile,_read_profile,_observe)
TAXPAYER_IDENTITY_IMPACT=ImpactDecl(_resolve_identity,_read_identity,_observe)
