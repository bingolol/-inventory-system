"""报表版本查询和保存入口。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from commands.report_version_commands import SaveReportVersion
from schemas.report_version import ReportVersionCreate
from services.report_versions import version_detail
from models_reporting import ReportVersion
from routers._commands import dispatch_endpoint

router = APIRouter()


router.add_api_route('', dispatch_endpoint(SaveReportVersion, ReportVersionCreate), methods=['POST'])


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
