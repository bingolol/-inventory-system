"""认证审计事件：统一事件名、脱敏与写入。

写入分两种：
- record：只 db.add，跟业务变更同一事务，业务回滚时审计一起回滚；
- record_and_commit：立即提交，用于失败登录、权限拒绝这类业务已中止但必须留痕的事件。

detail 里不允许出现明文口令、临时密码、令牌或盐；按敏感键名递归丢弃，
字符串截 200，整体存 JSON 文本（Text），不按总长度硬截，避免截成半截 JSON。
"""
from __future__ import annotations

import json

import models

LOGIN_SUCCESS = "LOGIN_SUCCESS"
LOGIN_FAILURE = "LOGIN_FAILURE"
LOGIN_LOCKED = "LOGIN_LOCKED"
LOGOUT = "LOGOUT"
PASSWORD_CHANGED = "PASSWORD_CHANGED"
USER_CREATED = "USER_CREATED"
PASSWORD_RESET = "PASSWORD_RESET"
USER_STATUS_CHANGED = "USER_STATUS_CHANGED"
USER_UNLOCKED = "USER_UNLOCKED"
BOOTSTRAP_INIT = "BOOTSTRAP_INIT"
ACCOUNT_ACCESS_DENIED = "ACCOUNT_ACCESS_DENIED"
AUTH_REQUIRED = "AUTH_REQUIRED"
AUTH_TOKEN_INVALID = "AUTH_TOKEN_INVALID"
ADMIN_REQUIRED = "ADMIN_REQUIRED"
ACCOUNT_GRANTED = "ACCOUNT_GRANTED"
ACCOUNT_REVOKED = "ACCOUNT_REVOKED"

_SENSITIVE_KEYWORDS = ("password", "passwd", "pwd", "secret", "token", "salt")
_MAX_STRING = 200


def _is_sensitive_key(key) -> bool:
    text = str(key).lower()
    return any(word in text for word in _SENSITIVE_KEYWORDS)


def _sanitize(value):
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()
                if not _is_sensitive_key(key)}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return value[:_MAX_STRING]
    return value


def build_detail(payload) -> str | None:
    if payload is None:
        return None
    return json.dumps(_sanitize(payload), ensure_ascii=False)


def client_meta(request) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    source_ip = request.client.host if getattr(request, "client", None) else None
    user_agent = (request.headers.get("user-agent") or "")[:_MAX_STRING] or None
    return source_ip, user_agent


def record(db, event_type: str, *, success: bool, actor=None,
           actor_username: str | None = None, account_id: int | None = None,
           detail=None, request=None, source_ip: str | None = None,
           user_agent: str | None = None) -> models.AuthAuditLog:
    actor_user_id = getattr(actor, "id", None)
    if actor_username is None:
        actor_username = getattr(actor, "username", None)
    if account_id is None:
        account_id = getattr(actor, "account_id", None)
    if request is not None:
        request_ip, request_ua = client_meta(request)
        source_ip = source_ip or request_ip
        user_agent = user_agent or request_ua

    row = models.AuthAuditLog(
        event_type=event_type,
        success=success,
        actor_user_id=actor_user_id,
        actor_username=actor_username,
        account_id=account_id,
        source_ip=(source_ip or None),
        user_agent=(user_agent or None),
        detail=build_detail(detail),
    )
    db.add(row)
    return row


def record_and_commit(db, event_type: str, **kwargs) -> models.AuthAuditLog:
    try:
        row = record(db, event_type, **kwargs)
        db.commit()
        return row
    except Exception:
        db.rollback()
        raise
