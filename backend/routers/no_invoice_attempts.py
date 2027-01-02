"""Compatibility routes for the common durable business-attempt contract."""
from fastapi import APIRouter,Depends
from fastapi.encoders import jsonable_encoder
from routers.business_attempts import BusinessAttemptReadOut, BusinessAttemptWriteOut, BusinessAttemptResolvedOut
from sqlalchemy.orm import Session
from account_dep import get_account_id,get_operator
from commands.base import dispatch
from commands.attempt_commands import PrepareBusinessAttempt,ExecuteBusinessAttempt,ResolveBusinessAttempt
from database import get_db
from services.business_attempts import attempt_scope,load_slot,describe_attempt


def build_no_invoice_attempt_router(*,entry,command,schema,order_model,audit_rejection):
    # Old URL/body stays compatible. It now has no direct ORM write/commit.
    router=APIRouter(prefix="/no-invoice/attempt")
    @router.get("", response_model=BusinessAttemptReadOut, response_model_exclude_unset=True)
    def current(account_id:int=Depends(get_account_id),db:Session=Depends(get_db)):
        scope=attempt_scope(db,account_id)
        return jsonable_encoder({"attempt":describe_attempt(db,scope,load_slot(db,scope,entry))})

    @router.post("", response_model=BusinessAttemptWriteOut, response_model_exclude_unset=True)
    def prepare(data:schema,account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
        return jsonable_encoder(dispatch(PrepareBusinessAttempt(account_id=account_id,operator=operator,
                      entry=entry,payload=data.model_dump(mode="json")),db))

    @router.post("/{attempt_id}/execute", response_model=BusinessAttemptWriteOut, response_model_exclude_unset=True)
    def execute(attempt_id:str,reconfirm_original:bool=False,review_fingerprint:str="",
                account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
        return jsonable_encoder(dispatch(ExecuteBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
                      attempt_id=attempt_id,reconfirm_original=reconfirm_original,review_fingerprint=review_fingerprint),db))

    @router.delete("/{attempt_id}", response_model=BusinessAttemptResolvedOut)
    def resolve(attempt_id:str,disposition:str,reconfirm_original:bool=False,review_fingerprint:str="",
                account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
        return dispatch(ResolveBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
                      attempt_id=attempt_id,disposition=disposition,reconfirm_original=reconfirm_original,
                      review_fingerprint=review_fingerprint),db)
    return router
