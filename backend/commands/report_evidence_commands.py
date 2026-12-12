"""原件登记与人工核对命令，均不写会计分录。"""
from __future__ import annotations

from utils.dataclass_compat import dataclass
from datetime import date
from pathlib import Path
import hashlib
import json
from sqlalchemy.orm import Session

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from models_reporting import ReportEvidence, ReportEvidenceReview, ReportReceiptClaim
from services.report_versions import load_version
from services.report_evidence import evidence_detail, load_evidence
from services.report_evidence_reader import read_evidence
from errors import BusinessError, ErrorCode
from utils.period import quarter_of_date
from events import emit
from schemas.report_evidence import ArchiveRecordInput, ReviewReportEvidence, DeclareReportSubmission, parse_evidence_input
from sqlalchemy.exc import IntegrityError


def flush_evidence(db: Session) -> None:
    """统一转换并发资料或凭证归属冲突，由外层事务回滚，不泄露数据库异常。"""
    try:
        db.flush()
    except IntegrityError as error:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_CONFLICT) from error


@dataclass(kw_only=True)
class AttachReportEvidence(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    version_id: int = 0
    kind: str = ''
    filename: str = ''
    content: bytes


@register(AttachReportEvidence)
class AttachReportEvidenceHandler(CommandHandler):
    def handle(self, cmd: AttachReportEvidence, db: Session) -> dict:
        """保存原件与本机提取候选；同版本同类型相同字节返回原记录。"""
        version = load_version(db, cmd.account_id, cmd.version_id)
        if cmd.kind not in ('historical_report', 'submission_receipt', 'payment_receipt'):
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID, data={'reason': '资料类型不支持'})
        digest = hashlib.sha256(cmd.content).hexdigest()
        existing = db.query(ReportEvidence).filter_by(account_id=cmd.account_id, version_id=cmd.version_id,
            kind=cmd.kind, sha256=digest).first()
        if existing:
            return evidence_detail(db, existing)
        filename = Path(cmd.filename.replace('\\', '/')).name[:255]
        extraction = read_evidence(cmd.content, filename, version.report_type)
        evidence = ReportEvidence(account_id=cmd.account_id, version_id=cmd.version_id, kind=cmd.kind,
            filename=filename, content=cmd.content, sha256=digest, extraction=extraction)
        db.add(evidence)
        flush_evidence(db)
        import handlers  # noqa: F401  确保事件订阅者在独立进程内注册一次
        emit('report_evidence.changed', entity_id=evidence.id, db=db, account_id=cmd.account_id,
             operator=cmd.operator, log_detail='登记报表原件，尚未核对外部结果')
        return evidence_detail(db, evidence)


@dataclass
class ReviewReportEvidenceCommand(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReviewReportEvidence = None


@register(ReviewReportEvidenceCommand)
class ReviewReportEvidenceHandler(CommandHandler):
    def handle(self, cmd: ReviewReportEvidenceCommand, db: Session) -> dict:
        """校验版本归属后追加人工核对，不覆盖旧核对或原件。"""
        data = ReviewReportEvidence.model_validate(cmd.data)
        version = load_version(db, cmd.account_id, data.version_id)
        evidence = load_evidence(db, cmd.account_id, version.id, data.evidence_id)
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
        review = ReportEvidenceReview(account_id=cmd.account_id, evidence_id=evidence.id,
            revision=data.expected_revision + 1, payload=payload)
        if evidence.kind in ('submission_receipt', 'payment_receipt'):
            scope = data.submission_kind if evidence.kind == 'submission_receipt' else data.tax_kind
            claim = db.query(ReportReceiptClaim).filter_by(account_id=cmd.account_id, version_id=version.id,
                kind=evidence.kind, scope=scope, receipt_no=data.receipt_no).first()
            if claim and claim.evidence_id != evidence.id:
                invalid('凭证编号已归属其他原件，请更正原资料的核对记录，不转移或重复计算')
            if claim is None:
                db.add(ReportReceiptClaim(account_id=cmd.account_id, version_id=version.id, evidence_id=evidence.id,
                    kind=evidence.kind, scope=scope, receipt_no=data.receipt_no))
        db.add(review)
        try:
            db.flush()
        except IntegrityError as error:
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_STALE) from error
        import handlers  # noqa: F401  确保事件订阅者在独立进程内注册一次
        emit('report_evidence.changed', entity_id=evidence.id, db=db, account_id=cmd.account_id,
             operator=cmd.operator, log_action='update', log_detail='追加原件核对版本，保留历史核对与原件')
        return evidence_detail(db, evidence)


