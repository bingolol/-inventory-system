"""账本数据读写要求客户提交此前核对的账本代际。"""

from dataclasses import replace

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

import database
from errors import BusinessError, ErrorCode, ERROR_STATUS_MAP
from ledger_authority import (
    bind_ledger_authority, bind_workspace_authority, ledger_authority_scope, require_authorized_ledger,
    require_authorized_workspace, workspace_authority_scope,
)
from ledger_identity import LEDGER_UID_HEADER, account_id_from_path, ledger_write_scope, parse_account_id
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
                or any(_matches_prefix(path, prefix) for prefix in PUBLIC_PREFIXES)):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        is_workspace = (method, path) in _INSTANCE_OPERATIONS or (
            method == "GET" and path.startswith("/api/backup/download/")) or (
            method == "DELETE" and path.startswith("/api/mcp-access/") and path.count("/") == 3)
        authorization = headers.get("authorization", "")
        access = authorization[7:] if authorization.startswith("Bearer ") else ""
        if is_workspace:
            try:
                authority = bind_workspace_authority(headers.get("x-instance-id"), access)
                admin_only = path.startswith("/api/backup/") or (method, path) == ("POST", "/api/accounts")
                with workspace_authority_scope(authority):
                    with database.SessionLocal() as db:
                        require_authorized_workspace(db, admin_only=admin_only)
                    await self.app(scope, receive, send)
            except BusinessError as error:
                response = JSONResponse(status_code=ERROR_STATUS_MAP[error.code], content=error.to_dict())
                await response(scope, receive, send)
            return
        uid = headers.get(LEDGER_UID_HEADER)
        path_id = account_id_from_path(path)
        # Every route below /api/accounts/ names a ledger. FastAPI accepts
        # integer spellings such as +2 and 2.0, so an unrecognized path must
        # not fall back to the selected header's authority.
        invalid_account_path = path.startswith("/api/accounts/") and (
            path_id is None or path.split("/", 4)[3] != str(path_id)
        )
        offered_revision = headers.get("x-ledger-revision")
        ledger_revision = parse_account_id(offered_revision)
        header_id = parse_account_id(headers.get("X-Account-ID"))
        try:
            if (invalid_account_path or header_id is None or (path_id is not None and path_id != header_id)
                    or (offered_revision is not None and ledger_revision is None)):
                raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
            retire = method == "DELETE" and path == f"/api/accounts/{header_id}"
            authority = bind_ledger_authority(
                header_id, uid, headers.get("x-instance-id"), access,
                admin_only=path_id is not None and (method in WRITE_METHODS or f"/api/accounts/{path_id}/members" == path),
                lifecycle_control=retire or (method == "POST" and path == f"/api/accounts/{header_id}/lifecycle"),
                retirement_control=retire,
                read_only=method in {"GET", "HEAD"}, lifecycle_revision=ledger_revision,
                membership_generation=headers.get("x-ledger-grant"), check_client_grant=True,
            )
            with database.SessionLocal() as db:
                checked = require_authorized_ledger(db, account_id=header_id, authority=authority,
                                                    check_write_intent=method in WRITE_METHODS)
                authority = replace(authority, lifecycle_revision=checked.lifecycle_revision,
                                    membership_generation=checked.membership_generation)
        except BusinessError as error:
            response = JSONResponse(status_code=ERROR_STATUS_MAP[error.code], content=error.to_dict())
            await response(scope, receive, send)
            return
        with ledger_authority_scope(authority), ledger_write_scope((header_id, uid)):
            await self.app(scope, receive, send)
