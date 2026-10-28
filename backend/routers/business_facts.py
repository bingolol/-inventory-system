"""网页和助手共用同一业务事实来源与人工记录命令。"""
from datetime import date
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from routers._commands import dispatch_endpoint
from commands.business_fact_commands import RecordBusinessFact
from schemas.business_fact import FactRecordInput
from services.business_facts import list_business_facts

router = APIRouter()
router.add_api_route('', dispatch_endpoint(RecordBusinessFact, FactRecordInput), methods=['POST'])


@router.get('')
def get_business_facts(as_of: date = Query(...), account_id: int = Depends(get_account_id),
                       db: Session = Depends(get_db)):
    return list_business_facts(db, account_id, as_of)