@dataclass
class DeclareReportSubmissionCommand(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: DeclareReportSubmission = None


@register(DeclareReportSubmissionCommand)
class DeclareReportSubmissionHandler(CommandHandler):
    def handle(self, cmd: DeclareReportSubmissionCommand, db: Session) -> dict:
        """保存用户明确报送声明，与外部成功回执区别记录。"""
        data = DeclareReportSubmission.model_validate(cmd.data)
        load_version(db, cmd.account_id, data.version_id)
        content = data.model_dump_json().encode('utf-8')
        digest = hashlib.sha256(content).hexdigest()
        existing = db.query(ReportEvidence).filter_by(account_id=cmd.account_id, version_id=data.version_id,
            kind='user_declaration', sha256=digest).first()
        if existing:
            return evidence_detail(db, existing)
        row = ReportEvidence(account_id=cmd.account_id, version_id=data.version_id, kind='user_declaration',
            filename='用户报送声明.json', content=content, sha256=digest, extraction={'declaration': data.model_dump(mode='json'),
                'extraction_status': 'user_statement', 'extracted_text': data.note, 'candidates': [],
                'extraction_note': '仅为用户声明，尚无成功回执证明。'})
        db.add(row)
        flush_evidence(db)
        import handlers  # noqa: F401  确保事件订阅者在独立进程内注册一次
        emit('report_evidence.changed', entity_id=row.id, db=db, account_id=cmd.account_id,
             operator=cmd.operator, log_detail='记录用户报送声明，尚不证明外部成功')
        return evidence_detail(db, row)


@dataclass
class RecordReportArchive(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    version_id: int = 0
    storage_location: str = ''
    archived_on: date | None = None
    verification_result: str = ''
    note: str = ''


@register(RecordReportArchive)
class RecordReportArchiveHandler(CommandHandler):
    def handle(self, cmd: RecordReportArchive, db: Session) -> dict:
        """登记归档证据；只保存外部存储事实，不改变申报或缴款状态。"""
        data = parse_evidence_input(ArchiveRecordInput, {'storage_location': cmd.storage_location,
            'archived_on': cmd.archived_on, 'verification_result': cmd.verification_result, 'note': cmd.note})
        version = load_version(db, cmd.account_id, cmd.version_id)
        if data.archived_on < date.fromisoformat(version.period_end):
            raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,
                data={'reason': '归档日期不得早于版本所属期末'})
        payload = {'version_id': version.id, **data.model_dump(mode='json')}
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')
        digest = hashlib.sha256(content).hexdigest()
        existing = db.query(ReportEvidence).filter_by(account_id=cmd.account_id, version_id=version.id,
            kind='archive_record', sha256=digest).first()
        if existing:
            return evidence_detail(db, existing)
        row = ReportEvidence(account_id=cmd.account_id, version_id=version.id, kind='archive_record',
            filename='报表归档记录.json', content=content, sha256=digest,
            extraction={'archive': payload, 'extraction_status': 'user_statement',
                'extracted_text': data.note, 'candidates': [],
                'extraction_note': '归档记录为人工登记的外部存储证据，不改变申报或缴款状态。'})
        db.add(row)
        flush_evidence(db)
        import handlers  # noqa: F401  确保事件订阅者在独立进程内注册一次
        emit('report_evidence.changed', entity_id=row.id, db=db, account_id=cmd.account_id,
             operator=cmd.operator, log_detail='登记报表归档证据，不改变申报或缴款状态')
        return evidence_detail(db, row)


@dataclass(kw_only=True)
class ExportSavedReport(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    version_id: int = 0
    template_content: bytes
    template_filename: str = ''
    expected_fingerprint: str = ''


@register(ExportSavedReport)
class ExportSavedReportHandler(CommandHandler):
    def handle(self, cmd: ExportSavedReport, db: Session) -> dict:
        """导出回读成功后保存文件与固定版本关联，不记录外部报送成功。"""
        from services.report_version_export import prepare_version_export
        from services.report_template import export_template
        version, report, preview = prepare_version_export(db, cmd.account_id, cmd.version_id,
            cmd.template_content, cmd.template_filename)
        content = export_template(cmd.template_content, cmd.template_filename, report, cmd.expected_fingerprint)
        digest = hashlib.sha256(content).hexdigest()
        row = db.query(ReportEvidence).filter_by(account_id=cmd.account_id, version_id=version.id, kind='export_file', sha256=digest).first()
        if row is None:
            row = ReportEvidence(account_id=cmd.account_id, version_id=version.id, kind='export_file',
                filename=f'财务报表_版本{version.id}_{version.period_end}.xls', content=content, sha256=digest,
                extraction={'extraction_status': 'verified_export', 'extracted_text': '', 'candidates': [],
                    'extraction_note': '文件已回读核对，尚未报送。', 'snapshot_sha256': version.snapshot_sha256,
                    'template_sha256': preview['template']['sha256']})
            db.add(row)
            flush_evidence(db)
            import handlers  # noqa: F401  确保事件订阅者在独立进程内注册一次
            emit('report_evidence.changed', entity_id=row.id, db=db, account_id=cmd.account_id,
                 operator=cmd.operator, log_detail='保存固定版本导出文件，已回读核对，尚未报送')
        return {'version_id': version.id, 'evidence_id': row.id, 'filename': row.filename,
            'sha256': digest, 'content': content,
            'download_url': f'/api/report-versions/{version.id}/evidence/{row.id}/file'}
