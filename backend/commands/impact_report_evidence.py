"""Actual report/evidence inserts only; no posting, first-class source references."""
from collections import Counter
from hashlib import sha256
from commands.impact_contract import (ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,
    Operation,ResultProof,RowRef,WritePermit,WriteRole)
from models_reporting import ReportVersion,ReportEvidence,ReportEvidenceReview,ReportReceiptClaim,ReportSourceLink
from services.report_identity import report_fingerprint

V=ReportVersion.__tablename__
E=ReportEvidence.__tablename__
R=ReportEvidenceReview.__tablename__
C=ReportReceiptClaim.__tablename__
L=ReportSourceLink.__tablename__
MODELS={row.__tablename__:row for row in (ReportVersion,ReportEvidence,ReportEvidenceReview,ReportReceiptClaim,ReportSourceLink)}
EVIDENCE_ATTRS=('version_id','kind','sha256','filename','extraction')
VERSION_ATTRS=('report_type','reference_date','period_start','period_end','basis_note','snapshot_sha256')
CLAIM_ATTRS=('version_id','evidence_id','kind','scope','receipt_no')
LINK_ATTRS=('target_type','source_type','source_id','role','amount','period','as_of','verification','note')


def _plan(cmd,scope,permits,slots,replay=()):
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),frozenset(slots),
        no_financial_effect_reason='仅已授权账套的固定报告、原件、人工核对或导出文件。没有会计入账、付款、实际税务申报或关期副作用。',
        proven_replay_refs=tuple(replay))


def _audit(entity,slot,operation='create'):
    return WritePermit('report_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,
        relation_slots=(slot,),expected_attrs=(('entity_type',entity),('operation',operation)),min_count=1,max_count=1)


def _bytes_resolve(cmd,db,scope):
    from commands.report_evidence_commands import prepare_evidence_candidate
    data=prepare_evidence_candidate(cmd,db)
    cmd._report_candidate=data
    ref=RowRef(V,data['version_id'])
    if data['existing_id'] is not None:
        return _plan(cmd,scope,(),{'evidence'},(('evidence',RowRef(E,data['existing_id'])),))
    write=WritePermit('immutable_report_evidence',E,Operation.INSERT,WriteRole.EVIDENCE,
        result_slot='evidence',relation_refs=frozenset({ref}),expected_attrs=tuple((key,data[key]) for key in EVIDENCE_ATTRS),
        min_count=1,max_count=1)
    return _plan(cmd,scope,(write,_audit('report_evidence','evidence')),{'evidence'})


def _same_evidence(row,scope,data):
    return bool(row and row.account_id==scope.account_id and row.content==data['content']
        and sha256(row.content).hexdigest()==row.sha256
        and all(getattr(row,key)==data[key] for key in EVIDENCE_ATTRS))


def _bytes_result(cmd,db,result,scope):
    data=cmd._report_candidate
    identity=result.get('evidence_id',result.get('id'))
    if type(identity) is not int or identity<=0:return ()
    row=db.get(ReportEvidence,identity)
    good=_same_evidence(row,scope,data) and result.get('version_id')==data['version_id'] and result.get('sha256')==data['sha256']
    if type(cmd).__name__=='ExportSavedReport':
        good=good and result.get('content')==data['content']
    if data['existing_id'] is not None:
        good=good and identity==data['existing_id']
    return (ResultProof('evidence',RowRef(E,identity),scope,row is not None,verified=good),)


def _review_resolve(cmd,db,scope):
    from commands.report_evidence_commands import prepare_review_candidate
    data=prepare_review_candidate(cmd,db)
    cmd._report_review=data
    evidence=RowRef(E,data['evidence_id']);version=RowRef(V,data['version_id'])
    write=WritePermit('append_actual_review',R,Operation.INSERT,WriteRole.EVIDENCE,result_slot='review',
        relation_refs=frozenset({evidence,version}),expected_attrs=(('revision',data['revision']),('payload',data['payload'])),min_count=1,max_count=1)
    permits=[write,_audit('report_evidence','evidence','update')]
    if data['claim'] is not None:
        claim=data['claim']
        permits.append(WritePermit('new_receipt_claim',C,Operation.INSERT,WriteRole.EVIDENCE,
            relation_refs=frozenset({evidence,version}),expected_attrs=tuple((k,claim[k]) for k in CLAIM_ATTRS),min_count=1,max_count=1))
    return _plan(cmd,scope,permits,{'review','evidence'})


def _review_result(cmd,db,result,scope):
    data=cmd._report_review
    review_id=result.get('review_id');evidence_id=result.get('id')
    if type(review_id) is not int or review_id<=0 or type(evidence_id) is not int or evidence_id<=0:return ()
    evidence=db.get(ReportEvidence,evidence_id);review=db.get(ReportEvidenceReview,review_id)
    good_e=bool(evidence and evidence.account_id==scope.account_id and evidence.version_id==data['version_id'] and
        evidence_id==data['evidence_id'] and sha256(evidence.content).hexdigest()==evidence.sha256)
    good_r=bool(review and good_e and review.account_id==scope.account_id and review.evidence_id==evidence_id and
        review.revision==data['revision'] and review.payload==data['payload'])
    return (ResultProof('evidence',RowRef(E,evidence_id),scope,evidence is not None,verified=good_e),
            ResultProof('review',RowRef(R,review_id),scope,review is not None,verified=good_r))


