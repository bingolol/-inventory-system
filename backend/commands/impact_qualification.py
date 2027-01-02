"""Exact qualification fact maintenance: non-posting, actual source and scope."""
from services.qualification_facts import qualification_payload
from commands.impact_contract import (ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation,
    ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole)
from models_finance import EntityQualificationFact as Fact


TABLE=Fact.__tablename__
ENTITY='entity_qualification_fact'


def _kind(cmd):
    name=type(cmd).__name__
    return {'CreateQualificationFact':Operation.INSERT,'UpdateQualificationFact':Operation.UPDATE,'DeleteQualificationFact':Operation.DELETE}[name]


def expected_values(cmd):
    from crud.finance.qualification import convert_asset_input,_build_asset_text
    data=qualification_payload(cmd.changes, create=_kind(cmd) is Operation.INSERT)
    values=data.model_dump()
    amount=values.pop('asset_input_value')
    values['total_assets_yuan']=convert_asset_input(amount,data.asset_input_unit)
    values['asset_input_text']=_build_asset_text(amount,data.asset_input_unit,data.asset_input_text)
    return values


def _resolve(cmd,db,scope):
    from crud.finance.qualification import get_qualification_fact
    operation=_kind(cmd);ref=None
    if operation is not Operation.INSERT:
        row=get_qualification_fact(db,scope.account_id,cmd.fact_id)
        ref=RowRef(TABLE,row.id)
    attrs=expected_values(cmd) if operation is not Operation.DELETE else {}
    fields=frozenset(attrs)|frozenset({'updated_at'}) if operation is Operation.UPDATE else frozenset()
    root=WritePermit('qualification_fact',TABLE,operation,WriteRole.EVIDENCE,
        row_refs=frozenset({ref}) if ref else frozenset(),result_slot='fact' if not ref else None,
        fields=fields,expected_attrs=tuple(attrs.items()),min_count=0 if operation is Operation.UPDATE else 1,max_count=1)
    audit=WritePermit('qualification_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=('fact',),
        expected_attrs=(('entity_type',ENTITY),('operation','create' if operation is Operation.INSERT else operation.value)),min_count=1,max_count=1)
    absent=frozenset({'fact'}) if operation is Operation.DELETE else frozenset()
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(root,audit),frozenset({'fact'}),
        no_financial_effect_reason='仅明确开放期资格原事实维护，不自行计提、改账、替代已申报或月结；已封存守卫另校验真实适用月份。',absent_slots=absent)


def _result(cmd,db,result,scope):
    operation=_kind(cmd);identity=result.get('deleted_fact_id') if operation is Operation.DELETE else result.get('fact_id')
    if type(identity) is not int or identity<=0:return ()
    row=db.get(Fact,identity);ref=RowRef(TABLE,identity)
    if operation is Operation.DELETE:
        return (ResultProof('fact',ref,scope,row is not None,verified=row is None and identity==cmd.fact_id),)
    verified=bool(row and row.account_id==scope.account_id and (operation is not Operation.UPDATE or row.id==cmd.fact_id) and all(getattr(row,k)==v for k,v in expected_values(cmd).items()))
    return (ResultProof('fact',ref,scope,row is not None,verified=verified),)


def _observe(db,records,scope):
    writes,errors=[],[]
    deleted={rec['row_id'] for rec in records if rec.get('table')==TABLE and rec.get('operation')=='delete' and rec.get('before',{}).get('account_id')==scope.account_id}
    for rec in records:
        table,identity,op=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or op not in ('insert','update','delete'):
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        ref=RowRef(table,identity);before,after=rec.get('before',{}),rec.get('after',{});facts=after or before
        if facts.get('account_id')!=scope.account_id or (before and before.get('account_id')!=scope.account_id):
            errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
        role=WriteRole.EVIDENCE;attrs=tuple(facts.items());related=frozenset()
        if table==TABLE:
            actual=db.get(Fact,identity)
            if (op=='delete' and actual is not None) or (op!='delete' and (actual is None or actual.account_id!=scope.account_id)):
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref));continue
        elif table=='operation_logs' and op=='insert' and facts.get('entity_type')==ENTITY:
            target=facts.get('entity_id');row=db.get(Fact,target) if type(target) is int else None
            if (row is None and target not in deleted) or (row is not None and row.account_id!=scope.account_id):
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            role=WriteRole.AUDIT;related=frozenset({RowRef(TABLE,target)});attrs=(('entity_type',ENTITY),('operation',facts.get('operation')))
        else:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(op),role,scope,changed_fields=rec['changed_fields'],related=related,attributes=attrs))
    return tuple(writes),tuple(errors)


QUALIFICATION_IMPACT=ImpactDecl(_resolve,_result,_observe)
