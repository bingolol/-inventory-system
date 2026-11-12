from typing import Optional
from fastapi import Header, Depends
from sqlalchemy.orm import Session
from database import get_db
from errors import BusinessError, ErrorCode


def get_account_id(x_account_id: Optional[int] = Header(None, alias="X-Account-ID")) -> int:
    if x_account_id is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED,
                            message="缺少 X-Account-ID 请求头，请先选择账本。")
    return x_account_id


def get_operator(db: Session = Depends(get_db),
                 authorization: str = Header("", alias="Authorization")) -> str:
    """写入链路的操作人只认登录态：Bearer 令牌换成真实账号名，缺令牌即拒。

    X-Operator 只是通道声明（ai/user），不再作为身份兜底：认证默认开启后，
    前端、AI 服务账号、脚本都必须先登录换令牌，操作人来自令牌对应的账号名。
    用请求依赖里的 db（而不是另开 SessionLocal），保证与路由读写同一个库。
    """
    if not authorization.startswith("Bearer ") or not authorization[7:].strip():
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    from dependencies import get_user_from_token
    user = get_user_from_token(authorization[7:], db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if user.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    return user.username
