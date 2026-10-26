"""#38 报表解释与警告共享契约 API。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.report_contract_commands import (
    ArchiveReportExplanation, BindReportAnchor, ConfirmReportExplanation,
    CreateReportBaseline, CreateReportExplanation, DecideReportWarning,
    ImportReportWarnings, UpdateReportExplanation,
)
from database import get_db
from schemas.report_contract import (
    ReportBaselineCreate, ReportExplanationArchive,
    ReportExplanationConfirm, ReportExplanationCreate, ReportExplanationDraftRequest,
    ReportExplanationUpdateRequest, ReportWarningDecisionInput, ReportWarningImport,
    ReportWarningSingleCreate, ReportWarningTranslate,
)
from services import (
    report_contract, report_explanation_template, report_fill, report_warning_translate,
)
from services.report_trace import ReportTraceService
from uow import unit_of_work

router = APIRouter()


@router.get('/report-versions/{version_id}/trace')
def version_trace(version_id: int, statement: str = Query(...), line: str = Query(...),
                  column: str | None = Query(None), account_id: int = Depends(get_account_id),
                  db: Session = Depends(get_db)) -> dict:
    return ReportTraceService.trace(db, account_id, statement=statement, line=line,
                                    column=column, version_id=version_id)


@router.get('/report-trace')
def anchor_trace(anchor_key: str = Query(...), statement: str = Query(...),
                 line: str = Query(...), column: str | None = Query(None),
                 account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    return ReportTraceService.trace(db, account_id, statement=statement, line=line,
                                    column=column, anchor=anchor_key)


@router.get('/report-versions/{version_id}/warnings')
def version_warnings(version_id: int, account_id: int = Depends(get_account_id),
                     db: Session = Depends(get_db)) -> dict:
    return {'items': report_contract.list_warnings(db, account_id, version_id=version_id)}


@router.get('/report-warnings')
def list_warnings(version_id: int | None = Query(None), anchor_key: str | None = Query(None),
                  account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    return {'items': report_contract.list_warnings(db, account_id, version_id=version_id,
                                                    anchor=anchor_key)}


@router.post('/report-warnings')
def create_warning(data: ReportWarningSingleCreate, account_id: int = Depends(get_account_id),
                   operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    payload = ReportWarningImport(
        source=data.source, report_type=data.report_type,
        period_start=data.period_start, period_end=data.period_end,
        source_url=data.source_url, source_date=data.source_date,
        version_id=data.version_id, anchor_key=data.anchor_key, items=[data.item],
    )
    with unit_of_work(db):
        result = dispatch(ImportReportWarnings(account_id=account_id, operator=operator,
                                               data=payload), db)
    return result


@router.post('/report-warnings/import')
def import_warnings(data: ReportWarningImport, account_id: int = Depends(get_account_id),
                    operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    with unit_of_work(db):
        return dispatch(ImportReportWarnings(account_id=account_id, operator=operator,
                                             data=data), db)


@router.post('/report-warnings/{warning_id}/decision')
def decide_warning(warning_id: int, data: ReportWarningDecisionInput,
                   account_id: int = Depends(get_account_id),
                   operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    if data.warning_id != warning_id:
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '路径警告编号与请求体不一致'})
    with unit_of_work(db):
        return dispatch(DecideReportWarning(account_id=account_id, operator=operator,
                                            data=data), db)


@router.get('/report-baselines')
def list_baselines(period: str | None = Query(None), scope: str | None = Query(None),
                   account_id: int = Depends(get_account_id), db: Session = Depends(get_db)) -> dict:
    return {'items': report_contract.list_baselines(db, account_id, period=period, scope=scope)}


@router.post('/report-baselines')
def create_baseline(data: ReportBaselineCreate, account_id: int = Depends(get_account_id),
                    operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    with unit_of_work(db):
        return dispatch(CreateReportBaseline(account_id=account_id, operator=operator,
                                             data=data), db)


@router.get('/report-explanations')
def list_explanations(version_id: int | None = Query(None), anchor_key: str | None = Query(None),
                      warning_id: int | None = Query(None), target_key: str | None = Query(None),
                      account_id: int = Depends(get_account_id),
                      db: Session = Depends(get_db)) -> dict:
    return {'items': report_contract.list_explanations(
        db, account_id, version_id=version_id, anchor=anchor_key,
        warning_id=warning_id, target_key=target_key)}


@router.post('/report-explanations')
def create_explanation(data: ReportExplanationCreate, account_id: int = Depends(get_account_id),
                       operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    with unit_of_work(db):
        return dispatch(CreateReportExplanation(account_id=account_id, operator=operator,
                                                data=data), db)


@router.patch('/report-explanations/{explanation_id}')
def update_explanation(explanation_id: int, data: ReportExplanationUpdateRequest,
                       account_id: int = Depends(get_account_id),
                       operator: str = Depends(get_operator),
                       db: Session = Depends(get_db)) -> dict:
    if data.explanation_id != explanation_id:
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '路径草稿编号与请求体不一致'})
    with unit_of_work(db):
        return dispatch(UpdateReportExplanation(account_id=account_id, operator=operator,
                                                data=data), db)


@router.post('/report-explanations/{explanation_id}/confirm')
def confirm_explanation(explanation_id: int, data: ReportExplanationConfirm,
                        account_id: int = Depends(get_account_id),
                        operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    if data.explanation_id != explanation_id:
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '路径草稿编号与请求体不一致'})
    with unit_of_work(db):
        return dispatch(ConfirmReportExplanation(account_id=account_id, operator=operator,
                                                 data=data), db)


@router.post('/report-explanations/{explanation_id}/archive')
def archive_explanation(explanation_id: int, data: ReportExplanationArchive,
                        account_id: int = Depends(get_account_id),
                        operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    if data.explanation_id != explanation_id:
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '路径草稿编号与请求体不一致'})
    with unit_of_work(db):
        return dispatch(ArchiveReportExplanation(account_id=account_id, operator=operator,
                                                 data=data), db)


@router.post('/report-versions/{version_id}/bind-anchor')
def bind_anchor(version_id: int, account_id: int = Depends(get_account_id),
                operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
    from schemas.report_contract import ReportAnchorBind
    with unit_of_work(db):
        return dispatch(BindReportAnchor(account_id=account_id, operator=operator,
                                         data=ReportAnchorBind(version_id=version_id)), db)


@router.get('/report-source-links')
def list_source_links(target_type: str = Query(...), target_key: str = Query(...),
                      account_id: int = Depends(get_account_id),
                      db: Session = Depends(get_db)) -> dict:
    return {'items': report_contract.list_source_links(db, account_id, target_type, target_key)}


@router.get('/report-fill-list')
def report_fill_list(version_id: int | None = Query(None, gt=0),
                     anchor_key: str | None = Query(None, max_length=64),
                     compare_version_id: int | None = Query(None, ge=0),
                     account_id: int = Depends(get_account_id),
                     db: Session = Depends(get_db)) -> dict:
    return report_fill.build_fill_list(db, account_id, version_id=version_id,
                                       anchor=anchor_key,
                                       compare_version_id=compare_version_id)


@router.post('/report-warnings/translate')
def translate_warnings(data: ReportWarningTranslate,
                       account_id: int = Depends(get_account_id),
                       db: Session = Depends(get_db)) -> dict:
    return report_warning_translate.translate(db, account_id, data)


@router.post('/report-explanations/draft')
def preview_explanation(data: ReportExplanationDraftRequest,
                        account_id: int = Depends(get_account_id),
                        db: Session = Depends(get_db)) -> dict:
    return report_explanation_template.build_preview(db, account_id, data)
