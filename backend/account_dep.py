from typing import Optional
from fastapi import Header, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db
from errors import BusinessError, ErrorCode
import models


def get_account_id(x_account_id: Optional[int] = Header(None, alias="X-Account-ID")) -> int:
    if x_account_id is None:
        raise HTTPException(status_code=401, detail="缺少 X-Account-ID 请求头，请先选择账本")
    return x_account_id


def get_operator(x_operator: Optional[str] = Header(None, alias="X-Operator"),
                 authorization: str = Header("", alias="Authorization")) -> str:
    """写入链路的操作人：只认调用方带来的身份，缺身份即拒。

    Bearer 令牌换成真实账号名；X-Operator 是调用方自己声明的通道身份（ai / user）。
    两者都没有时不返回 'user'——审计里记一个猜出来的操作人，事后就分不清
    「谁做的」和「没人说谁做的」（#243）。
    """
    if authorization.startswith("Bearer "):
        token = authorization[7:]
        from dependencies import get_user_from_token
        from database import SessionLocal
        db = SessionLocal()
        try:
            user = get_user_from_token(token, db)
            if user is not None:
                if user.must_change_password:
                    raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
                return user.username
        finally:
            db.close()
    if x_operator:
        return x_operator
    raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
