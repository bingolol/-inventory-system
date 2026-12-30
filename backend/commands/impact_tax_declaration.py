"""Tax declaration evidence parent and exact, one-voucher accounting children.

This adapter checks actual objects, scopes, dates and source relations. It does
not compute independently expected accounting totals (T8 does that separately).
"""
from decimal import Decimal
from dataclasses import replace

from commands.impact_contract import (ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation,
    ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole)
from commands.impact_bank import _journal_scope_permits, observe_bank_posting
from domain.pre_commit_scope import IMPACT_FRAME_KEY, IMPACT_RECORDS_KEY
from errors import BusinessError, ErrorCode
from models_finance import (VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration,
                            AccountMove, AccountMoveLine, LedgerAccount, AccountPartialReconcile)
from operation_result import EntityType
from services.tax_declaration_versions import active_declaration
from services.tax_voucher_source import (TAX_VOUCHER_SOURCES, active_tax_move, declaration_day,
    require_tax_voucher_source, require_tax_original_ancestor, require_original_for_current)
from utils.period import period_hash

MODELS = {'DeclareVAT': (VATDeclaration,'vat_declaration'),
          'DeclareSurcharge': (SurchargeDeclaration,'surcharge_declaration'),
          'DeclareIncomeTax': (IncomeTaxDeclaration,'income_tax_declaration')}
CHILD_POST = 'PostTaxDeclarationVoucher'
CHILD_REVERSE = 'ReverseTaxDeclarationVoucher'


def _invalid(detail):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details':detail})


def _surcharge_components(row):
    return (row.urban_construction_tax_l1, row.education_surcharge_l1, row.local_education_surcharge_l1)


def _surcharge_original(db, account_id, period, existing):
    original = active_tax_move(db, account_id, EntityType.TAX_SURCHARGE.value, period)
    if existing is None:
        if original is not None:
            raise _invalid('已存在附加税凭证但没有当前明确申报原件，待核，不新记第二张。')
        return None
    if bool(original) != bool(existing.total_l1 > 0):
        raise _invalid('原附加税分项事实与有效凭证存在缺口，须先独立核对。')
    if original is not None:
        from account_codes import (TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
            TAX_SURCHARGE_LOCAL_EDUCATION, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE,
            LOCAL_EDUCATION_SURCHARGE_PAYABLE)
        expected = set()
        for expense, liability, amount in zip(
            (TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_LOCAL_EDUCATION),
            (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE),
            _surcharge_components(existing)):
            if amount > 0:
                expected.update(((expense, amount, Decimal(0)), (liability, Decimal(0), amount)))
        lines = db.query(AccountMoveLine, LedgerAccount.code).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
            AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == original.ledger_id).all()
        actual = {(code, line.debit_l2, line.credit_l2) for line, code in lines}
        if len(lines) != len(expected) or actual != expected:
            raise _invalid('原附加税三项实际分录与原申报事实不一致，不能仅看总额冲红。')
    return original


def tax_intent_effects(cmd, db):
    """Return current fact, actual source, permissible voucher child kinds/date.

    This is shared with the handler. Financial arithmetic remains in the existing
    VAT calculation and voucher engine, not duplicated in scope declarations.
    """
    from commands import tax_declaration_commands as domain
    model = MODELS[type(cmd).__name__][0]
    if model is VATDeclaration:
        resolved, old = domain.prepare_vat_declaration(db, cmd.account_id, cmd.period, cmd.taxpayer_type, cmd.force,
                                                       declared_vat_l1=cmd.declared_vat_l1)
        facts = domain.compute_vat_declaration_facts(db, cmd.account_id, cmd.period, resolved)
        day = resolved['period_end']
        original = None
        post = reverse = False
        if resolved['taxpayer_type'] != 'small_scale':
            original, prior_amount = domain._active_vat_transfer(db, cmd.account_id, cmd.period)
            target = max(Decimal(0), facts['vat_result'].tax_payable)
            if not old and original is not None and prior_amount != target:
                raise _invalid('既有VAT转出与本次首次申报建议差异需核，不新记第二张。')
            if prior_amount != target:
                domain._require_open_revision_voucher(db, cmd.account_id, day)
                reverse = original is not None
                post = target > 0
        if reverse:
            if old is None:
                raise _invalid('缺明确原申报不能自动冲正税凭证。')
            require_original_for_current(db, old, original)
        return old, original, post, reverse, day, facts, None
    if model is SurchargeDeclaration:
        vat, old = domain.prepare_surcharge_declaration(db, cmd.account_id, cmd.period, cmd.vat_declaration_id)
        day = vat.period_end
        values = _surcharge_components(cmd)
        changed = old is None or values != _surcharge_components(old)
        original = _surcharge_original(db, cmd.account_id, cmd.period, old) if changed else None
        reverse = bool(changed and original)
        post = changed and sum(values, Decimal(0)) > 0
        if post or reverse:
            domain._require_open_revision_voucher(db, cmd.account_id, day)
        if reverse:
            require_original_for_current(db, old, original)
        return old, original, post, reverse, day, None, vat
    parsed, old = domain.prepare_income_tax_declaration(db, cmd.account_id, cmd.period, cmd.force,
                                                        incoming=domain._income_tax_incoming_facts(cmd))
    return old, None, False, False, parsed[3], None, None


