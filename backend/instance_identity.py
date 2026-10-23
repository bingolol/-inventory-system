"""不连接数据库、不创建文件的本地实例身份接口。"""

import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


class InstanceMismatchError(RuntimeError):
    """服务身份不属于调用方选定的项目与工作区。"""


def get_runtime_identity():
    """读取本进程选定的位置；不初始化数据库或工作区。"""
    if __package__:
        from . import workspace
    else:
        import workspace
    project = (Path(sys.executable).parent if workspace.is_frozen()
               else Path(__file__).resolve().parent.parent)
    return build_identity(project, workspace.get_workspace_root())


def build_identity(project_root, workspace_root):
    """将项目与工作区位置转换为非凭据标识，不公开本机路径。"""
    project = os.path.normcase(str(Path(project_root).resolve()))
    workspace = os.path.normcase(str(Path(workspace_root).resolve()))
    return {
        "protocol_version": 1,
        "instance_id": hashlib.sha256(
            f"inventory-system\0{project}\0{workspace}".encode("utf-8")
        ).hexdigest(),
        "workspace_id": hashlib.sha256(workspace.encode("utf-8")).hexdigest(),
    }


def require_matching_identity(expected, response):
    """仅允许复用已证明属于同一项目和工作区的健康服务。"""
    if (not isinstance(response, dict) or response.get("status") != "ok"
            or response.get("identity") != expected):
        raise InstanceMismatchError(
            "服务身份与所选项目或工作区不一致，请关闭错误实例或选择正确的数据位置。"
        )


def probe_backend(expected, health_url, *, opener=urlopen):
    """连接不到服务返回False，身份不明或错配的服务明确拒绝。"""
    try:
        with opener(health_url, timeout=2) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise InstanceMismatchError("端口上的服务响应异常，无法核实实例身份。") from error
    except (URLError, TimeoutError, ConnectionError):
        return False
    except (ValueError, UnicodeError) as error:
        raise InstanceMismatchError("端口上的服务未返回有效实例身份。") from error
    require_matching_identity(expected, payload)
    return True
