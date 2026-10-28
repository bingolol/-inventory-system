"""报表版本查询和保存入口。"""
from fastapi import APIRouter, Depends, Query, UploadFile, File, Form
from fastapi.responses import Response
from urllib.parse import quote
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.report_evidence_commands import (AttachReportEvidence, ReviewReportEvidenceCommand,
    DeclareReportSubmissionCommand, ExportSavedReport, RecordReportArchive)
from schemas.report_evidence import ReviewReportEvidence, DeclareReportSubmission, ArchiveRecordInput
from services.report_evidence_reader import MAX_EVIDENCE_BYTES
from services.report_evidence import load_evidence
from uow import unit_of_work
from database import get_db
from commands.report_version_commands import SaveReportVersion
from schemas.report_version import ReportVersionCreate
from services.report_versions import version_detail
from models_reporting import ReportVersion
from routers._commands import dispatch_endpoint

router = APIRouter()


router.add_api_route('', dispatch_endpoint(SaveReportVersion, ReportVersionCreate), methods=['POST'])
router.add_api_route('/evidence/review', dispatch_endpoint(ReviewReportEvidenceCommand, ReviewReportEvidence), methods=['POST'])
router.add_api_route('/declaration', dispatch_endpoint(DeclareReportSubmissionCommand, DeclareReportSubmission), methods=['POST'])


@router.get('')
def list_versions(limit: int = Query(20, ge=1, le=100), account_id: int = Depends(get_account_id),
                  db: Session = Depends(get_db)) -> dict:
    """列出当前账本已保存版本及实时过期状态。"""
    rows = db.query(ReportVersion).filter_by(account_id=account_id).order_by(ReportVersion.id.desc()).limit(limit).all()
    return {'items': [version_detail(db, account_id, row.id) for row in rows]}


@router.get('/{version_id}')
def get_version(version_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    """重读原快照及当前差异，不修改版本。"""
    return version_detail(db, account_id, version_id)


@router.get('/{version_id}/status')
def get_version_status(version_id: int, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    """只读返回六态状态链与入账/归档依据，不写状态列。"""
    detail = version_detail(db, account_id, version_id)
    return {'version_id': version_id, 'status_chain': detail['status_chain'],
        'external_status_text': detail['external_status_text'],
        'submission_status': detail['submission_status'],
        'income_tax_submission_status': detail['income_tax_submission_status'],
        'payment_status': detail['payment_status'],
        'posted_status': detail['posted_status'], 'posted_moves': detail['posted_moves'],
        'tax_due': detail['tax_due'], 'posting_note': detail['posting_note'],
        'archive_status': detail['archive_status'], 'archive_records': detail['archive_records'],
        'archive_note': detail['archive_note']}


@router.post('/{version_id}/archive')
def record_archive(version_id: int, body: ArchiveRecordInput, account_id: int = Depends(get_account_id),
                   operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    """登记归档证据（存储位置、日期、核对结果），不改变申报或缴款状态。"""
    with unit_of_work(db):
        return dispatch(RecordReportArchive(account_id=account_id, operator=operator, version_id=version_id,
            storage_location=body.storage_location, archived_on=body.archived_on,
            verification_result=body.verification_result, note=body.note), db)


@router.post('/{version_id}/evidence')
async def upload_evidence(version_id: int, kind: str = Form(...), file: UploadFile = File(...),
                          account_id: int = Depends(get_account_id), operator: str = Depends(get_operator),
                          db: Session = Depends(get_db)) -> dict:
    """有界读取原件字节后交命令登记，原件不进入发票入账流程。"""
    content = await file.read(MAX_EVIDENCE_BYTES + 1)
    with unit_of_work(db):
        return dispatch(AttachReportEvidence(account_id=account_id, operator=operator, version_id=version_id,
            kind=kind, filename=file.filename or '', content=content), db)


@router.get('/{version_id}/evidence/{evidence_id}/file')
def download_evidence(version_id: int, evidence_id: int, account_id: int = Depends(get_account_id),
                      db: Session = Depends(get_db)) -> Response:
    """按固定版本下载原件，响应使用附件形式，不执行原件中的内容。"""
    evidence = load_evidence(db, account_id, version_id, evidence_id)
    return Response(evidence.content, media_type='application/octet-stream',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{quote(evidence.filename, safe='')}"})


@router.post('/{version_id}/export/preview')
async def preview_version_export(version_id: int, template: UploadFile = File(...),
                                 account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    """有界读取用户模板，对照固定版本做只读预检。"""
    from services.report_version_export import prepare_version_export
    content = await template.read(5 * 1024 * 1024 + 1)
    _, _, preview = prepare_version_export(db, account_id, version_id, content, template.filename or '')
    return preview


@router.post('/{version_id}/export')
async def export_version(version_id: int, template: UploadFile = File(...), expected_fingerprint: str = Form(...),
                         account_id: int = Depends(get_account_id), operator: str = Depends(get_operator),
                         db: Session = Depends(get_db)) -> Response:
    """回读成功后交付导出文件，同时保存明确版本关联。"""
    content = await template.read(5 * 1024 * 1024 + 1)
    with unit_of_work(db):
        result = dispatch(ExportSavedReport(account_id=account_id, operator=operator, version_id=version_id,
            template_content=content, template_filename=template.filename or '', expected_fingerprint=expected_fingerprint), db)
    return Response(result['content'], media_type='application/vnd.ms-excel', headers={
        'Content-Disposition': f"attachment; filename*=UTF-8''{quote(result['filename'], safe='')}",
        'X-Report-Version-ID': str(version_id), 'X-Report-Export-ID': str(result['evidence_id'])})