def _as_declaration_day(value):
    from datetime import datetime, date
    if isinstance(value, datetime): return value
    if isinstance(value, date): return datetime.combine(value, datetime.min.time())
    return value


def _parent_expected(cmd, model, old, vat):
    values = {'period':cmd.period, 'source_evidence':cmd.source_evidence,
              'declared_at':_as_declaration_day(cmd.declared_at), 'is_current':True,
              'supersedes_id':old.id if old else None}
    if model is VATDeclaration:
        values['declared_vat_l1'] = cmd.declared_vat_l1
    elif model is SurchargeDeclaration:
        values.update(dict(zip(('urban_construction_tax_l1','education_surcharge_l1','local_education_surcharge_l1'),
                               _surcharge_components(cmd))))
        values['vat_declaration_id'] = vat.id
    else:
        from commands.tax_declaration_commands import _income_tax_incoming_facts
        values.update(_income_tax_incoming_facts(cmd))
    return tuple(values.items())


def _resolve_parent(cmd, db, scope):
    model, entity = MODELS[type(cmd).__name__]
    prior = cmd.replay_if_already_applied(db)
    if prior is not None:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.EVIDENCE, frozenset(), (), frozenset({'declaration'}),
            no_financial_effect_reason='精确已存原更正回执，只读当前或历史事实',
            proven_replay_refs=(('declaration',RowRef(model.__tablename__,prior['id'])),))
    old, _original, post, reverse, day, _, vat = tax_intent_effects(cmd, db)
    ref = RowRef(model.__tablename__,old.id) if old else None
    relations = {ref} if ref else set()
    if vat is not None: relations.add(RowRef('vat_declarations',vat.id))
    permits = [WritePermit('new_declaration',model.__tablename__,Operation.INSERT,WriteRole.EVIDENCE,
        result_slot='declaration', relation_refs=frozenset(relations), expected_attrs=_parent_expected(cmd, model, old, vat), min_count=1,max_count=1),
        WritePermit('declaration_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=('declaration',),
            expected_attrs=(('entity_type',entity),('operation','correct' if old else 'create')),min_count=1,max_count=1)]
    if ref:
        permits.append(WritePermit('deactivate_only',ref.table,Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({ref}),
            relation_slots=('declaration',),fields=frozenset({'is_current'}),expected_attrs=(('prior_is_current',True),('is_current',False)),min_count=1,max_count=1))
    children = frozenset(name for name,on in ((CHILD_POST,post),(CHILD_REVERSE,reverse)) if on)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING if children else ImpactKind.EVIDENCE,
        frozenset({day}) if children else frozenset(),tuple(permits),frozenset({'declaration'}),children=children,
        required_children=children,required_child_counts=tuple((name,1) for name in sorted(children)),
        no_financial_effect_reason='' if children else '实际申报外部证据版本；无凭证变化，不月结不缴款。')


def _read_parent(cmd, db, result, scope):
    model,_ = MODELS[type(cmd).__name__]
    payload = result.get('declaration',result)
    identity = result.get('id',payload.get('id'))
    if type(identity) is not int or identity<=0:
        return ()
    row = db.get(model,identity)
    correct = bool(row and row.account_id==scope.account_id and row.period==cmd.period and
                   row.supersedes_id==cmd.expected_current_id)
    if correct and not result.get('replayed'):
        current = active_declaration(db,model,scope.account_id,cmd.period)
        correct = bool(current and current.id==row.id and row.is_current)
        if row.supersedes_id:
            old = db.get(model,row.supersedes_id)
            successors = db.query(model.id).filter_by(supersedes_id=old.id if old else -1).all()
            correct = correct and bool(old and not old.is_current and old.account_id==scope.account_id and old.period==row.period and [x[0] for x in successors]==[row.id])
    return (ResultProof('declaration',RowRef(model.__tablename__,identity),scope,row is not None,verified=correct),)


