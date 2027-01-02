"""目标账套成员查看及统一写命令；管理员由实际授权识别。"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

import models
from account_dep import get_operator
from commands import dispatch
from commands.account_authority_commands import GrantAccountMember, RevokeAccountMember
from database import get_db
from ledger_authority import require_account_admin
from schemas.user import AddAccountMemberRequest, AccountMemberItem
from schemas.action_receipts import AccountMemberRevocationOut
from services import account_members as service
from services.auth_audit import client_meta

router = APIRouter(tags=["账本成员"])


@router.get("/api/accounts/{account_id}/members",
            response_model=List[AccountMemberItem])
def list_account_members(account_id: int, db: Session = Depends(get_db)):
    verified = require_account_admin(db, account_id=account_id)
    return service.list_members(db, account_id, db.get(models.User, verified.authenticated_user_id))


@router.post("/api/accounts/{account_id}/members",
             response_model=AccountMemberItem)
def grant_account_member(account_id: int, body: AddAccountMemberRequest,
                         request: Request, db: Session = Depends(get_db),
                         operator: str = Depends(get_operator)):
    ip, agent = client_meta(request)
    return dispatch(GrantAccountMember(account_id=account_id, operator=operator, user_id=body.user_id,
                                       source_ip=ip, user_agent=agent), db)


@router.delete("/api/accounts/{account_id}/members/{user_id}", response_model=AccountMemberRevocationOut)
def revoke_account_member(account_id: int, user_id: int, request: Request,
                          db: Session = Depends(get_db), operator: str = Depends(get_operator)):
    ip, agent = client_meta(request)
    return dispatch(RevokeAccountMember(account_id=account_id, operator=operator, user_id=user_id,
                                        source_ip=ip, user_agent=agent), db)
