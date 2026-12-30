"""MCP server 入口 — stdio 传输

启动方式:
    python -m mcp_server.server

也由 Electron 主进程 spawn (随系统启动)。

职责:
1. 初始化账本上下文
2. 注册 tools / resources / prompts
3. 跑 MCP stdio main loop
"""
import asyncio
import contextlib
import json
import logging
import sys
import time
from pathlib import Path

# 把 backend 目录加入 sys.path, 让 mcp_server 能 import commands/policy/reports
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    # 打包态：backend 与仓库根都解在 _MEIPASS 下（mcp_server.spec 的 pathex/datas 决定）
    _MEIPASS = Path(sys._MEIPASS)
    _BACKEND_DIR = _MEIPASS / "backend"
    _REPO_ROOT = _MEIPASS
else:
    _BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
    _REPO_ROOT = Path(__file__).resolve().parent.parent

for _path in (str(_BACKEND_DIR), str(_REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from mcp.server import Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.types import (
    Tool, ResourcesCapability, ResourceTemplate, PromptsCapability,
    Prompt, PromptArgument, GetPromptResult, PromptMessage,
    TextContent, CallToolResult, ServerCapabilities, ToolsCapability,
)

from . import account_context
from . import tools
from . import tool_dispatcher
from . import resources as resources_mod
from . import prompts as prompts_mod
from commands.confirmation import ConfirmationRequired
from errors import BusinessError, ErrorCode
from database import init_db

logger = logging.getLogger("mcp_server")

# 初始化数据库 (WAL 模式 + 自动迁移 + 触发器, 幂等)
def _init_database():
    """确保数据库 schema 最新、WAL 模式已开启、写保护触发器已就绪。

    迁移模块用 print 输出进度，而 stdio 通道的 stdout 是 JSON-RPC 协议通道，
    初始化期间把 stdout 指向 stderr，避免迁移提示混进协议流。
    """
    try:
        with contextlib.redirect_stdout(sys.stderr):
            init_db()
        logger.info("MCP server 数据库初始化完成 (WAL + 迁移 + 触发器)")
    except Exception:
        logger.exception("数据库未通过初始化检查，拒绝启动助手")
        raise

# 初始化账本上下文
def _init_context():
    """初始化显式配置的绑定；未配置时等待助手选择。"""
    try:
        aid = account_context.init_default_account()
        logger.info(f"MCP server 账本选择: account_id={aid}（0表示尚未选择）")
    except Exception as e:
        logger.warning(f"初始化默认账本失败: {e}")


server = Server("inventory-mcp")


# ──────────────────────────────────────────────────────────────
# Tools
# ──────────────────────────────────────────────────────────────
@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name=t["name"],
            description=t["description"],
            inputSchema=t["inputSchema"],
        )
        for t in tools.TOOL_TEMPLATES
    ]


def _register_call_tool():
    """注册工具调用入口，并关掉 SDK 自带的契约校验。

    入参校验由各工具自己的后端输入模型负责，报错走六段式错误协议（错误码、
    合法值、ai_instruction）。SDK 的契约校验抢在工具之前执行，与本服务有两处冲突：
    confirm_token 这类信封字段不在工具契约里，带令牌重试会被它当成多余字段拒掉，
    前端已批准的不可逆操作就永远落不了地；它返回的又是一句没有错误码的英文原文。
    旧版 SDK 没有这个开关，本来就不做契约校验。
    """
    try:
        return server.call_tool(validate_input=False)
    except TypeError:
        return server.call_tool()


