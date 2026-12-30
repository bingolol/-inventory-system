"""不连接业务数据库、不创建文件的本地实例及恢复身份接口。"""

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
    """把「数据在哪」转换成非凭据标识，不公开本机路径。

    身份只由工作区（数据目录）决定，**不含程序安装路径**：
    判据要回答的是「这是不是同一份账本」，而不是「程序装在哪」。
    把安装路径混进来会让换装、换目录、升级重装都变成「换了实例」，
    明明同一个数据库却把用户所有请求拦掉——那不是保护，是误伤。

    project_root 保留在签名里供调用方兼容，但不参与身份计算。
    """
    workspace_id = workspace_id_for(workspace_root)
    if __package__:
        from .workspace_seal import restore_identity_epoch
    else:
        from workspace_seal import restore_identity_epoch

    epoch = restore_identity_epoch(Path(workspace_root))
    if epoch is None:
        epoch = _owned_test_epoch(Path(workspace_root))
    if epoch is None:
        # 旧未迁库只保持可识别，不在读取身份时建库或授予写权。
        return {"protocol_version": 1, "instance_id": workspace_id, "workspace_id": workspace_id}
    instance_id = hashlib.sha256(f"{workspace_id}:{epoch}".encode("ascii")).hexdigest()
    return {"protocol_version": 2, "instance_id": instance_id, "workspace_id": workspace_id,
            "restore_epoch": epoch}


def workspace_id_for(workspace_root) -> str:
    """工作区位置权威短标识；可用于离线比对，不读取或初始化该工作区。"""
    workspace = os.path.normcase(str(Path(workspace_root).resolve()))
    return hashlib.sha256(workspace.encode("utf-8")).hexdigest()


def _owned_test_epoch(root: Path) -> str | None:
    # 测试进程可使用已有的独立工作区所有权标记；生产启动还需真实的控制租约和数据库封印。
    # 从同一测试清单推导，不把没有标记的旧库或任何用户传入的数字号升级为权限。
    try:
        marker = json.loads((root / ".inventory-test-workspace.json").read_text(encoding="utf-8"))
        run_id = marker.get("run_id")
        if marker.get("root") != str(root.resolve()) or not isinstance(run_id, str) or not run_id:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return hashlib.sha256(("isolated-workspace:" + run_id).encode()).hexdigest()[:32]


def get_restore_epoch() -> str:
    epoch = get_runtime_identity().get("restore_epoch")
    if not epoch:
        raise InstanceMismatchError("当前工作区尚未核实恢复代际，不能登录或刷新旧会话。")
    return epoch


def require_matching_identity(expected, response):
    """仅允许复用已证明指向同一份数据的健康服务。"""
    if (not isinstance(response, dict) or response.get("status") != "ok"
            or response.get("identity") != expected):
        raise InstanceMismatchError(
            "服务指向的数据位置与所选不一致，请关闭错误实例或选择正确的数据位置。"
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
