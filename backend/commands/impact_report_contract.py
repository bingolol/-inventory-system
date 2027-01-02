"""Exact non-posting report warning/baseline/explanation/anchor/precheck contracts."""
from collections import Counter

from sqlalchemy import select

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from models_reporting import ReportWarning,ReportBaselineDecision,ReportExplanationDraft,ReportSourceLink,ReportVersion
from models_todos import TodoDecision
from services import report_contract as rc, report_precheck as rp
from services.report_input_source import validate_input_source

W=ReportWarning.__tablename__
B=ReportBaselineDecision.__tablename__
E=ReportExplanationDraft.__tablename__
L=ReportSourceLink.__tablename__
V=ReportVersion.__tablename__
D=TodoDecision.__tablename__
MODELS={W:ReportWarning,B:ReportBaselineDecision,E:ReportExplanationDraft,L:ReportSourceLink,V:ReportVersion,D:TodoDecision}
ENTITY={"report_warning":W,"report_baseline":B,"report_explanation":E,"report_version":V}
REASON="报表证据、决定及草稿不是过账：不得改总账、资金、税额、原始业务或不可覆盖原版本"


def _bad(detail):
    raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":detail})


def _owned(db,scope,table,identity):
    return db.query(MODELS[table]).filter_by(account_id=scope.account_id,id=identity).first()


def _ref(table,row):return RowRef(table,row.id)


def _audit(permits,name,entity,operation,*,row=None,slot=None,required=True):
    permits.append(WritePermit(name,"operation_logs",Operation.INSERT,WriteRole.AUDIT,
        relation_refs=frozenset({row}) if row else frozenset(),relation_slots=(slot,) if slot else (),
        expected_attrs=(("entity_type",entity),("operation",operation)),min_count=int(required),max_count=1))


def _links(db,scope,permits,slot,target_type,refs):
    specs=[]
    for ref in refs or ():
        source=validate_input_source(db,scope.account_id,ref)
        specs.append((("target_type",target_type),("source_type",source.source_type),
            ("source_id",str(source.source_id)),("role",ref.role),
            ("amount",rc.normalize_amount(ref.amount,"元") if ref.amount is not None else None),
            ("period",ref.period),("as_of",ref.as_of),("verification",ref.verification),("note",ref.note)))
    for i,(attrs,count) in enumerate(Counter(specs).items()):
        permits.append(WritePermit(f"link_{slot}_{i}",L,Operation.INSERT,WriteRole.EVIDENCE,
            relation_slots=(slot,),expected_attrs=attrs,min_count=count,max_count=count))


def _warn_attrs(anchor,fp,report_type,source):
    return (("anchor_key",anchor),("fingerprint",fp),("report_type",report_type),("source",source))


def _warn_create(permits,slot,attrs,*,version=None):
    permits.append(WritePermit("new_"+slot,W,Operation.INSERT,WriteRole.EVIDENCE,result_slot=slot,
        relation_refs=frozenset({_ref(V,version)}) if version else frozenset(),expected_attrs=attrs,min_count=1,max_count=1))


def _warn_update(permits,slot,attrs,fields,count,*,row=None,version=None):
    permits.append(WritePermit("update_"+slot,W,Operation.UPDATE,WriteRole.EVIDENCE,
        row_refs=frozenset({_ref(W,row)}) if row else frozenset(),row_slot=None if row else slot,
        relation_refs=frozenset({_ref(V,version)}) if version else frozenset(),
        fields=frozenset(fields),expected_attrs=attrs,min_count=count,max_count=count))


