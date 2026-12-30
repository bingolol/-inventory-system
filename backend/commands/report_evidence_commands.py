"""Exact report evidence commands: independent external originals, no financial write."""
from __future__ import annotations
from utils.dataclass_compat import dataclass
from datetime import date
from pathlib import Path
import hashlib
import json
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_report_evidence import REPORT_BYTES_IMPACT, REPORT_REVIEW_IMPACT
from models_reporting import ReportEvidence, ReportEvidenceReview, ReportReceiptClaim
from services.report_versions import load_version, report_fingerprint
from services.report_evidence import evidence_detail, load_evidence
from services.report_evidence_reader import read_evidence
from errors import BusinessError, ErrorCode
from utils.period import quarter_of_date
from schemas.report_evidence import ArchiveRecordInput, ReviewReportEvidence, DeclareReportSubmission, parse_evidence_input


def flush_evidence(db: Session) -> None:
    """统一转换并发资料或凭证归属冲突，由外层事务回滚。"""
    try:
        db.flush()
    except IntegrityError as error:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT) from error


def prepare_evidence_candidate(cmd,db):
    """Read-only exact original content/metadata and existing immutable row.
    The scope guard prepares once under its actual write lock; no caller-supplied
    extraction, status or prepared identity is accepted.
    """
    kind=type(cmd).__name__
    if kind=='AttachReportEvidence':
        version=load_version(db,cmd.account_id,cmd.version_id)
        if cmd.kind not in ('historical_report','submission_receipt','payment_receipt'):
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,data={'reason':'资料类型不支持'})
        evidence_kind=cmd.kind; content=cmd.content
        filename=Path(cmd.filename.replace(chr(92),'/')).name[:255]
        extraction=None  # local candidates only; no external success inferred
    elif kind=='DeclareReportSubmissionCommand':
        data=DeclareReportSubmission.model_validate(cmd.data)
        version=load_version(db,cmd.account_id,data.version_id)
        evidence_kind='user_declaration';content=data.model_dump_json().encode('utf-8')
        filename='用户报送声明.json'
        extraction={'declaration':data.model_dump(mode='json'),'extraction_status':'user_statement',
            'extracted_text':data.note,'candidates':[],'extraction_note':'仅为用户声明，尚无成功回执证明。'}
    elif kind=='RecordReportArchive':
        data=parse_evidence_input(ArchiveRecordInput,{'storage_location':cmd.storage_location,
            'archived_on':cmd.archived_on,'verification_result':cmd.verification_result,'note':cmd.note})
        version=load_version(db,cmd.account_id,cmd.version_id)
        if data.archived_on<date.fromisoformat(version.period_end):
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,data={'reason':'归档日期不得早于版本所属期末'})
        payload={'version_id':version.id,**data.model_dump(mode='json')}
        content=json.dumps(payload,ensure_ascii=False,sort_keys=True).encode('utf-8')
        evidence_kind='archive_record';filename='报表归档记录.json'
        extraction={'archive':payload,'extraction_status':'user_statement','extracted_text':data.note,'candidates':[],
            'extraction_note':'归档记录为人工登记的外部存储证据，不改变申报或缴款状态。'}
    elif kind=='ExportSavedReport':
        from services.report_version_export import prepare_version_export
        from services.report_template import export_template
        version,report,preview=prepare_version_export(db,cmd.account_id,cmd.version_id,cmd.template_content,cmd.template_filename)
        # Even a byte-identical prior export does not bypass today's applicable
        # formal export gate. The historical file remains independently readable.
        content=export_template(cmd.template_content,cmd.template_filename,report,cmd.expected_fingerprint,preview['gate'])
        evidence_kind='export_file';filename=f'财务报表_版本{version.id}_{version.period_end}.xls'
        extraction={'extraction_status':'verified_export','extracted_text':'','candidates':[],
            'extraction_note':'文件已回读核对，尚未报送。','snapshot_sha256':version.snapshot_sha256,
            'template_sha256':preview['template']['sha256']}
    else:
        raise RuntimeError('unknown report evidence operation')
    if report_fingerprint(version.snapshot)!=version.snapshot_sha256:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,data={'reason':'固定报表快照的原始内容与指纹不符，须核实原件'})
    digest=hashlib.sha256(content).hexdigest()
    existing=db.query(ReportEvidence).filter_by(account_id=cmd.account_id,version_id=version.id,kind=evidence_kind,sha256=digest).first()
    if existing is not None:
        if existing.content!=content or hashlib.sha256(existing.content).hexdigest()!=digest:
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT,data={'reason':'原件内容与实际校验值冲突，禁止覆盖'})
        return {'account_id':cmd.account_id,'version_id':version.id,'kind':evidence_kind,'sha256':digest,
                'content':content,'filename':existing.filename,'extraction':existing.extraction,'existing_id':existing.id}
    if extraction is None:
        extraction=read_evidence(content,filename,version.report_type)
    return {'account_id':cmd.account_id,'version_id':version.id,'kind':evidence_kind,'sha256':digest,
            'content':content,'filename':filename,'extraction':extraction,'existing_id':None}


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


