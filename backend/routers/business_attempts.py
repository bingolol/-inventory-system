"""Shared return/no-invoice prepare/read/execute/ack interface, same persisted slot."""
from fastapi import APIRouter,Depends
from sqlalchemy.orm import Session
from account_dep import get_account_id,get_operator
from commands.base import dispatch
from commands.attempt_commands import PrepareBusinessAttempt,ExecuteBusinessAttempt,ResolveBusinessAttempt
from database import get_db
from services.business_attempts import attempt_scope,load_slot,describe_attempt

router=APIRouter(prefix="/business-attempts")

@router.get("/{entry}")
def get_attempt(entry:str,account_id:int=Depends(get_account_id),db:Session=Depends(get_db)):
    scope=attempt_scope(db,account_id)
    return {"attempt":describe_attempt(db,scope,load_slot(db,scope,entry))}

@router.post("/{entry}")
def prepare_attempt(entry:str,data:dict,account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),
                    db:Session=Depends(get_db)):
    return dispatch(PrepareBusinessAttempt(account_id=account_id,operator=operator,entry=entry,payload=data),db)

@router.post("/{entry}/{attempt_id}/execute")
def execute_attempt(entry:str,attempt_id:str,reconfirm_original:bool=False,review_fingerprint:str="",
                    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    return dispatch(ExecuteBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
          attempt_id=attempt_id,reconfirm_original=reconfirm_original,review_fingerprint=review_fingerprint),db)

@router.delete("/{entry}/{attempt_id}")
def resolve_attempt(entry:str,attempt_id:str,disposition:str,reconfirm_original:bool=False,review_fingerprint:str="",
                    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    return dispatch(ResolveBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
          attempt_id=attempt_id,disposition=disposition,reconfirm_original=reconfirm_original,review_fingerprint=review_fingerprint),db)