@_register_call_tool()
async def call_tool(name: str, arguments: dict):
    """执行 tool 调用。

    返回类型:
        成功: list[TextContent]  (默认 isError=False)
        失败: CallToolResult(isError=True, content=[TextContent(...)])
              必须显式设置 isError=True, 否则 client 端 is_error=False,
              导致 period 格式校验等 BusinessError 被误判为成功。
    """
    handler = tools.TOOL_HANDLERS.get(name)
    if not handler:
        # 名字拼错时给相近候选，助手能直接重试，不用先去翻全量工具表。
        suggestions = tools.suggest_tool_names(name)
        message = f"未知 tool: {name}"
        if suggestions:
            message += f"；是不是想调用：{'、'.join(suggestions)}"
        else:
            message += "；可用 get_tool_map 查全量工具名"
        return CallToolResult(
            isError=True,
            content=[TextContent(
                type="text",
                text=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
            )],
        )

    try:
        # 确认令牌由 AI 在重试时通过参数带回来，放进上下文供命令层确认闸消费。
        # 取走后要从 arguments 里移除：工具契约没有这个字段，留着会被 extra=forbid 拒掉。
        token = arguments.pop("confirm_token", None) if isinstance(arguments, dict) else None
        tools.validate_write_arguments(name, arguments)
        with contextlib.ExitStack() as stack:
            stack.enter_context(tool_dispatcher.confirmation_token(token))
            # 页面提示自行核当前真实主体/会话及其已授权来源；尚未选账也只可获得自己的提示。
            if name not in {"get_connection_context", "set_current_account", "get_tool_map", "get_enums",
                            "get_ui_context"}:
                from database import SessionLocal
                from ledger_authority import ledger_authority_scope
                from ledger_identity import ledger_write_scope

                with SessionLocal() as session:
                    scope = account_context.require_selected_authority(session, read_only=True)
                stack.enter_context(ledger_authority_scope(scope))
                stack.enter_context(ledger_write_scope((scope.account_id, scope.ledger_uid)))
            result = handler(arguments)
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))]
    except ConfirmationRequired as pending:
        # 不可逆操作没有用户确认过：不是失败，是「已提交待确认」。
        # 令牌回传给 AI 是安全的——它只证明「知道这条记录」，放行看的是前端写入的
        # 批准时间。AI 自己带令牌重试没有用户点过确认，闸会再拦一次。
        return CallToolResult(
            isError=False,
            content=[TextContent(
                type="text",
                text=json.dumps({
                    "ok": True,
                    "status": "pending_confirmation",
                    "confirm_token": pending.token,
                    "summary": pending.summary,
                    "expires_at": pending.expires_at,
                    "expires_in_seconds": max(int(pending.expires_at - time.time()), 0),
                    "ai_instruction": (
                        "该操作不可逆，未执行。请告诉用户到界面核对后点确认；"
                        "之后用 get_pending_confirmations 查看 approved 是否为 true。"
                        "只有用户确认、原意未变、账本和事实一致时才带 confirm_token 重试原工具。"
                        "用户改口或暂缓，不要执行旧请求。过期或结果不明先查原单和待办，不要自动补录。"
                    ),
                }, ensure_ascii=False, default=str),
            )],
        )
    except BusinessError as e:
        err = tool_dispatcher.format_business_error(e)
    except Exception:
        logger.exception("tool %s 执行失败", name)
        err = tool_dispatcher.format_business_error(BusinessError(code=ErrorCode.INTERNAL_ERROR))
    return CallToolResult(
        isError=True,
        content=[TextContent(
            type="text",
            text=json.dumps({"ok": False, "error": err}, ensure_ascii=False, default=str),
        )],
    )


# ──────────────────────────────────────────────────────────────
# Resources
# ──────────────────────────────────────────────────────────────
@server.list_resources()
async def list_resources() -> list:
    # 静态资源列表 (URI 模板需要 agent 自行填充)
    return []


@server.list_resource_templates()
async def list_resource_templates() -> list[ResourceTemplate]:
    return [
        ResourceTemplate(
            uriTemplate=t["uriTemplate"],
            name=t["name"],
            description=t["description"],
            mimeType=t["mimeType"],
        )
        for t in resources_mod.RESOURCE_TEMPLATES
    ]


@server.read_resource()
async def read_resource(uri) -> str:
    # MCP 把 uri 作为 AnyUrl 对象传入, 转成字符串
    uri_str = str(uri)
    try:
        result = resources_mod.read_resource(uri_str)
        return json.dumps(result, ensure_ascii=False, default=str)
    except BusinessError as e:
        # 与 call_tool 同构: BusinessError 走 6 字段结构, 不能拍平成一句话
        err = tool_dispatcher.format_business_error(e)
        return json.dumps({"error": err}, ensure_ascii=False, default=str)
    except Exception as e:
        logger.exception(f"read_resource {uri_str} 失败")
        return f'{{"error": "{type(e).__name__}: {str(e)}"}}'


