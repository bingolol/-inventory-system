"""税务核对 API — GET /api/tax/check?period=YYYY-MM&declared_xxx=..."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id
from schemas.tax_check import TaxCheckInput, TaxCheckResponse, parse_tax_check_input
from services.tax_check_reads import execute_tax_check

router = APIRouter()


@router.get('/check', response_model=TaxCheckResponse, openapi_extra={'parameters': [
    {'name': name, 'in': 'query', 'required': name == 'period', 'schema': field}
    for name, field in TaxCheckInput.model_json_schema()['properties'].items()
]})
def tax_check(
    request: Request,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    params = parse_tax_check_input(dict(request.query_params))
    return execute_tax_check(db, account_id, params.period,
        params.model_dump(exclude={'period'}, exclude_none=True))