def _observe_parent(db, records, scope):
    tables = {model.__tablename__:model for model,_ in MODELS.values()}
    entities = {entity:model for model,entity in MODELS.values()}
    writes,errors=[],[]
    for rec in records:
        table,identity,op=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or op not in ('insert','update'):
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        ref=RowRef(table,identity); before,after=rec.get('before',{}),rec.get('after',{})
        if after.get('account_id')!=scope.account_id or (op=='update' and before.get('account_id')!=scope.account_id):
            errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
        related=set();attrs=();role=WriteRole.EVIDENCE
        if table in tables:
            model=tables[table]; current=db.get(model,identity)
            if current is None or current.account_id!=scope.account_id:
                errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref));continue
            attrs=tuple((name,after.get(name)) for name in after if name!='revision_request_digest')
            if op=='insert':
                if current.supersedes_id: related.add(RowRef(table,current.supersedes_id))
                if model is SurchargeDeclaration:
                    vat=db.get(VATDeclaration,current.vat_declaration_id)
                    if vat is None or vat.account_id!=scope.account_id or vat.period!=current.period:
                        errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
                    related.add(RowRef('vat_declarations',vat.id))
            else:
                successor=db.query(model).filter_by(supersedes_id=identity).one_or_none()
                if successor is None or successor.account_id!=scope.account_id or successor.period!=current.period:
                    errors.append(ImpactViolation('UNOBSERVED_WRITE',table,ref));continue
                related.add(RowRef(table,successor.id));attrs+=(('prior_is_current',before.get('is_current')),)
        elif table=='operation_logs' and op=='insert':
            model=entities.get(after.get('entity_type')); target=db.get(model,after.get('entity_id')) if model else None
            if target is None or target.account_id!=scope.account_id:
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            role=WriteRole.AUDIT;related.add(RowRef(model.__tablename__,target.id))
            attrs=(('entity_type',after.get('entity_type')),('operation',after.get('operation')))
        else:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(op),role,scope,changed_fields=rec['changed_fields'],related=frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


TAX_DECLARATION_IMPACT = ImpactDecl(_resolve_parent,_read_parent,_observe_parent,
    read_prior=lambda cmd,db,scope: cmd.replay_if_already_applied(db) is not None)


def _tax_entity(kind):
    source=TAX_VOUCHER_SOURCES.get(kind)
    if source is None: raise _invalid('非声明税种的凭证来源。')
    return source


def _parent_of_child(db,cmd):
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is not None and type(frame.cmd).__name__==type(cmd).__name__:
        frame=frame.parent
    if frame is None or type(frame.cmd).__name__ not in ('DeclareVAT','DeclareSurcharge') or type(cmd).__name__ not in frame.plan.children:
        raise _invalid('税凭证仅可作为已授权声明父命令的明确单凭证子效果。')
    return frame


def prepare_tax_child(db, cmd, scope):
    parent=_parent_of_child(db,cmd)
    model,suffix=_tax_entity(cmd.source_type)
    row=db.get(model,cmd.declaration_id)
    # A persisted insert in this exact parent proves the new version is not an
    # arbitrary existing declaration ID supplied to an internal entry.
    observed=db.info.get(IMPACT_RECORDS_KEY,())
    rooted=any(r.get('frame') is parent and r.get('table')==model.__tablename__ and r.get('row_id')==cmd.declaration_id and r.get('operation')=='insert' for r in observed)
    if not rooted or row is None or row.account_id!=scope.account_id or parent.plan.scope!=scope or row.period!=parent.cmd.period or not row.is_current:
        raise _invalid('该税凭证未关联本次明确父命令新增、真实账套的申报版本。')
    day=declaration_day(db,model,row); sid=period_hash(row.period,suffix)
    original=None
    if type(cmd).__name__==CHILD_REVERSE:
        original=active_tax_move(db,scope.account_id,cmd.source_type,row.period)
        if original is None or original.id!=cmd.original_move_id:
            raise _invalid('申报冲红原凭证已变或不是明确当前原凭证。')
        require_tax_original_ancestor(db,row,original)
        lines=db.query(AccountMoveLine.id).filter_by(move_id=original.id).all()
        ids=[x[0] for x in lines]
        if db.query(AccountPartialReconcile.id).filter((AccountPartialReconcile.debit_move_id.in_(ids)) | (AccountPartialReconcile.credit_move_id.in_(ids))).first():
            raise _invalid('原税凭证参与核销，须独立正式更正，不自动拆旧核销。')
        payload={'original_move_id':original.id,'date':day,'source_model':cmd.source_type,'source_id':sid,
                 'tax_declaration_id':row.id,'is_reversal':True,'reversed_entry_id':original.id}
        move_type=EntityType.REVERSE_ENTRY
    elif model is VATDeclaration and row.vat_payable_l1>0:
        move_type=EntityType.VAT_TRANSFER_OUT
        payload={'amount':row.vat_payable_l1,'date':day,'source_model':cmd.source_type,'source_id':sid,'tax_declaration_id':row.id}
    elif model is SurchargeDeclaration and row.total_l1>0:
        from account_codes import TAX_SURCHARGE_CITY_CONSTRUCTION,TAX_SURCHARGE_EDUCATION,TAX_SURCHARGE_LOCAL_EDUCATION
        taxes={code:amount for code,amount in zip((TAX_SURCHARGE_CITY_CONSTRUCTION,TAX_SURCHARGE_EDUCATION,TAX_SURCHARGE_LOCAL_EDUCATION),_surcharge_components(row)) if amount>0}
        move_type=EntityType.TAX_SURCHARGE
        payload={'taxes':taxes,'date':day,'source_model':cmd.source_type,'source_id':sid,'tax_declaration_id':row.id}
    else: raise _invalid('无正向税凭证实际金额，不应生成凭证。')
    return row,day,payload,move_type,original


