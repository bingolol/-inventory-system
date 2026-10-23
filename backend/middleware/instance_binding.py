"""在业务处理前拒绝缺少实例身份或目标错配的请求。"""

from starlette.datastructures import Headers
from starlette.responses import JSONResponse


class InstanceBindingMiddleware:
    def __init__(self, app, identity):
        self.app = app
        self.identity = identity

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            supplied = Headers(scope=scope).get("x-instance-id")
            writing = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
            if (writing or supplied) and supplied != self.identity["instance_id"]:
                response = JSONResponse(status_code=409, content={"error": {
                    "code": "INSTANCE_MISMATCH",
                    "message": "实例身份缺失或与目标不一致，请核对连接后重试。",
                    "action": "check_connection",
                }})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
