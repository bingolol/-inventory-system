"""Exact report evidence commands: independent external originals, no financial write."""
from __future__ import annotations
from services.report_write_facts import prepare_evidence_candidate, prepare_review_candidate
from utils.dataclass_compat import dataclass
from datetime import date
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_report_evidence import REPORT_BYTES_IMPACT, REPORT_REVIEW_IMPACT
from models_reporting import ReportEvidence, ReportEvidenceReview, ReportReceiptClaim
from services.report_evidence import evidence_detail, load_evidence
from errors import BusinessError, ErrorCode
from schemas.report_evidence import ReviewReportEvidence, DeclareReportSubmission


def flush_evidence(db: Session) -> None:
    """统一转换并发资料或凭证归属冲突，由外层事务回滚。"""
    try:
        db.flush()
    except IntegrityError as error:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT) from error




def _candidate(cmd,db):
    # Source preparation is assigned solely by the effect resolver in the locked
    # dispatch frame, never by command input. Direct handler helpers remain pure.
    return getattr(cmd,'_report_candidate',None) or prepare_evidence_candidate(cmd,db)


def _evidence_key(cmd,db):
    data=_candidate(cmd,db)
    return (cmd.account_id,data['version_id'],data['kind'],data['sha256'])


def _result(row,cmd,db):
    if type(cmd).__name__!='ExportSavedReport':return evidence_detail(db,row)
    return {'version_id':row.version_id,'evidence_id':row.id,'filename':row.filename,'sha256':row.sha256,
        'content':row.content,'download_url':f'/api/report-versions/{row.version_id}/evidence/{row.id}/file'}


def _replay(cmd,db):
    data=_candidate(cmd,db)
    if data['existing_id'] is None:return None
    row=load_evidence(db,cmd.account_id,data['version_id'],data['existing_id'])
    if row.kind!=data['kind'] or row.content!=data['content'] or row.sha256!=data['sha256']:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT)
    return _result(row,cmd,db)


def _validate_candidate(cmd,db):
    _candidate(cmd,db)


def _new_bytes_audit(cmd,db,result):
    identity=result.get('evidence_id',result.get('id'))
    return (AuditRecord('create','report_evidence',identity,'保存固定版本资料原件；不声称外部受理或缴清',
                        business_source={'version_id':result['version_id'],'sha256':result['sha256']}),)


def _bytes_contract():
    return CommandContract(validation=(ValidationCheck('actual_same_version_and_original_content',_validate_candidate),),
        idempotency=IdempotencyDecl(_evidence_key,'永久授权账本+固定版本ID+资料类型+原始字节SHA256；不可覆盖同一原件'),
        audit=_new_bytes_audit,impact=REPORT_BYTES_IMPACT)


def _save_new(cmd,db):
    data=_candidate(cmd,db)
    if data['existing_id'] is not None:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT)
    row=ReportEvidence(**{key:value for key,value in data.items() if key!='existing_id'})
    db.add(row);flush_evidence(db)
    return _result(row,cmd,db)


@dataclass(kw_only=True)
class AttachReportEvidence(Command):
    business_date_field=NO_BUSINESS_DATE  # only immutable external evidence, no posting
    version_id:int=0
    kind:str=''
    filename:str=''
    content:bytes
    contract=_bytes_contract()
    def replay_if_already_applied(self,db):
        return _replay(self,db)


@register(AttachReportEvidence)
class AttachReportEvidenceHandler(CommandHandler):
    def handle(self,cmd,db):
        return _save_new(cmd,db)




def _review_candidate(cmd,db):
    return getattr(cmd,'_report_review',None) or prepare_review_candidate(cmd,db)


def _validate_review(cmd,db):
    _review_candidate(cmd,db)


def _review_audit(cmd,db,result):
    return (AuditRecord('update','report_evidence',result['id'],'追加原件核对版本，保留历史核对与原件',
        business_source={'version_id':result['version_id'],'review_id':result['review_id'],'revision':result['revision']}),)


@dataclass
class ReviewReportEvidenceCommand(Command):
    business_date_field=NO_BUSINESS_DATE  # only evidence associated with its immutable version
    data:ReviewReportEvidence=None
    contract=CommandContract(validation=(ValidationCheck('actual_same_original_next_revision_and_claim',_validate_review),),
        audit=_review_audit,impact=REPORT_REVIEW_IMPACT)


@register(ReviewReportEvidenceCommand)
class ReviewReportEvidenceHandler(CommandHandler):
    def handle(self,cmd,db):
        candidate=_review_candidate(cmd,db)
        evidence=load_evidence(db,cmd.account_id,candidate['version_id'],candidate['evidence_id'])
        if candidate['claim'] is not None:
            db.add(ReportReceiptClaim(**candidate['claim']))
        review=ReportEvidenceReview(account_id=cmd.account_id,evidence_id=evidence.id,
            revision=candidate['revision'],payload=candidate['payload'])
        db.add(review)
        try: db.flush()
        except IntegrityError as error:
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_STALE) from error
        return evidence_detail(db,evidence)


@dataclass
class DeclareReportSubmissionCommand(Command):
    business_date_field=NO_BUSINESS_DATE  # user-declared evidence is not agency submission
    data:DeclareReportSubmission=None
    contract=_bytes_contract()
    def replay_if_already_applied(self,db):
        return _replay(self,db)


@register(DeclareReportSubmissionCommand)
class DeclareReportSubmissionHandler(CommandHandler):
    def handle(self,cmd,db):
        return _save_new(cmd,db)


@dataclass
class RecordReportArchive(Command):
    business_date_field=NO_BUSINESS_DATE  # archival evidence only
    version_id:int=0
    storage_location:str=''
    archived_on:date|None=None
    verification_result:str=''
    note:str=''
    contract=_bytes_contract()
    def replay_if_already_applied(self,db):
        return _replay(self,db)


@register(RecordReportArchive)
class RecordReportArchiveHandler(CommandHandler):
    def handle(self,cmd,db):
        return _save_new(cmd,db)


@dataclass(kw_only=True)
class ExportSavedReport(Command):
    business_date_field=NO_BUSINESS_DATE  # immutable version file; actual current same-period gate required
    version_id:int=0
    template_content:bytes
    template_filename:str=''
    expected_fingerprint:str=''
    contract=_bytes_contract()
    def replay_if_already_applied(self,db):
        return _replay(self,db)


@register(ExportSavedReport)
class ExportSavedReportHandler(CommandHandler):
    def handle(self,cmd,db):
        return _save_new(cmd,db)