def _link_spec(item,statement,line_code):
    from source_ref import SourceRef
    from services.report_contract import normalize_amount
    ref=SourceRef(item['source_type'],item['source_id'])
    return (('target_type','report_line'),('statement_line',f'{statement}:{line_code}'),
            ('source_type',ref.source_type),('source_id',str(ref.source_id)),('role','amount'),
            ('amount',normalize_amount(item.get('amount'),'元')),('as_of',None),('period',item.get('period')),
            ('verification','system_query'),('note',str(item.get('note') or '')))


def _version_resolve(cmd,db,scope):
    from commands.report_version_commands import prepare_report_version
    facts=prepare_report_version(cmd,db)
    cmd._report_version=facts
    attrs=tuple((k,facts[k]) for k in VERSION_ATTRS)
    write=WritePermit('save_fixed_snapshot',V,Operation.INSERT,WriteRole.EVIDENCE,result_slot='version',
        expected_attrs=attrs,min_count=1,max_count=1)
    permits=[write,_audit('report_version','version')]
    specs=Counter(_link_spec(item,statement,line_code)
                  for (statement,line_code),sources in facts['chain'].items() for item in sources)
    for index,(expected,count) in enumerate(specs.items()):
        permits.append(WritePermit(f'snapshot_line_source_{index}',L,Operation.INSERT,WriteRole.EVIDENCE,
            relation_slots=('version',),expected_attrs=expected,min_count=count,max_count=count))
    return _plan(cmd,scope,permits,{'version'})


def _version_result(cmd,db,result,scope):
    identity=result.get('id')
    if type(identity) is not int or identity<=0:return ()
    row=db.get(ReportVersion,identity);facts=cmd._report_version
    good=bool(row and row.account_id==scope.account_id and
        all(getattr(row,k)==facts[k] for k in VERSION_ATTRS)
        and report_fingerprint(row.snapshot)==row.snapshot_sha256==report_fingerprint(facts['snapshot']))
    return (ResultProof('version',RowRef(V,identity),scope,row is not None,verified=good),)


def _owned(db,model,identity,aid):
    if type(identity) is not int or identity<=0:return None
    row=db.get(model,identity)
    return row if row is not None and row.account_id==aid else None


def _observe(db,records,scope):
    writes,errors=[],[]
    for rec in records:
        table,identity,op=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or op!='insert':
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        ref=RowRef(table,identity);after=rec.get('after',{})
        if after.get('account_id')!=scope.account_id:
            errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
        role=WriteRole.EVIDENCE;related=set();attrs=()
        if table=='operation_logs':
            entity=after.get('entity_type');model={'report_version':ReportVersion,'report_evidence':ReportEvidence}.get(entity)
            target=_owned(db,model,after.get('entity_id'),scope.account_id) if model else None
            if target is None:
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            role=WriteRole.AUDIT;related.add(RowRef(model.__tablename__,target.id))
            attrs=(('entity_type',entity),('operation',after.get('operation')))
        elif table in MODELS:
            row=_owned(db,MODELS[table],identity,scope.account_id)
            if row is None:
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref));continue
            if table==V:
                if report_fingerprint(row.snapshot)!=row.snapshot_sha256:
                    errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref,detail='快照实际内容与指纹不符'));continue
                attrs=tuple((k,getattr(row,k)) for k in VERSION_ATTRS)
            elif table==E:
                if sha256(row.content).hexdigest()!=row.sha256 or _owned(db,ReportVersion,row.version_id,scope.account_id) is None:
                    errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref,detail='原件内容或固定版本归属不符'));continue
                related.add(RowRef(V,row.version_id));attrs=tuple((k,getattr(row,k)) for k in EVIDENCE_ATTRS)
            elif table in (R,C):
                evidence=_owned(db,ReportEvidence,row.evidence_id,scope.account_id)
                if evidence is None or _owned(db,ReportVersion,evidence.version_id,scope.account_id) is None:
                    errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                if table==C and (row.version_id!=evidence.version_id or row.kind!=evidence.kind):
                    errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                related.update((RowRef(E,evidence.id),RowRef(V,evidence.version_id)))
                attrs=tuple((k,getattr(row,k)) for k in (CLAIM_ATTRS if table==C else ('revision','payload')))
            elif table==L:
                locator,sep,version_id=row.target_key.rpartition('@v')
                version=_owned(db,ReportVersion,int(version_id),scope.account_id) if sep and version_id.isascii() and version_id.isdecimal() else None
                if version is None or row.target_type!='report_line':
                    errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                related.add(RowRef(V,version.id));attrs=tuple((k,getattr(row,k)) for k in LINK_ATTRS)+(('statement_line',locator),)
        else:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation.INSERT,role,scope,changed_fields=rec['changed_fields'],related=frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


REPORT_BYTES_IMPACT=ImpactDecl(_bytes_resolve,_bytes_result,_observe)
REPORT_REVIEW_IMPACT=ImpactDecl(_review_resolve,_review_result,_observe)
REPORT_VERSION_IMPACT=ImpactDecl(_version_resolve,_version_result,_observe)