def _plan(cmd,db,scope):
    name=type(cmd).__name__;data=cmd.data
    permits=[];slots=set()
    if name=="ImportReportWarnings":
        version,anchor,prepared,_invalid=rc.prepare_warning_import(db,scope.account_id,data)
        grouped={}
        for entry in prepared:grouped.setdefault(entry[4],[]).append(entry)
        first_new=first_existing=None
        for fp,entries in grouped.items():
            slot="warning:"+fp;slots.add(slot)
            old=db.query(ReportWarning).filter_by(account_id=scope.account_id,anchor_key=anchor,fingerprint=fp).first()
            attrs=_warn_attrs(anchor,fp,data.report_type,data.source)
            if old is None:
                if first_new is None:first_new=slot
                _,item,current,expected,_=entries[0]
                _warn_create(permits,slot,attrs+(("row_code",item.row_code),("column_code",item.column_code),
                    ("current_value",current),("expected_value",expected),("status","open"),("category",item.category)),version=version)
                _links(db,scope,permits,slot,"warning",item.source_links)
            elif first_existing is None:first_existing=slot
            count=len(entries)-int(old is None)
            if count:
                _warn_update(permits,slot,attrs,("source_text","source_url","source_date","last_seen_at","seen_count","version_id"),
                    count,row=old)
        target=first_new or first_existing
        if target:_audit(permits,"import_audit","report_warning","create" if first_new else "update",slot=target)
    elif name=="DecideReportWarning":
        row=rc.load_warning(db,scope.account_id,data.warning_id); slots.update(("warning","decision"))
        if row.fingerprint is None or rc.warning_decision_fingerprint(row)!=data.expected_fingerprint:
            raise BusinessError(code=ErrorCode.TODO_STALE)
        task=rc.warning_task_key(row.id)
        if rc.current_revision(db,scope.account_id,task)!=data.expected_revision:
            raise BusinessError(code=ErrorCode.TODO_STALE)
        expected_status="resolved" if data.decision=="resolve" else "waived" if data.decision=="waive" else "decided"
        expected_category=data.decision if data.decision in rc.CATEGORY_VALUES else row.category
        if expected_status!=row.status or expected_category!=row.category:
            permits.append(WritePermit("decide_warning",W,Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({_ref(W,row)}),
                fields=frozenset({"status","category"}),expected_attrs=(("status",expected_status),("category",expected_category)),
                min_count=1,max_count=1))
        permits.append(WritePermit("decision_append",D,Operation.INSERT,WriteRole.EVIDENCE,result_slot="decision",
            relation_slots=("warning",),expected_attrs=(("task_key",task),("revision",data.expected_revision+1),
                ("fingerprint",data.expected_fingerprint),("operator",cmd.operator),
                ("decision",data.decision),("reason",data.reason)),
            min_count=1,max_count=1))
        _links(db,scope,permits,"warning","warning",data.evidence_refs)
        _audit(permits,"decision_audit","report_warning","update",slot="warning")
    elif name=="CreateReportBaseline":
        version=rc.load_version(db,scope.account_id,data.baseline_version_id)
        slots.add("baseline")
        refs={_ref(V,version)}
        if data.supersedes_id is not None:
            old=rc._load_baseline(db,scope.account_id,data.supersedes_id);refs.add(_ref(B,old))
            permits.append(WritePermit("supersede_prior",B,Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({_ref(B,old)}),
                fields=frozenset({"status"}),expected_attrs=(("status","superseded"),),min_count=1,max_count=1))
        permits.append(WritePermit("append_baseline",B,Operation.INSERT,WriteRole.EVIDENCE,result_slot="baseline",
            relation_refs=frozenset(refs),expected_attrs=(("baseline_version_id",version.id),("period",version.period_end),
                ("baseline_source",data.baseline_source),("decision_type",data.decision_type),("scope",data.scope),("status","active")),
            min_count=1,max_count=1))
        _links(db,scope,permits,"baseline","baseline",data.evidence_refs);_audit(permits,"baseline_audit","report_baseline","create",slot="baseline")
    elif name=="CreateReportExplanation":
        anchor,version_id,target,revision,old=rc.prepare_explanation(db,scope.account_id,data)
        slots.add("explanation")
        refs=set()
        for table,identity in ((V,version_id),(W,data.warning_id),(B,data.baseline_decision_id),(E,data.supersedes_id)):
            if identity is not None:refs.add(RowRef(table,identity))
        if old is not None and old.status=="draft":
            permits.append(WritePermit("archive_prior",E,Operation.UPDATE,WriteRole.EVIDENCE,
                row_refs=frozenset({_ref(E,old)}),fields=frozenset({"status"}),
                expected_attrs=(("status","archived"),),min_count=1,max_count=1))
        permits.append(WritePermit("new_explanation",E,Operation.INSERT,WriteRole.EVIDENCE,result_slot="explanation",
            relation_refs=frozenset(refs),expected_attrs=(("anchor_key",anchor),("target_key",target),
                ("status","draft"),("revision",revision),("title",data.title),("body_markdown",data.body_markdown),
                ("body_plain",data.body_plain),("created_by",cmd.operator)),min_count=1,max_count=1))
        _links(db,scope,permits,"explanation","explanation",data.source_refs);_audit(permits,"explanation_audit","report_explanation","create",slot="explanation")
    elif name in ("UpdateReportExplanation","ConfirmReportExplanation","ArchiveReportExplanation"):
        row=rc._load_explanation(db,scope.account_id,data.explanation_id);slots.add("explanation")
        if name=="UpdateReportExplanation":
            updates={field:getattr(data,field) for field in ("title","body_markdown","body_plain") if getattr(data,field) is not None and getattr(data,field)!=getattr(row,field)}
            if updates:updates["revision"]=row.revision+1
            fields=frozenset(updates)
            attrs=tuple(updates.items())
        elif name=="ConfirmReportExplanation":
            rc.require_confirmable_explanation(db,scope.account_id,row.id,data.expected_revision)
            fields=frozenset({"status","confirmed_at"});attrs=(("status","confirmed"),)
        else:
            fields=frozenset({"status"}) if row.status!="archived" else frozenset();attrs=(("status","archived"),)
        if fields:
            permits.append(WritePermit("explanation_change",E,Operation.UPDATE,WriteRole.EVIDENCE,row_refs=frozenset({_ref(E,row)}),
                fields=fields,expected_attrs=attrs,min_count=1,max_count=1))
            _audit(permits,"explanation_audit","report_explanation","update",slot="explanation")
    elif name=="BindReportAnchor":
        version=rc.load_version(db,scope.account_id,data.version_id);slots.add("version")
        anchor=rc.anchor_key(version.report_type,version.period_start,version.period_end)
        count=0
        for table,model,status in ((W,ReportWarning,"open"),(E,ReportExplanationDraft,"draft")):
            rows=db.query(model).filter_by(account_id=scope.account_id,anchor_key=anchor,version_id=None,status=status).all()
            for row in rows:
                permits.append(WritePermit(f"bind_{table}_{row.id}",table,Operation.UPDATE,WriteRole.EVIDENCE,
                    row_refs=frozenset({_ref(table,row)}),relation_slots=("version",),
                    fields=frozenset({"version_id"}),expected_attrs=(("version_id",version.id),("anchor_key",anchor)),
                    min_count=1,max_count=1));count+=1
        if count:_audit(permits,"bind_audit","report_version","update",slot="version")
    elif name=="RefreshReportPrecheck":
        report,version,anchor,_prior,checks,warnings=rp.prepare_refresh_precheck(db,scope.account_id,
            version_id=data.version_id,anchor=data.anchor_key)
        first=None;closed_first=None
        for check in checks:
            key=(check["check_code"],check["line_code"],check["column"]);old=warnings.get(key)
            if check["level"]=="passed":
                if old is not None and old.status not in ("resolved","waived"):
                    permits.append(WritePermit(f"close_{old.id}",W,Operation.UPDATE,WriteRole.EVIDENCE,
                        row_refs=frozenset({_ref(W,old)}),fields=frozenset({"status","source_text","last_seen_at"}),
                        expected_attrs=(("status","resolved"),("anchor_key",anchor)),min_count=1,max_count=1))
                    if closed_first is None or old.id<closed_first.id:closed_first=_ref(W,old)
                continue
            fp=rc.internal_warning_fingerprint(scope.account_id,anchor,report["report_type"],key[1],key[2],key[0])
            slot="warning:"+fp;slots.add(slot)
            attrs=_warn_attrs(anchor,fp,report["report_type"],"internal_check")
            attrs+=(("current_value",rc.normalize_amount(check["current_value"],"元")),
                    ("expected_value",rc.normalize_amount(check["expected_value"],"元")))
            if old is None:_warn_create(permits,slot,attrs,version=version)
            else:_warn_update(permits,slot,attrs,("current_value","expected_value","source_text","last_seen_at","seen_count",
                "check_code","version_id","status","category"),1,row=old)
            if first is None:first=slot
        if first:_audit(permits,"refresh_audit","report_warning","update",slot=first)
        elif closed_first:_audit(permits,"refresh_audit","report_warning","update",row=closed_first)
    else:_bad("未知报表写命令")
    return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),frozenset(slots),
                      no_financial_effect_reason=REASON)


