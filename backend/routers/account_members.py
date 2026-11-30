"""账本成员授权接口（B4）：查看、授予、撤销，仅管理员可调。

权限判定与自锁保护在 services/account_members.py；本模块只解析身份、
包事务边界、返回统一结构。
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.orm import Session

import models
from database import get_db
from dependencies import get_user_from_token
from schemas.user import AddAccountMemberRequest, AccountMemberItem
from services import account_members as service
from routers._commands import write_transaction

router = APIRouter(tags=["账本成员"])


def _actor(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")) -> models.User | None:
    if not authorization.startswith("Bearer "):
        return None
    return get_user_from_token(authorization[7:], db)


@router.get("/api/accounts/{account_id}/members",
            response_model=List[AccountMemberItem])
def list_account_members(account_id: int, db: Session = Depends(get_db),
                         actor: models.User | None = Depends(_actor)):
    return service.list_members(db, account_id, actor)


@router.post("/api/accounts/{account_id}/members",
             response_model=AccountMemberItem)
def grant_account_member(account_id: int, body: AddAccountMemberRequest,
                         request: Request, db: Session = Depends(get_db),
                         actor: models.User | None = Depends(_actor)):
    with write_transaction(db):
        return service.grant_member(db, account_id, body.user_id, actor, request)


@router.delete("/api/accounts/{account_id}/members/{user_id}")
def revoke_account_member(account_id: int, user_id: int, request: Request,
                          db: Session = Depends(get_db),
                          actor: models.User | None = Depends(_actor)):
    with write_transaction(db):
        return service.revoke_member(db, account_id, user_id, actor, request)