def prepare_review_candidate(cmd,db):
    """Read-only exact original review, revision and claim resolution."""
    data = ReviewReportEvidence.model_validate(cmd.data)
    version = load_version(db, cmd.account_id, data.version_id)
    evidence = load_evidence(db, cmd.account_id, version.id, data.evidence_id)
    if report_fingerprint(version.snapshot)!=version.snapshot_sha256 or hashlib.sha256(evidence.content).hexdigest()!=evidence.sha256:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,data={'reason':'原件或固定报表快照的内容与原指纹不符，须核实'})
    previous = evidence_detail(db, evidence)
    if previous['revision'] != data.expected_revision:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_STALE)
    def invalid(reason):
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID, data={'reason': reason})
    if (data.period_start.isoformat(), data.period_end.isoformat()) != (version.period_start, version.period_end):
        invalid('原件所属期与所选固定版本不一致，请选择对应期间版本')
    if data.taxpayer_name != version.snapshot['taxpayer_name']:
        invalid('原件主体名称与所选版本不一致')
    if version.snapshot['taxpayer_id'] and data.taxpayer_id != version.snapshot['taxpayer_id']:
        invalid('原件税号与所选版本不一致')
    if evidence.kind == 'historical_report':
        if not data.values and not data.asset_quarters and data.tax_metrics is None:
            invalid('历史报表需要明确核对行次、季度资产或所得税金额')
        if any(value is not None for value in (data.receipt_no, data.outcome, data.occurred_on, data.amount, data.submission_kind, data.tax_kind)):
            invalid('历史报表金额核对与外部回执结果须分开登记')
    elif evidence.kind in ('submission_receipt', 'payment_receipt'):
        if not data.receipt_no or data.occurred_on is None or data.outcome is None or data.values:
            invalid('回执需明确凭证编号、实际结果日期和成功/失败，不能从上传文件推定')
        if evidence.kind == 'submission_receipt' and (data.submission_kind is None or data.amount is not None or data.tax_kind is not None):
            invalid('报送回执需明确财务报表或所得税报送范围，缴款另行登记')
        if evidence.kind == 'payment_receipt' and (data.tax_kind is None or data.amount is None or data.amount <= 0 or data.submission_kind is not None):
            invalid('缴款凭证需明确税种、正数金额和单位，不替代报送回执')
    else:
        invalid('该资料类型不支持外部回执核对')
    quarters = [row.quarter for row in data.asset_quarters]
    if len(quarters) != len(set(quarters)) or any(quarter > quarter_of_date(date.fromisoformat(version.period_end)) for quarter in quarters):
        invalid('季度重复或超出所选版本所属期')
    if evidence.kind != 'historical_report' and (data.asset_quarters or data.tax_metrics is not None):
        invalid('资产和所得税报表金额须在历史报表资料中核对，不混入回执结果')
    seen = set()
    for value in data.values:
        key = value.statement, value.line_no, value.column
        row = next((row for row in version.snapshot[value.statement] if row['line_no'] == value.line_no), None)
        allowed = ('end_amount', 'start_amount') if value.statement == 'balance_sheet' else (
            ('cumulative_amount', 'prior_amount') if version.report_type == 'annual' else ('period_amount', 'cumulative_amount'))
        if key in seen or row is None or value.column not in allowed:
            invalid('行次重复、不存在或金额列与报表期间不匹配')
        seen.add(key)
    payload = data.model_dump(mode='json', exclude={'version_id', 'evidence_id', 'expected_revision'})
    payload['identity_warning'] = '本地版本未记录税号，当前按人工核对的主体名称关联，税号档案仍待补充。' if not version.snapshot['taxpayer_id'] else ''
    claim_values = None
    if evidence.kind in ('submission_receipt', 'payment_receipt'):
        scope = data.submission_kind if evidence.kind == 'submission_receipt' else data.tax_kind
        claim = db.query(ReportReceiptClaim).filter_by(account_id=cmd.account_id, version_id=version.id,
            kind=evidence.kind, scope=scope, receipt_no=data.receipt_no).first()
        if claim and claim.evidence_id != evidence.id:
            invalid('凭证编号已归属其他原件，请更正原资料的核对记录，不转移或重复计算')
        if claim is None:
            claim_values = dict(account_id=cmd.account_id, version_id=version.id, evidence_id=evidence.id,
                kind=evidence.kind, scope=scope, receipt_no=data.receipt_no)
    return dict(version_id=version.id,evidence_id=evidence.id,revision=data.expected_revision+1,payload=payload,claim=claim_values)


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