def _read(cmd,db,result,scope):
    name=type(cmd).__name__;data=cmd.data
    if name in ("ImportReportWarnings","RefreshReportPrecheck"):
        ids=(list(result["created"])+[item["warning_id"] for item in result["duplicates"]]
             if name=="ImportReportWarnings" else result["warning_ids"])
        rows=[_owned(db,scope,W,identity) for identity in dict.fromkeys(ids)]
        return tuple(ResultProof("warning:"+row.fingerprint,_ref(W,row),scope,True) for row in rows if row is not None)
    if name=="DecideReportWarning":
        row=_owned(db,scope,W,result["warning"]["id"])
        decision=db.query(TodoDecision).filter_by(account_id=scope.account_id,task_key=rc.warning_task_key(data.warning_id),
            revision=result["decision_revision"],fingerprint=data.expected_fingerprint).first()
        proofs=[]
        if row is not None:proofs.append(ResultProof("warning",_ref(W,row),scope,True,row.id==data.warning_id))
        if decision is not None:proofs.append(ResultProof("decision",_ref(D,decision),scope,True,
            decision.payload.get("decision")==data.decision))
        return tuple(proofs)
    table,slot=(B,"baseline") if name=="CreateReportBaseline" else (V,"version") if name=="BindReportAnchor" else (E,"explanation")
    row=_owned(db,scope,table,result["version_id"] if table==V else result["id"])
    return (ResultProof(slot,_ref(table,row),scope,True),) if row is not None else ()


