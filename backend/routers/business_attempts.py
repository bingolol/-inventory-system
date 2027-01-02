"""Shared return/no-invoice prepare/read/execute/ack interface, same persisted slot."""
from typing import Literal

from fastapi import APIRouter,Depends
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session
from account_dep import get_account_id,get_operator
from commands.base import dispatch
from commands.attempt_commands import PrepareBusinessAttempt,ExecuteBusinessAttempt,ResolveBusinessAttempt
from database import get_db
from services.business_attempts import attempt_scope,load_slot,describe_attempt

router=APIRouter(prefix="/business-attempts")


class BusinessAttemptReadBase(BaseModel):
    """Only the durable attempt's public, already-proven common evidence."""
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt_id: str
    entry: str
    scope_state: str
    requires_reauthorization: bool
    review_fingerprint: str | None
    original_facts_available: bool


class BusinessAttemptReviewOut(BusinessAttemptReadBase):
    state: Literal["reserved", "needs_review"]
    # Review facts vary with the entry; the actual source service owns them.
    review: dict
    can_discard_not_recorded: bool | None = None


class BusinessAttemptReceiptOut(BusinessAttemptReadBase):
    state: Literal["committed", "needs_review"]
    # Existing source-specific receipt payload, not a predicted business fact.
    receipt: dict


class BusinessAttemptReadOut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt: BusinessAttemptReviewOut | BusinessAttemptReceiptOut | None


class BusinessAttemptWriteOut(BusinessAttemptReadOut):
    """The actual reservation/execution result, including the original replay."""
    created: bool
    replay: bool
    attempt: BusinessAttemptReviewOut | BusinessAttemptReceiptOut


class BusinessAttemptResolvedOut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    resolved: Literal[True]
    attempt_id: str


@router.get("/{entry}", response_model=BusinessAttemptReadOut, response_model_exclude_unset=True)
def get_attempt(entry:str,account_id:int=Depends(get_account_id),db:Session=Depends(get_db)):
    scope=attempt_scope(db,account_id)
    # Match the existing JSON encoding (including nested numeric/date values)
    # before applying the exact public envelope. Do not add absent review keys.
    return jsonable_encoder({"attempt": describe_attempt(db, scope, load_slot(db, scope, entry))})

@router.post("/{entry}", response_model=BusinessAttemptWriteOut, response_model_exclude_unset=True)
def prepare_attempt(entry:str,data:dict,account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),
                    db:Session=Depends(get_db)):
    return jsonable_encoder(dispatch(PrepareBusinessAttempt(account_id=account_id,operator=operator,entry=entry,payload=data),db))

@router.post("/{entry}/{attempt_id}/execute", response_model=BusinessAttemptWriteOut, response_model_exclude_unset=True)
def execute_attempt(entry:str,attempt_id:str,reconfirm_original:bool=False,review_fingerprint:str="",
                    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    return jsonable_encoder(dispatch(ExecuteBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
          attempt_id=attempt_id,reconfirm_original=reconfirm_original,review_fingerprint=review_fingerprint),db))

@router.delete("/{entry}/{attempt_id}", response_model=BusinessAttemptResolvedOut)
def resolve_attempt(entry:str,attempt_id:str,disposition:str,reconfirm_original:bool=False,review_fingerprint:str="",
                    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    return dispatch(ResolveBusinessAttempt(account_id=account_id,operator=operator,entry=entry,
          attempt_id=attempt_id,disposition=disposition,reconfirm_original=reconfirm_original,review_fingerprint=review_fingerprint),db)
