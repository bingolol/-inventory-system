"""
确认操作路由

提供接口供前端管理待确认请求：
- GET  /api/confirm/pending       → 获取所有待确认请求列表
- POST /api/confirm/{token}       → 确认执行（HTTP 形状重放请求；命令形状只标批准）
- DELETE /api/confirm/{token}     → 取消（丢弃请求）
- GET  /api/confirm/{token}/status → 查询单个请求状态

两种形状并存（见 commands/confirmation.py 的说明）：
- kind="http"    ：旧的 HTTP 请求形状，确认后由本路由重放请求
- kind="command" ：命令形状（MCP 工具调命令层被拦下产生的），确认后只写
  `approved_at`，真正的执行由调用方带令牌重试完成——MCP 没有 HTTP 可重放，
  后端也不需要按 payload 重建命令。
"""

import logging
from fastapi import APIRouter, Request
from starlette.datastructures import Headers

import database
from ledger_identity import LEDGER_UID_HEADER, read_ledger_uid, valid_ledger_uid
from middleware.confirm_middleware import confirm_store
from errors import BusinessError, ErrorCode

logger = logging.getLogger("inventory")
router = APIRouter()


def _command_store():
    from commands.confirmation import pending_command_store
    return pending_command_store


_NAMED_SCOPE_COMMAND = "CreateNoInvoiceSaleWithReceipt"


def _confirmed_book_visible(request: Request, account_id, uid) -> bool:
    if not valid_ledger_uid(uid) or account_id is None:
        return False  # 升级前的卡没有账本代际，不能按当下数字号追认。
    if request.headers.get("x-account-id") != str(account_id) or request.headers.get(LEDGER_UID_HEADER) != uid:
        return False
    with database.SessionLocal() as db:
        return read_ledger_uid(db, int(account_id)) == uid


def _http_card_visible(request: Request, entry) -> bool:
    if entry is None:
        return False
    headers = Headers(raw=entry["headers"])
    return _confirmed_book_visible(request, headers.get("x-account-id"), headers.get(LEDGER_UID_HEADER))


def _require_visible_book(request: Request, record) -> None:
    if not _confirmed_book_visible(request, record.account_id, record.payload.get("_ledger_uid")):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "确认令牌", "order_id": 0})


@router.get("/pending")
def list_pending(request: Request):
    """获取所有待确认请求列表（两种形状合并）

    命令形状是 AI 经 MCP 触发的：闸落在命令层，HTTP 中间件看不到它，
    只查旧表会让这些待确认项永远不出现在用户面前。
    """
    command_items = [
        row for row in _command_store().list_pending()
        if _confirmed_book_visible(request, row.get("account_id"), row.get("ledger_uid"))
    ]
    pending = [
        item for item in confirm_store.list_pending()
        if _http_card_visible(request, confirm_store.get(item["confirm_token"]))
    ] + command_items
    pending.sort(key=lambda row: row.get("created_at") or 0)
    for row in pending:
        # 旧形状没有 kind 字段，统一补上，前端按 kind 决定按钮语义
        row.setdefault("kind", "http")
        row.pop("ledger_uid", None)
    return {"pending": pending}


@router.get("/{token}/status")
def get_status(token: str, request: Request):
    """查询单个确认请求状态"""
    record = _command_store().get(token)
    if record is not None:
        if not _confirmed_book_visible(request, record.account_id, record.payload.get("_ledger_uid")):
            return {"status": "not_found", "detail": "确认令牌不存在或已过期"}
        from commands.confirmation import TOKEN_TTL as COMMAND_TTL
        return {
            "status": "approved" if record.approved else "pending",
            "kind": "command",
            "confirm_token": token,
            "command_name": record.command_name,
            "summary": record.summary,
            "created_at": record.created_at,
            "expires_at": record.created_at + COMMAND_TTL,
        }

    entry = confirm_store.get(token)
    if not _http_card_visible(request, entry):
        return {"status": "not_found", "detail": "确认令牌不存在或已过期"}
    from middleware.confirm_middleware import TOKEN_TTL
    return {
        "status": "pending",
        "kind": "http",
        "confirm_token": token,
        "method": entry["method"],
        "path": entry["path"],
        "summary": entry.get("summary", ""),
        "created_at": entry["created_at"],
        "expires_at": entry["created_at"] + TOKEN_TTL,
    }