def _observe(db,records,scope):
    writes,errors=[],[]
    for r in records:
        table,identity,op=r.get("table"),r.get("row_id"),r.get("operation")
        if not table or type(identity) is not int or identity<=0 or op not in ("insert","update","delete"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        row=RowRef(table,identity);before=r.get("before",{});facts=r.get("after",{}) or before
        if facts.get("account_id")!=scope.account_id or (op!="insert" and before.get("account_id")!=scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        role=WriteRole.EVIDENCE;related=set();attrs=dict(facts)
        if table in (W,B,E):
            for other,field in ((V,"version_id"),(V,"baseline_version_id"),(W,"warning_id"),
                                (B,"baseline_decision_id"),(table,"supersedes_id")):
                other_id=facts.get(field)
                if other_id is not None:
                    actual=_owned(db,scope,other,other_id)
                    if actual is None:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
                    related.add(_ref(other,actual))
        elif table==L and op=="insert":
            typ=facts.get("target_type");expected={"warning":W,"baseline":B,"explanation":E}.get(typ)
            if not expected:
                errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
            # New explanation/baseline/warning IDs only exist after insert.
            # Read the actual same-transaction target locator from its scoped
            # physical link row, then resolve the exact canonical target.
            link_table=ReportSourceLink.__table__
            key=db.connection().execute(select(link_table.c.target_key).where(
                link_table.c.id==identity,link_table.c.account_id==scope.account_id,
                link_table.c.target_type==typ)).scalar_one_or_none()
            prefix=typ+":"
            suffix=key[len(prefix):] if isinstance(key,str) and key.startswith(prefix) else ""
            if not suffix.isascii() or not suffix.isdecimal() or int(suffix)<=0 or key!=f"{typ}:{int(suffix)}":
                errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
            target=_owned(db,scope,expected,int(suffix))
            if target is None:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            related.add(_ref(expected,target))
        elif table==D and op=="insert":
            key=str(facts.get("task_key") or "");prefix=rc.warning_task_key(0).rsplit(":",1)[0]+":"
            if not key.startswith(prefix) or not key.rsplit(":",1)[-1].isdigit():
                errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
            target=_owned(db,scope,W,int(key.rsplit(":",1)[-1]))
            if target is None:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            related.add(_ref(W,target))
            # decision/reason are JSON fields, not mapped columns named by the
            # permit. Read actual committed-to-this-transaction row bytes by
            # the observed PK, ledger and task key, never the request or ORM cache.
            decision_table=TodoDecision.__table__
            payload=db.connection().execute(select(decision_table.c.payload).where(
                decision_table.c.id==identity,decision_table.c.account_id==scope.account_id,
                decision_table.c.task_key==key)).scalar_one_or_none()
            if not isinstance(payload,dict) or not isinstance(payload.get("decision"),str) or not isinstance(payload.get("reason"),str):
                errors.append(ImpactViolation("UNOBSERVED_WRITE",table,row));continue
            attrs["decision"]=payload["decision"];attrs["reason"]=payload["reason"]
        elif table=="operation_logs" and op=="insert":
            target_table=ENTITY.get(facts.get("entity_type"));target_id=facts.get("entity_id")
            target=_owned(db,scope,target_table,target_id) if target_table else None
            if target is None:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
            related.add(_ref(target_table,target));role=WriteRole.AUDIT
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,changed_fields=r["changed_fields"],
            related=frozenset(related),attributes=tuple(attrs.items())))
    return tuple(writes),tuple(errors)


REPORT_CONTRACT_IMPACT=ImpactDecl(_plan,_read,_observe)
