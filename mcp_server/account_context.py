"""账本上下文管理 — MCP server 全局会话状态

MCP server 在单个进程内服务一个端侧 agent, agent 可能跨多轮对话操作多个账本。
本模块维护"当前账本 ID", 所有 tool 调用时自动注入, 避免 agent 每次都传 account_id。

初始化策略:
- 启动时从环境变量 MCP_ACCOUNT_ID 读取 (可选)
- 未明确设置时保持未选择，不使用数据库第一个账本
- agent 可通过 set_current_account tool 切换
"""
import os
import threading

from database import SessionLocal
import models
from instance_identity import get_runtime_identity, InstanceMismatchError
from errors import BusinessError, ErrorCode


_lock = threading.Lock()
_current_account_id: int = 0
_process_identity = get_runtime_identity()


def init_default_account() -> int:
    """只接受同时配置实例与账本的显式绑定，否则保持未选择。"""
    global _current_account_id

    with _lock:
        _current_account_id = 0
    env_id = os.environ.get("MCP_ACCOUNT_ID")
    if env_id:
        set_current_account_id(int(env_id), os.environ.get("MCP_INSTANCE_ID"))
        return get_current_account_id()
    return 0


def get_current_account_id() -> int:
    """获取当前账本 ID。若为 0 表示尚未初始化。"""
    with _lock:
        return _current_account_id


def get_connection_context() -> dict:
    """发现身份及可选账本，尚未选账本时也可调用。"""
    if get_runtime_identity() != _process_identity:
        raise InstanceMismatchError("助手进程的工作区已改变，请重启助手连接后重新选择账本。")
    with SessionLocal() as db:
        accounts = list_all_accounts(db)
    current = get_current_account_id()
    return {"identity": dict(_process_identity), "accounts": accounts,
            "current_account": next((item for item in accounts if item["id"] == current), None)}


def set_current_account_id(account_id: int, instance_id: str) -> None:
    """核对实例和账本存在后切换，失败时保留原选择。"""
    global _current_account_id
    context = get_connection_context()
    if instance_id != context["identity"]["instance_id"]:
        raise InstanceMismatchError("助手目标实例不匹配，请先读取连接信息并核对软件显示的实例。")
    if type(account_id) is not int or not any(item["id"] == account_id for item in context["accounts"]):
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            message="目标账本不存在，请从连接信息中明确选择账本。",
            data={"account_id": account_id, "available_accounts": context["accounts"]},
        )
    with _lock:
        _current_account_id = account_id


def require_account_id() -> int:
    """获取当前账本 ID, 若为 0 则抛错 (供 tool 调用前置校验)。"""
    context = get_connection_context()
    aid = context["current_account"]["id"] if context["current_account"] else 0
    if not aid:
        raise RuntimeError(
            "未设置当前账本。请先调用 set_current_account 工具选择账本, "
            "并提供经核对的 instance_id。"
        )
    return aid


def list_all_accounts(db) -> list:
    """列出所有账本 (供 agent 选择)。"""
    accounts = db.query(models.Account).order_by(models.Account.id.asc()).all()
    return [
        {
            "id": a.id,
            "name": a.name,
            "code": a.code,
            "type": a.type,
            "taxpayer_type": getattr(a, "taxpayer_type_l3", None),
        }
        for a in accounts
    ]
