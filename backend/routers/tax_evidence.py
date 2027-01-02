"""历史申报与缴款证据，网页和助手共用；只读写事实。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from account_dep import get_account_id
from database import get_db
from routers._commands import dispatch_endpoint
from commands.tax_evidence_commands import RecordHistoricalTaxEvidence
from crud.tax_evidence import list_historical_tax_evidence
from schemas.tax_evidence import HistoricalTaxEvidenceInput, HistoricalTaxEvidenceOut
from schemas.common import PaginatedResponse

router = APIRouter()
router.add_api_route('', dispatch_endpoint(RecordHistoricalTaxEvidence, HistoricalTaxEvidenceInput), methods=['POST'])


@router.get('', response_model=PaginatedResponse[HistoricalTaxEvidenceOut])
def list_evidence(account_id: int = Depends(get_account_id), db: Session = Depends(get_db),
                  skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
    """按当前账本返回历史税务证据列表。"""
    total, rows = list_historical_tax_evidence(db, account_id, skip, limit)
    return {'total': total, 'items': [HistoricalTaxEvidenceOut.model_validate(row).model_dump(mode='json') for row in rows]}
