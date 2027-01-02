"""Exact period state transitions and one actual GL voucher per authorized child."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from commands.impact_contract import (ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,
    PeriodTransition,ResultProof,RowRef,WritePermit,WriteRole)
from commands.impact_journal import journal_layout_permits, observe_journal_posting
from domain.pre_commit_scope import IMPACT_FRAME_KEY,IMPACT_FRAMES_KEY
from errors import BusinessError,ErrorCode
from models import OperationLog,IntangibleAsset
from models_finance import AccountPeriod,AccountMove,AccountMoveLine
from operation_result import EntityType
from services.accounting_periods import (get_period_row,is_period_closed,prepare_reopen_targets,read_close_originals,force_review,effective_close_moves)
from services.period_voucher_source import (PERIOD_POST_SOURCES,require_period_row,require_period_voucher_source,invalid)
from utils.period import period_bounds,next_month_start,period_end_date

PERIOD='account_periods';MOVE='account_moves'
PHASES=('MonthVATPhase','MonthIncomeTaxPhase','MonthProfitPhase','MonthYearPhase')
POST_NAMES={
    EntityType.VAT_EXEMPTION.value:'PostMonthVATExemption',
    EntityType.VAT_TRANSFER_OUT.value:'PostMonthVATTransfer',
    EntityType.TAX_INCOME.value:'PostMonthIncomeTax',
    EntityType.TAX_INCOME_REVERSAL.value:'PostMonthIncomeTax',
    EntityType.PERIOD_CLOSE.value:'PostMonthProfitClose',
    EntityType.YEAR_CLOSE.value:'PostMonthYearClose',
}
CONTROL_NAMES={'EnsureOpenPeriod','CloseOpenPeriod','ReopenPeriod','ReopenPeriodForRecalculation'}


def _require_parent(cmd,db,scope,allowed):
    parent=db.info.get(IMPACT_FRAME_KEY)
    if parent is None or type(parent.cmd).__name__ not in allowed or parent.plan.scope!=scope or parent.cmd.period!=cmd.period:
        raise invalid('内部期间操作只能由明确同账同属期的正式父命令派发')
    return parent


def _period(db,scope,period):
    row=get_period_row(db,scope.gl_ledger_id,period)
    return row


def _audit(entity,operation,slot):
    return WritePermit('period_audit','operation_logs',Operation.INSERT,WriteRole.AUDIT,
        relation_slots=(slot,),expected_attrs=(('entity_type',entity),('operation',operation)),min_count=1,max_count=1)


def intangible_targets(db,account_id,period):
    from engine_intangible_asset import IntangibleAssetEngine
    engine=IntangibleAssetEngine(db,account_id)
    targets=[]
    for row in db.query(IntangibleAsset).filter_by(account_id=account_id).all():
        _asset,existing,amount=engine.prepare_depreciation(row.id,period)
        if existing is not None or amount>0:targets.append(row.id)
    return sorted(targets)


def _month_resolve(cmd,db,scope):
    from commands.impact_asset_depreciation import batch_targets
    from utils.period import validate_period
    validate_period(cmd.period)
    if scope.gl_ledger_id is None:
        raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED)
    row=_period(db,scope,cmd.period);start,_end=period_bounds(cmd.period)
    closed=is_period_closed(db,scope.account_id,start)
    if closed and not cmd.force:
        move=None
        if row is None:
            _ledger,_row,moves=read_close_originals(db,scope.account_id,cmd.period,include_monthly_exemption=False)
            # Period-close is the precise primary state evidence; in an old
            # December containing only a verified year-close use that source.
            move=next((m for m in moves if m.source_type==EntityType.PERIOD_CLOSE.value),None)
            if move is None:move=next((m for m in moves if m.source_type==EntityType.YEAR_CLOSE.value),None)
            if move is None:raise invalid('旧月结原状态无法唯一核实，请查真实原结转')
        cmd._month_replay={'period_id':row.id if row else None,'voucher_id':move.id if move is not None else None}
        ref=RowRef(PERIOD,row.id) if row else RowRef(MOVE,move.id)
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),frozenset({'period_proof'}),
            no_financial_effect_reason='已关普通重试只读实际原关闭状态，不重复过账',
            proven_replay_refs=(('period_proof',ref),))
    if cmd.force:
        if (not isinstance(cmd.expected_close_move_ids,list)
                or any(type(i) is not int or i<=0 for i in cmd.expected_close_move_ids)
                or len(cmd.expected_close_move_ids)!=len(set(cmd.expected_close_move_ids))
                or (cmd.expected_period_id is not None and (type(cmd.expected_period_id) is not int or cmd.expected_period_id<=0))):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'须提供明确原期间ID及不重复正整数原结转ID集合'})
        review=force_review(db,scope.account_id,cmd.period)
        if (not closed or not review['can_force'] or not cmd.reason or not cmd.reason.strip()
                or cmd.expected_close_move_ids is None or sorted(cmd.expected_close_move_ids)!=sorted(review['original_move_ids'])
                or cmd.expected_period_id!=review['account_period_id']):
            raise BusinessError(code=(ErrorCode.PERIOD_REOPEN_DEPENDENCY
                if review['reason_code']==ErrorCode.PERIOD_REOPEN_DEPENDENCY.value else ErrorCode.VALIDATION_ERROR),
                data={'details':review.get('reason') or
                '强制重算须明确用户原因、当前真实期间ID及全部原有效结转ID；状态变化则重新核对',
                'force_review':review})
        cmd._month_force_ids=tuple(review['original_move_ids'])
    # Each asset comes from a real same-ledger source; no wildcard batch posting.
    fixed=tuple(batch_targets(db,scope.account_id,cmd.period));intang=tuple(intangible_targets(db,scope.account_id,cmd.period))
    cmd._month_asset_targets=(fixed,intang)
    children={'MonthVATPhase','MonthIncomeTaxPhase','MonthProfitPhase','CloseOpenPeriod'}
    counts={name:1 for name in children}
    if cmd.period.endswith('-12'):
        children.add('MonthYearPhase');counts['MonthYearPhase']=1
    if cmd.force:children.add('ReopenPeriodForRecalculation');counts['ReopenPeriodForRecalculation']=1
    elif row is None or row.state!='open':
        children.add('EnsureOpenPeriod');counts['EnsureOpenPeriod']=1
    child_sources=[]
    for name,targets,table in (('DepreciateFixedAsset',fixed,'fixed_assets'),('AmortizeIntangibleAsset',intang,'intangible_assets')):
        if targets:
            children.add(name);counts[name]=len(targets)
            child_sources.extend((name,RowRef(table,identity)) for identity in targets)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(_audit('month_end','close','period_proof'),),
        frozenset({'period_proof'}),children=frozenset(children),required_children=frozenset(children),
        required_child_counts=tuple(sorted(counts.items())),required_child_sources=tuple(child_sources),
        no_financial_effect_reason='父命令仅编排明确同账同期间标准子流程，最后独立状态关闭，不在父帧直接写财务凭证')


def _month_read(cmd,db,result,scope):
    row=_period(db,scope,cmd.period)
    replay=getattr(cmd,'_month_replay',None)
    if replay and replay['period_id'] is None:
        ident=replay['voucher_id'];move=db.get(AccountMove,ident)
        good=bool(move and move.ledger_id==scope.gl_ledger_id and move.date_l1==period_end_date(cmd.period)
            and move.source_type in (EntityType.PERIOD_CLOSE.value,EntityType.YEAR_CLOSE.value) and not move.is_reversal and move.state=='posted'
            and is_period_closed(db,scope.account_id,period_end_date(cmd.period)))
        return (ResultProof('period_proof',RowRef(MOVE,ident),scope,move is not None,verified=good),)
    if row is None:return ()
    good=(result.get('account_period_id')==row.id and bool(result.get('closed_state',{}).get('closed'))
          and is_period_closed(db,scope.account_id,period_end_date(cmd.period))
          and (replay is not None or row.state=='closed' and row.profit_closed))
    if replay:good=good and row.id==replay['period_id']
    return (ResultProof('period_proof',RowRef(PERIOD,row.id),scope,True,verified=good),)


def _month_observe(db,records,scope):
    writes,errors=[],[]
    for rec in records:
        if rec.get('table')!='operation_logs' or rec.get('operation')!='insert' or type(rec.get('row_id')) is not int:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',rec.get('table') or ''));continue
        log=db.get(OperationLog,rec['row_id']);facts=log.business_source if log else None
        period_id=facts.get('account_period_id') if isinstance(facts,dict) else None
        row=db.get(AccountPeriod,period_id) if type(period_id) is int else None
        if (log is None or log.account_id!=scope.account_id or log.entity_id!=scope.account_id or row is None
                or row.ledger_id!=scope.gl_ledger_id or facts.get('period')!=row.name):
            errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY','operation_logs'));continue
        writes.append(ObservedWrite('operation_logs',RowRef('operation_logs',log.id),Operation.INSERT,WriteRole.AUDIT,
            scope,related=frozenset({RowRef(PERIOD,row.id)}),attributes=(('entity_type',log.entity_type),('operation',log.operation))))
    return tuple(writes),tuple(errors)


def _control_resolve(cmd,db,scope):
    name=type(cmd).__name__;row=_period(db,scope,cmd.period);start,end=period_bounds(cmd.period);targets=[]
    if name=='EnsureOpenPeriod':
        _require_parent(cmd,db,scope,{'MonthEndClose'})
        if is_period_closed(db,scope.account_id,start) or (row is not None and row.state!='draft'):
            raise invalid('只能初始化真实缺失/草稿开放期间')
        before='absent' if row is None else 'draft';after='open';op='open'
    elif name=='CloseOpenPeriod':
        parent=_require_parent(cmd,db,scope,{'MonthEndClose'})
        if row is None or row.state!='open' or row.cost_closed or row.profit_closed:
            raise invalid('最后关闭须实际同账开放期间')
        actual=effective_close_moves(db,scope.gl_ledger_id,start,next_month_start(start))
        # Legacy is_period_closed sees newly created close voucher too. Only
        # accept the exact already-completed profit child in this same parent.
        frames=db.info.get(IMPACT_FRAMES_KEY,())
        owned={f.returned.get('voucher_id') for f in frames if f.finished and
            type(f.cmd).__name__=='PostMonthProfitClose' and f.parent is not None and f.parent.parent is parent
            and f.cmd.period==cmd.period and f.plan.scope==scope}
        if {move.id for move in actual}!=owned:
            raise invalid('本期有非本事务真实损益子生成的有效旧原券，不允许直接关闭')
        if cmd.period.endswith('-12'):
            year_moves=effective_close_moves(db,scope.gl_ledger_id,start,next_month_start(start),EntityType.YEAR_CLOSE.value)
            owned_year={f.returned.get('voucher_id') for f in frames if f.finished and
                type(f.cmd).__name__=='PostMonthYearClose' and f.parent is not None and f.parent.parent is parent
                and f.cmd.period==cmd.period and f.plan.scope==scope}
            if {move.id for move in year_moves}!=owned_year:
                raise invalid('本期有非本事务实际年结子生成的有效旧年结原券')
        before='open';after='closed';op='close'
    else:
        if name=='ReopenPeriodForRecalculation':
            _require_parent(cmd,db,scope,{'MonthEndClose'})
        elif db.info.get(IMPACT_FRAME_KEY) is not None:
            raise invalid('公开反月结不能作为任意业务附带子操作')
        _,row,targets=prepare_reopen_targets(db,scope.account_id,cmd.period,
            include_monthly_exemption=name=='ReopenPeriod')
        if row is not None and row.state in ('open','draft') and not row.cost_closed and not row.profit_closed:
            raise invalid('旧期间物理状态与有效结转冲突；先核对真实状态，不假造转移')
        if name=='ReopenPeriodForRecalculation' and sorted(cmd.expected_move_ids)!=sorted(move.id for move in targets):
            raise invalid('已授权的原结转ID集合变化')
        before='closed';after='open';op='reopen'
    cmd._period_control={'row_id':row.id if row else None,'before':before,'after':after,
                         'targets':tuple(move.id for move in targets)}
    control_transition=PeriodTransition(cmd.period,before,after)
    attrs=(('name',cmd.period),('date_start',start),('date_end',end),('state',after))
    if after=='open':attrs+=(('cost_closed',False),('profit_closed',False))
    if after=='closed':attrs+=(('profit_closed',True),)
    permit=WritePermit('actual_period_state',PERIOD,Operation.UPDATE if row else Operation.INSERT,WriteRole.CONTROL,
        row_refs=frozenset({RowRef(PERIOD,row.id)}) if row else frozenset(),result_slot='period' if row is None else None,
        fields=frozenset({'state','cost_closed','profit_closed'}) if row else frozenset(),expected_attrs=attrs,min_count=1,max_count=1)
    children=frozenset({'ReverseMonthEndVoucher'}) if targets else frozenset()
    return ImpactPlan(name,scope,ImpactKind.PERIOD_CONTROL,frozenset(),(permit,_audit('accounting_period',op,'period')),
        frozenset({'period'}),children=children,required_children=children,
        required_child_counts=(('ReverseMonthEndVoucher',len(targets)),) if targets else (),
        required_child_sources=tuple(('ReverseMonthEndVoucher',RowRef(MOVE,move.id)) for move in targets),
        period_transition=control_transition)


def _control_read(cmd,db,result,scope):
    row=_period(db,scope,cmd.period);data=cmd._period_control
    if row is None:return ()
    good=result.get('account_period_id')==row.id and (data['row_id'] is None or row.id==data['row_id'])
    name=type(cmd).__name__
    if name in ('ReopenPeriod','CloseOpenPeriod'):
        good=good and row.state==data['after']
    # Ensure/open-for-force are actual intermediate row transitions. Their
    # observed writes prove open; a subsequent authorized last close may
    # legitimately change the same row before outer commit.
    if name in ('ReopenPeriod','ReopenPeriodForRecalculation'):
        reversed_rows=result.get('reversed_vouchers') or []
        good=good and sorted(item['original_id'] for item in reversed_rows)==sorted(data['targets'])
        for item in reversed_rows:
            original=db.get(AccountMove,item['original_id']);reverse=db.get(AccountMove,item['reversal_id'])
            good=good and bool(original and reverse and reverse.reversed_entry_id==original.id and reverse.is_reversal
                and reverse.ledger_id==scope.gl_ledger_id and reverse.account_period_id==row.id and reverse.state=='posted'
                and reverse.date_l1==row.date_end and reverse.source_type==original.source_type and reverse.source_id==original.source_id)
    return (ResultProof('period',RowRef(PERIOD,row.id),scope,True,verified=good),)


def _control_observe(db,records,scope):
    writes,errors=[],[]
    for rec in records:
        table,identity,operation=rec.get('table'),rec.get('row_id'),rec.get('operation')
        if type(identity) is not int or identity<=0 or operation not in ('insert','update'):
            errors.append(ImpactViolation('UNOBSERVED_WRITE',table or ''));continue
        ref=RowRef(table,identity);after=rec.get('after',{});before=rec.get('before',{})
        if table==PERIOD:
            row=db.get(AccountPeriod,identity);data=rec['frame'].cmd._period_control
            if (row is None or after.get('ledger_id')!=scope.gl_ledger_id or
                (operation=='update' and before.get('ledger_id')!=scope.gl_ledger_id)
                or after.get('name')!=rec['frame'].cmd.period):
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            if operation=='insert':
                prior='absent'
                if data['before']=='closed' and data['targets']:
                    # Actual old-source proof, not an invented old status row:
                    # new row after documented legacy effective close originals.
                    if all(db.get(AccountMove,i) is not None for i in data['targets']):prior='closed'
            else:
                prior=('closed' if before.get('state') in ('closed','closing') or before.get('cost_closed') or before.get('profit_closed')
                       else before.get('state'))
            if prior!=data['before'] or after.get('state')!=data['after'] or (before and
                any(before.get(k)!=after.get(k) for k in ('name','date_start','date_end'))):
                errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
            write=ObservedWrite(table,ref,Operation(operation),WriteRole.CONTROL,scope,changed_fields=rec['changed_fields'],
                 period_transition=PeriodTransition(after['name'],prior,after['state']),
                 attributes=tuple((k,after.get(k)) for k in ('name','date_start','date_end','state','cost_closed','profit_closed')))
        elif table=='operation_logs' and operation=='insert':
            row=db.get(AccountPeriod,after.get('entity_id'))
            if row is None or row.ledger_id!=scope.gl_ledger_id or after.get('account_id')!=scope.account_id:
                errors.append(ImpactViolation('WRONG_LEDGER_OR_IDENTITY',table,ref));continue
            write=ObservedWrite(table,ref,Operation.INSERT,WriteRole.AUDIT,scope,related=frozenset({RowRef(PERIOD,row.id)}),
                  attributes=(('entity_type',after.get('entity_type')),('operation',after.get('operation'))))
        else:
            errors.append(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',table,ref));continue
        writes.append(write)
    return tuple(writes),tuple(errors)


def _phase_resolve(cmd,db,scope):
    from engine_tax import TaxAccrualEngine
    from engine_period_close import PeriodCloseEngine
    from finance_integration import get_existing_ledger
    _require_parent(cmd,db,scope,{'MonthEndClose'})
    row=_period(db,scope,cmd.period)
    if row is None or row.state!='open' or row.cost_closed or row.profit_closed:raise invalid('期间派生操作须真实开放')
    name=type(cmd).__name__
    if name=='MonthVATPhase':data=TaxAccrualEngine(db).prepare_vat(scope.account_id,cmd.period)
    elif name=='MonthIncomeTaxPhase':data=TaxAccrualEngine(db).prepare_current_income_tax(scope.account_id,cmd.period)
    elif name=='MonthProfitPhase':data=PeriodCloseEngine(db).prepare_profit(get_existing_ledger(db,scope.account_id),cmd.period)
    elif name=='MonthYearPhase' and cmd.period.endswith('-12'):
        data=PeriodCloseEngine(db).prepare_year(get_existing_ledger(db,scope.account_id),cmd.period)
    else:raise invalid('年结必须属实际12月，禁止其他属期调用')
    specs={POST_NAMES[effect['source_type']]:effect for effect in data['effects']}
    if len(specs)!=len(data['effects']):raise invalid('同一期间阶段产生歧义重复凭证类型')
    cmd._phase_data=data;cmd._phase_effects=specs;cmd._phase_period_id=row.id
    return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),(),frozenset({'period'}),
        children=frozenset(specs),required_children=frozenset(specs),
        required_child_counts=tuple((kind,1) for kind in specs),
        required_child_sources=tuple((kind,RowRef(PERIOD,row.id)) for kind in specs),
        no_financial_effect_reason='按现行共享计算准备每种明确期间派生凭证，写入仅由各正式子命令完成')


def _phase_read(cmd,db,result,scope):
    row=_period(db,scope,cmd.period)
    if row is None:return ()
    ids=result.get('voucher_ids') or [];actual=[db.get(AccountMove,i) for i in ids]
    expected={(spec['source_type'],spec['source']['source_id']) for spec in cmd._phase_effects.values()}
    good=row.id==cmd._phase_period_id and len(ids)==len(expected) and len(set(ids))==len(ids) and all(
        m is not None and m.ledger_id==scope.gl_ledger_id and m.account_period_id==row.id and m.state=='posted' for m in actual)
    good=good and {(m.source_type,m.source_id) for m in actual if m is not None}==expected
    return (ResultProof('period',RowRef(PERIOD,row.id),scope,True,verified=good),)


def _observe_unwritten(db,records,scope):
    return (),tuple(ImpactViolation('UNDECLARED_OR_AMBIGUOUS_EFFECT',rec.get('table') or '') for rec in records)


def _voucher_resolve(cmd,db,scope):
    from services.journal_layout import JournalLayoutBuilder
    name=type(cmd).__name__;original=None
    if name=='ReverseMonthEndVoucher':
        parent=_require_parent(cmd,db,scope,{'ReopenPeriod','ReopenPeriodForRecalculation'})
        if cmd.original_move_id not in parent.cmd._period_control['targets']:raise invalid('非已核的正式反月结原凭证')
        row=_period(db,scope,cmd.period)
        original=db.get(AccountMove,cmd.original_move_id)
        from services.period_voucher_source import validate_reopen_original
        validate_reopen_original(db,scope.gl_ledger_id,cmd.period,original,row.id)
        kind=original.source_type
        source={'original_move_id':original.id,'date':row.date_end,'source_model':kind,'source_id':original.source_id,
                'account_period_id':row.id,'is_reversal':True,'reversed_entry_id':original.id}
        financial_type=EntityType.REVERSE_ENTRY;force=True
    else:
        parent=_require_parent(cmd,db,scope,set(PHASES))
        spec=parent.cmd._phase_effects.get(name)
        if spec is None:raise invalid('非此阶段实际税/结转计算所需凭证')
        row=require_period_row(db,scope.gl_ledger_id,parent.cmd._phase_period_id,cmd.period)
        kind=spec['source_type'];source={**spec['source'],'account_period_id':row.id}
        financial_type=EntityType(kind);force=spec['force']
    if row.state!='open':raise invalid('期间派生凭证只在正式同账开放状态执行')
    day=row.date_end;period_ref=RowRef(PERIOD,row.id)
    require_period_voucher_source(db,scope.gl_ledger_id,kind,source['source_id'],row.id,day,original_id=original.id if original else None)
    engine=JournalLayoutBuilder(db)
    layout,_,_=engine.build(financial_type,{'original_move_id':original.id} if original is not None else source)
    expected_lines=Counter((engine.account_id(scope.gl_ledger_id,line['account_code']),
        line.get('partner_id'),line.get('partner_type'),Decimal(str(line.get('debit') or 0)),Decimal(str(line.get('credit') or 0))) for line in layout)
    permits=[]
    for permit in journal_layout_permits(db,scope,day,financial_type=financial_type,source_type=kind,
                                        source_slot='period',source_payload=source,original=original):
        if permit.table==MOVE and permit.operation is Operation.INSERT:
            permit=replace(permit,relation_refs=permit.relation_refs|frozenset({period_ref}),
                expected_attrs=permit.expected_attrs+(('account_period_id',row.id),('source_id',source['source_id'])))
        permits.append(permit)
    permits.append(_audit('period_voucher','reverse' if original else 'create','voucher'))
    cmd._period_effect={'period_id':row.id,'source':source,'source_type':kind,'force':force,'expected_lines':expected_lines,
                        'financial_type':financial_type.value,'original_id':original.id if original else None}
    return ImpactPlan(name,scope,ImpactKind.REVERSAL if original else ImpactKind.POSTING,frozenset({day}),tuple(permits),
        frozenset({'period','voucher'}),source_refs=frozenset({RowRef(MOVE,original.id) if original else period_ref}))


def _voucher_read(cmd,db,result,scope):
    data=cmd._period_effect;row=require_period_row(db,scope.gl_ledger_id,data['period_id'],cmd.period)
    ident=result.get('voucher_id')
    if type(ident) is not int or ident<=0:return ()
    move=db.get(AccountMove,ident)
    good=bool(move and move.state=='posted' and move.ledger_id==scope.gl_ledger_id and move.account_period_id==row.id
        and move.date_l1==row.date_end and move.source_type==data['source_type'] and move.source_id==data['source']['source_id']
        and move.move_type==data['financial_type'] and move.reversed_entry_id==data['original_id']
        and bool(move.is_reversal)==bool(data['original_id']))
    lines=db.query(AccountMoveLine).filter_by(move_id=ident).all()
    actual=Counter((line.ledger_account_id,line.partner_id,line.partner_type,Decimal(str(line.debit_l2)),
                    Decimal(str(line.credit_l2))) for line in lines)
    return (ResultProof('period',RowRef(PERIOD,row.id),scope,True),ResultProof('voucher',RowRef(MOVE,ident),scope,
            move is not None,verified=good and actual==data['expected_lines']))


def _period_voucher_ref(db,scope,facts,move):
    if move is None or facts.get('account_period_id') is None:raise invalid('期间凭证缺真实期间来源')
    row=require_period_voucher_source(db,scope.gl_ledger_id,facts.get('source_type'),facts.get('source_id'),
        facts['account_period_id'],facts.get('date_l1'),original_id=facts.get('reversed_entry_id') if facts.get('is_reversal') else None)
    return RowRef(PERIOD,row.id)


def _voucher_observe(db,records,scope):
    return observe_journal_posting(db,records,scope,source_models={},source_resolvers={kind:_period_voucher_ref for kind in PERIOD_POST_SOURCES},
                                 audit_targets={'period_voucher':MOVE})


def _month_prior(cmd,db,scope):
    if cmd.force:return False
    from utils.period import validate_period
    validate_period(cmd.period)
    return is_period_closed(db,scope.account_id,period_end_date(cmd.period))


MONTH_END_IMPACT=ImpactDecl(_month_resolve,_month_read,_month_observe,read_prior=_month_prior)
PERIOD_CONTROL_IMPACT=ImpactDecl(_control_resolve,_control_read,_control_observe)
MONTH_PHASE_IMPACT=ImpactDecl(_phase_resolve,_phase_read,_observe_unwritten)
PERIOD_VOUCHER_IMPACT=ImpactDecl(_voucher_resolve,_voucher_read,_voucher_observe)
