"""AI 能力发现接口 — 已下线，指向 MCP 工具清单

系统只接受两种操作入口：前端界面（X-Operator: user）与 MCP 工具。
AI 侧的 HTTP 写通道已关闭，AI 的可用能力由 MCP 的 `tools/list` 直接给出
（工具名、必填参数、合法值都在契约里），不再需要一份 HTTP 端点白名单。

本接口保留一个说明性 GET 而不是直接删路由，是为了让仍在调它的旧客户端
拿到明确指路，而不是一个 404 让人以为是网络问题。
"""

from fastapi import APIRouter

router = APIRouter()


@router.get("/capabilities")
def list_ai_capabilities():
    """告知调用方：能力发现改走 MCP 的 tools/list。"""
    return {
        "status": "retired",
        "note": (
            "AI 侧的 HTTP 写通道已关闭。系统只接受前端界面与 MCP 两种操作入口："
            "AI 请通过 MCP 连接，用 tools/list 读取可用工具（工具名、必填参数、"
            "合法值都在契约里）；前端界面走 HTTP（X-Operator: user），不受影响。"
        ),
        "write_endpoints": [],
    }