# ──────────────────────────────────────────────────────────────
# Prompts
# ──────────────────────────────────────────────────────────────
@server.list_prompts()
async def list_prompts() -> list[Prompt]:
    return [
        Prompt(
            name=p["name"],
            description=p["description"],
            arguments=[
                PromptArgument(name=a["name"], description=a["description"], required=a.get("required", False))
                for a in p.get("arguments", [])
            ],
        )
        for p in prompts_mod.PROMPT_TEMPLATES
    ]


@server.get_prompt()
async def get_prompt(name: str, arguments: dict) -> GetPromptResult:
    try:
        result = prompts_mod.get_prompt(name, arguments)
        messages = []
        for m in result["messages"]:
            content = m["content"]
            if content["type"] == "text":
                messages.append(PromptMessage(
                    role=m["role"],
                    content=TextContent(type="text", text=content["text"]),
                ))
            else:
                # 其他类型暂时按 text 处理
                messages.append(PromptMessage(
                    role=m["role"],
                    content=TextContent(type="text", text=str(content)),
                ))
        return GetPromptResult(messages=messages)
    except BusinessError as e:
        # 属期政策无法判定等结构化错误: 6 字段与 ai_instruction 原样给到 agent
        err = tool_dispatcher.format_business_error(e)
        return GetPromptResult(
            messages=[PromptMessage(
                role="assistant",
                content=TextContent(
                    type="text",
                    text=json.dumps({"ok": False, "error": err}, ensure_ascii=False, default=str),
                ),
            )]
        )
    except Exception as e:
        logger.exception(f"get_prompt {name} 失败")
        return GetPromptResult(
            messages=[PromptMessage(
                role="assistant",
                content=TextContent(type="text", text=f"prompt 渲染失败: {type(e).__name__}: {str(e)}"),
            )]
        )


# ──────────────────────────────────────────────────────────────
# main 入口
# ──────────────────────────────────────────────────────────────
async def main():
    # 配置日志 (写 stderr, 不污染 stdout stdio 通信)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        stream=sys.stderr,
    )

    # 工作区排他锁：与桌面版主程序共用一把锁，同一工作区只允许一个进程写账。
    # 拿不到锁时把提示写到 stderr 并退出——stdout 是 JSON-RPC 协议通道，不能碰。
    from instance_lock import InstanceAlreadyRunning, InstanceLock

    try:
        instance_lock = InstanceLock(role="mcp").acquire()
    except InstanceAlreadyRunning as running:
        holder = running.holder
        print(
            f"inventory-mcp 未启动：本工作区已有另一个 MCP 在运行"
            f"（PID {holder.get('pid') or '未知'}）。"
            f"同一工作区同一角色只允许一个进程；桌面版主程序不受此限，可同时运行。"
            f"请先关闭正在使用 MCP 的 AI 工具（如 Qoder）。",
            file=sys.stderr,
        )
        sys.exit(1)

    from pathlib import Path
    import workspace
    from database import configure_runtime_authority
    from workspace_seal import acquire_runtime_authority, restore_identity_epoch

    try:
        root = Path(workspace.get_workspace_root())
        with contextlib.ExitStack() as stack:
            if not workspace.get_test_run_id() or restore_identity_epoch(root) is not None:
                authority = stack.enter_context(acquire_runtime_authority(root))
                configure_runtime_authority(authority)
            _init_database()
            from commands.runtime import initialize_business_runtime
            initialize_business_runtime()
            _init_context()
            async with stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    InitializationOptions(
                        server_name="inventory-mcp",
                        server_version="0.1.0",
                        capabilities=ServerCapabilities(
                            tools=ToolsCapability(), resources=ResourcesCapability(),
                            prompts=PromptsCapability(), logging=None,
                        ),
                    ),
                )
    finally:
        instance_lock.release()


if __name__ == "__main__":
    asyncio.run(main())
