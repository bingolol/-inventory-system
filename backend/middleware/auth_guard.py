"""全局认证边界：未登录 401、伪令牌 401、跨账本 403、非管理员写账本 403。

开关：AUTH_GUARD_ENABLED，缺省开启；只有显式设成 0/false/no/off 才关闭。
客户端凭证由 4A 同批交付（`scripts/auth_admin.py ensure-service-account` 播种服务账号，
客户端登录换令牌并续期），不存在“锁已上、钥匙未配”的默认状态。
只覆盖 HTTP 入口；MCP 是 `mcp_server/server.py` 的进程内调用，不经过这里。

位置：注册在 AIGatewayMiddleware 之后、InstanceBindingMiddleware 之前，
执行顺序为 InstanceBinding → AuthGuard → AIGateway。
"""

import json
import logging
import os

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

import database
import models
from dependencies import get_user_from_token
from errors import BusinessError, ErrorCode, ERROR_STATUS_MAP

logger = logging.getLogger("inventory")

# /api 内公开前缀（2A）：认证自身、健康检查、枚举、首次初始化
PUBLIC_PREFIXES = ("/api/auth", "/api/health", "/api/enums", "/api/bootstrap")
WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}
# 默认开启：只有显式设成关闭值才关闭。不读 .env、不依赖启动脚本，
# 保证默认部署下受保护接口不会因为漏配开关而敞开。
_FALSE_VALUES = {"0", "false", "no", "off"}

# 拒绝原因与审计事件一一对应：401 不能记成账本越权（ACCOUNT_ACCESS_DENIED）。
_DENIAL_EVENTS = {
    ErrorCode.AUTH_REQUIRED: "AUTH_REQUIRED",
    ErrorCode.AUTH_TOKEN_INVALID: "AUTH_TOKEN_INVALID",
    ErrorCode.ACCOUNT_ACCESS_DENIED: "ACCOUNT_ACCESS_DENIED",
    ErrorCode.ADMIN_REQUIRED: "ADMIN_REQUIRED",
}


def auth_guard_enabled() -> bool:
    return os.environ.get("AUTH_GUARD_ENABLED", "1").strip().lower() not in _FALSE_VALUES


def _matches_prefix(path: str, prefix: str) -> bool:
    """按路径段匹配，避免 /api/auth 误伤 /api/authorization 之类同前缀路径。"""
    return path == prefix or path.startswith(prefix + "/")


class AuthGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not auth_guard_enabled():
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        # 非 /api 路径（前端静态、/uploads、/docs、/openapi.json）不归本中间件管。
        # /uploads/* 是已接受的边界：文件名随机不等于访问控制。
        if not path.startswith("/api/") or any(
                _matches_prefix(path, prefix) for prefix in PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        authorization = headers.get("authorization", "")
        if not authorization.startswith("Bearer ") or not authorization[7:].strip():
            await self._reject(scope, receive, send, ErrorCode.AUTH_REQUIRED)
            return

        db = database.SessionLocal()
        try:
            user = get_user_from_token(authorization[7:], db)
            if user is None:
                await self._reject(scope, receive, send, ErrorCode.AUTH_TOKEN_INVALID)
                return

            # 管理员可访问全部账本、可调账本写接口
            if user.role != "admin":
                # 成员接口先按“管理员专属”判定，再谈成员关系：
                # 已加入该账本的普通用户也不会先落到写分支拿到别的码。
                if path.startswith("/api/accounts/") and "/members" in path:
                    await self._reject(scope, receive, send, ErrorCode.ADMIN_REQUIRED)
                    return

                path_account_id = self._path_account_id(path)
                if path_account_id is not None:
                    if not self._is_member(db, user.id, path_account_id):
                        await self._reject(scope, receive, send,
                                           ErrorCode.ACCOUNT_ACCESS_DENIED)
                        return
                    if scope["method"] in WRITE_METHODS:
                        await self._reject(scope, receive, send, ErrorCode.ADMIN_REQUIRED)
                        return
                elif path == "/api/accounts" and scope["method"] in WRITE_METHODS:
                    await self._reject(scope, receive, send, ErrorCode.ADMIN_REQUIRED)
                    return

                header_account_id = headers.get("x-account-id")
                if header_account_id:
                    if not header_account_id.isdigit() or not self._is_member(
                            db, user.id, int(header_account_id)):
                        await self._reject(scope, receive, send,
                                           ErrorCode.ACCOUNT_ACCESS_DENIED)
                        return
        finally:
            db.close()

        await self.app(scope, receive, send)

    @staticmethod
    def _path_account_id(path: str):
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "accounts" and parts[2].isdigit():
            return int(parts[2])
        return None

    @staticmethod
    def _is_member(db, user_id: int, account_id: int) -> bool:
        return db.query(models.UserAccount.id).filter(
            models.UserAccount.user_id == user_id,
            models.UserAccount.account_id == account_id,
        ).first() is not None

    @staticmethod
    async def _reject(scope, receive, send, code: ErrorCode):
        logger.warning("AuthGuard 拒绝 %s %s：%s", scope["method"], scope["path"], code.value)
        AuthGuardMiddleware._record_denial(scope, code)
        error = BusinessError(code=code)
        response = JSONResponse(
            status_code=ERROR_STATUS_MAP.get(code, 403),
            content=error.to_dict(),
        )
        await response(scope, receive, send)

    @staticmethod
    def _record_denial(scope, code: ErrorCode) -> None:
        """拒绝事件按错误码分别落库；未登记的错误码只写 logger。

        WritePermissionMiddleware 在 AuthGuard 内层且只给写方法开权限，
        GET 被拒时 SecureSession.before_flush 会抛 SECURITY_VIOLATION，
        此处仅授权本次实际连接写入认证拒绝审计表，不打开业务写权限。
        """
        event_type = _DENIAL_EVENTS.get(code)
        if event_type is None:
            return

        from sqlalchemy import MetaData

        headers = Headers(scope=scope)
        account_id = headers.get("x-account-id")
        source_ip = scope["client"][0] if scope.get("client") else None
        user_agent = (headers.get("user-agent") or "")[:200] or None
        # 中间件层不能 import services（分层方向判据），这里直接写审计行；
        # detail 只有方法/路径/错误码，不含任何凭据，无需再走 services 的脱敏。
        detail = json.dumps(
            {"method": scope["method"], "path": scope["path"], "code": code.value},
            ensure_ascii=False)
        db = database.SessionLocal()
        try:
            with database.control_table_write(db.connection(), "auth_audit_logs"):
                audit_table = models.AuthAuditLog.__table__.to_metadata(MetaData(), schema="main")
                db.execute(audit_table.insert().values(
                    event_type=event_type, success=False,
                    account_id=int(account_id) if account_id and account_id.isdigit() else None,
                    source_ip=source_ip, user_agent=user_agent, detail=detail))
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("AuthGuard 审计写入失败：%s %s", scope["method"], scope["path"])
        finally:
            db.close()
