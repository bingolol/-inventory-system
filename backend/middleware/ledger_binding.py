"""账本数据读写要求客户提交此前核对的账本代际。"""

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

import database
from errors import BusinessError, ErrorCode, ERROR_STATUS_MAP
from ledger_identity import LEDGER_UID_HEADER, account_id_from_path, ledger_write_scope, parse_account_id, require_ledger_uid
from middleware.auth_guard import PUBLIC_PREFIXES, WRITE_METHODS, _matches_prefix


_INSTANCE_OPERATIONS = {
    ("POST", "/api/accounts"),
    ("GET", "/api/accounts"),
    ("POST", "/api/backup/hot"),
    ("GET", "/api/backup/list"),
    ("GET", "/api/_ai/capabilities"),
}


class LedgerBindingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        method, path = scope.get("method"), scope.get("path", "").rstrip("/")
        if (scope["type"] != "http" or not path.startswith("/api/") or method == "OPTIONS"
                or any(_matches_prefix(path, prefix) for prefix in PUBLIC_PREFIXES)
                or (method, path) in _INSTANCE_OPERATIONS
                or (method == "GET" and path.startswith("/api/backup/download/"))):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        uid = headers.get(LEDGER_UID_HEADER)
        path_id = account_id_from_path(path)
        header_id = parse_account_id(headers.get("X-Account-ID"))
        try:
            if header_id is None or (path_id is not None and path_id != header_id):
                raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
            with database.SessionLocal() as db:
                require_ledger_uid(db, header_id, uid)
        except BusinessError as error:
            response = JSONResponse(status_code=ERROR_STATUS_MAP[error.code], content=error.to_dict())
            await response(scope, receive, send)
            return
        if method in WRITE_METHODS:
            with ledger_write_scope((header_id, uid)):
                await self.app(scope, receive, send)
        else:
            await self.app(scope, receive, send)