def _resolve_child(cmd,db,scope):
    from engine_journal import JournalEngine
    row,day,payload,move_type,original=prepare_tax_child(db,cmd,scope)
    lines,journal,_=JournalEngine(db)._build(move_type,payload)
    layout=[]
    for line in lines:
        account=db.query(LedgerAccount).filter_by(ledger_id=scope.gl_ledger_id,code=line['account_code']).one_or_none()
        if account is None: raise _invalid('税凭证实际会计科目未在授权总账找到。')
        layout.append((account.id,line.get('partner_id'),line.get('partner_type')))
    permits=list(_journal_scope_permits(db,scope,day,move_type,journal,[item[0] for item in layout],source_type=cmd.source_type,
                  source_slot='declaration',original=original,line_layout=layout))
    permits=[replace(permit,expected_attrs=permit.expected_attrs+(('tax_declaration_id',row.id),)) if permit.name=='voucher' else permit for permit in permits]
    permits.append(WritePermit('voucher_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,relation_slots=('voucher',),
       expected_attrs=(('entity_type','tax_declaration_voucher'),('operation','reverse' if original else 'create')),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL if original else ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset({'declaration','voucher'}))


def _read_child(cmd,db,result,scope):
    identity=result.get('voucher_id'); model,_=_tax_entity(cmd.source_type)
    if type(identity) is not int or identity<=0:return ()
    move=db.get(AccountMove,identity);row=db.get(model,cmd.declaration_id)
    good=bool(move and row and move.ledger_id==scope.gl_ledger_id and row.account_id==scope.account_id and move.tax_declaration_id==row.id and move.state=='posted')
    if good:
        require_tax_voucher_source(db,move.ledger_id,move.source_type,move.source_id,row.id,move.date_l1)
        good=bool(move.source_type==cmd.source_type and move.is_reversal==(type(cmd).__name__==CHILD_REVERSE))
        if move.is_reversal:good=good and move.reversed_entry_id==cmd.original_move_id
    return (ResultProof('declaration',RowRef(model.__tablename__,cmd.declaration_id),scope,row is not None,verified=good),
            ResultProof('voucher',RowRef('account_moves',identity),scope,move is not None,verified=good))


def _resolve_move_ref(db,scope,facts,move):
    if move is None or move.tax_declaration_id!=facts.get('tax_declaration_id'):
        raise _invalid('实际税凭证版本来源未观测。')
    row=require_tax_voucher_source(db,scope.gl_ledger_id,facts.get('source_type'),facts.get('source_id'),
                                     facts.get('tax_declaration_id'),facts.get('date_l1'))
    if row.account_id!=scope.account_id:raise _invalid('税凭证版本与真实账套不符。')
    if move.is_reversal:
        original=db.get(AccountMove,move.reversed_entry_id)
        if original is None:raise _invalid('税冲红原凭证不存在。')
        require_tax_original_ancestor(db,row,original)
    return RowRef(type(row).__tablename__,row.id)


def _observe_child(db,records,scope):
    return observe_bank_posting(db,records,scope,source_resolvers={kind:_resolve_move_ref for kind in TAX_VOUCHER_SOURCES},
                                audit_targets={'tax_declaration_voucher':'account_moves'})


TAX_VOUCHER_CHILD_IMPACT=ImpactDecl(_resolve_child,_read_child,_observe_child)