@router.delete("/{token}")
def cancel_confirm(token: str, request: Request):
    """取消待确认请求（用户拒绝执行）"""
    record = _command_store().get(token)
    if record is not None:
        _require_visible_book(request, record)
        _command_store().remove(token)
        if record.command_name == _NAMED_SCOPE_COMMAND:
            logger.info("[Confirm] 用户已拒绝无票到账命令 (account_id=%s)", record.account_id)
        else:
            logger.info("[Confirm] 用户已拒绝命令: %s (token=%s)", record.summary, token)
        return {"message": f"已取消: {record.summary}", "status": "cancelled"}

    entry = confirm_store.get(token)
    if not _http_card_visible(request, entry):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "确认令牌", "order_id": 0})

    summary = entry.get("summary", "")
    confirm_store.remove(token)
    logger.info("[Confirm] 用户已取消: %s (token=%s)", summary, token)
    return {"message": f"已取消: {summary}", "status": "cancelled"}


@router.post("/{token}")
async def confirm_execute(token: str, request: Request):
    """确认执行

    命令形状：只把记录标成「已批准」，不在这里执行。执行仍由发起方带令牌
    重试完成，这样工具按自己的入参重建命令，返回结构就是工具原本的回执，
    不需要从序列化 payload 反推一个可能不等价的命令。

    HTTP 形状（历史遗留）：通过 httpx 将原始请求转发回本服务，绕过中间件再次拦截。
    """
    record = _command_store().get(token)
    if record is not None:
        _require_visible_book(request, record)
        hit = _command_store().approve(token)
        if not hit:
            # 已被确认过或刚好过期：不重复批准，也不静默当成功
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "确认令牌", "order_id": 0})
        if record.command_name == _NAMED_SCOPE_COMMAND:
            logger.info("[Confirm] 用户已批准无票到账命令 (account_id=%s)", record.account_id)
        else:
            logger.info("[Confirm] 用户已批准命令: %s (token=%s)", record.summary, token)
        return {
            "status": "approved",
            "kind": "command",
            "confirm_token": token,
            "command_name": record.command_name,
            "summary": record.summary,
            "detail": "已允许执行。发起方带确认令牌重试后才会真正落地。",
        }

    entry = confirm_store.get(token)
    if not _http_card_visible(request, entry):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "确认令牌", "order_id": 0})

    # 先从存储中移除，防止重复确认
    summary = entry.get("summary", "")
    confirm_store.remove(token)
    logger.info("[Confirm] 用户已确认: %s (token=%s)，正在执行...", summary, token)

    # 重放请求：使用 httpx 发送回本地服务，带 X-Operator: user 绕过确认中间件
    try:
        import httpx
        method = entry["method"]
        path = entry["path"]
        body = entry.get("body", b"")
        query_string = entry.get("query_string", b"")
        original_headers = entry.get("headers", [])

        # 构建请求 URL
        # 从请求对象获取当前服务的 host:port
        host = request.headers.get("host", "localhost:8000")
        scheme = "http"
        url = f"{scheme}://{host}{path}"
        if query_string:
            url += f"?{query_string.decode('latin-1')}"

        # 构建请求头：保留原始头，但将 X-Operator 改为 user 避免再次拦截
        headers = {}
        for key, val in original_headers:
            key_str = key.decode("latin-1")
            val_str = val.decode("latin-1")
            if key_str.lower() == "x-operator":
                headers["X-Operator"] = "confirmed-by-user"
            elif key_str.lower() in ("host", "content-length", "transfer-encoding"):
                continue  # httpx 会自动设置
            else:
                headers[key_str] = val_str

        # 发送请求：优先使用 ASGI app 直连（测试环境），否则走真实网络
        try:
            _app = request.app
        except AttributeError:
            _app = None

        # 无论走 ASGI 直连还是真实网络，都要把 query_string 拼回 URL
        request_url = path
        if query_string:
            request_url += f"?{query_string.decode('latin-1')}"

        if _app:
            from httpx import ASGITransport
            transport = ASGITransport(app=_app)
            client_kwargs = {"transport": transport, "base_url": "http://testserver", "timeout": 30.0}
        else:
            client_kwargs = {"timeout": 30.0}
            request_url = url

        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.request(
                method=method,
                url=request_url,
                content=body,
                headers=headers,
            )

        logger.info("[Confirm] 执行完成: %s → status=%d", summary, response.status_code)

        # 返回与原始请求相同的状态码和内容
        from fastapi.responses import Response
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )

    except ImportError:
        logger.error("[Confirm] httpx 未安装，无法重放请求")
        raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message="服务器缺少 httpx 依赖，无法执行确认操作")
    except Exception as e:
        logger.error("[Confirm] 重放请求失败: %s", e)
        raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message=f"执行确认操作失败: {e}")