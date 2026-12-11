"""实例锁：同一工作区的同一角色只允许一个进程，角色之间可以并存。

要守住的两件事：
1. 主程序与 MCP 必须能同时跑（它们是一个实例的两个部件，不是两个实例）
2. 同类进程不能有第二个（又开一个桌面版、或 AI 工具重复拉起 MCP）
"""
import json
import os
from pathlib import Path

import pytest

from instance_lock import InstanceAlreadyRunning, InstanceLock, ROLES


@pytest.fixture
def workspace(tmp_path):
    return str(tmp_path)


class Test角色内互斥:
    def test_第二个主程序拿不到锁(self, workspace):
        first = InstanceLock(role="main", workspace_root=workspace).acquire()
        try:
            with pytest.raises(InstanceAlreadyRunning) as blocked:
                InstanceLock(role="main", workspace_root=workspace).acquire()
            assert blocked.value.holder.get("pid") == os.getpid()
        finally:
            first.release()

    def test_第二个mcp拿不到锁(self, workspace):
        first = InstanceLock(role="mcp", workspace_root=workspace).acquire()
        try:
            with pytest.raises(InstanceAlreadyRunning):
                InstanceLock(role="mcp", workspace_root=workspace).acquire()
        finally:
            first.release()

    def test_释放后可以重新拿到(self, workspace):
        InstanceLock(role="main", workspace_root=workspace).acquire().release()
        again = InstanceLock(role="main", workspace_root=workspace).acquire()
        try:
            assert again.role == "main"
        finally:
            again.release()


class Test角色间并存:
    def test_主程序与mcp可以同时持锁(self, workspace):
        """这条是核心判据：一个实例的两个部件必须能同时跑。"""
        main_lock = InstanceLock(role="main", workspace_root=workspace).acquire()
        try:
            mcp_lock = InstanceLock(role="mcp", workspace_root=workspace).acquire()
            try:
                assert main_lock.role == "main"
                assert mcp_lock.role == "mcp"
            finally:
                mcp_lock.release()
        finally:
            main_lock.release()

    def test_不同工作区互不影响(self, tmp_path):
        """锁的粒度是工作区：两个库各自可以有一个主程序。"""
        a = tmp_path / "ws-a"
        b = tmp_path / "ws-b"
        a.mkdir()
        b.mkdir()

        lock_a = InstanceLock(role="main", workspace_root=str(a)).acquire()
        lock_b = InstanceLock(role="main", workspace_root=str(b)).acquire()
        try:
            assert lock_a.role == lock_b.role == "main"
        finally:
            lock_a.release()
            lock_b.release()


class Test占用者信息:
    def test_占用者信息落在sidecar(self, workspace):
        """Windows 锁住文件后别人连读都读不了，身份必须写在旁边。"""
        lock = InstanceLock(role="main", workspace_root=workspace).acquire()
        try:
            lock_path = Path(workspace) / "instance.main.lock"
            owner_path = lock_path.with_suffix(lock_path.suffix + ".owner")
            assert lock_path.exists()
            assert owner_path.exists()
            info = json.loads(owner_path.read_text(encoding="utf-8"))
            assert info["role"] == "main"
            assert info["pid"] == os.getpid()
            assert info["label"] == ROLES["main"][1]
        finally:
            lock.release()

    def test_两个角色的锁文件互不覆盖(self, workspace):
        main_lock = InstanceLock(role="main", workspace_root=workspace).acquire()
        mcp_lock = InstanceLock(role="mcp", workspace_root=workspace).acquire()
        try:
            main_owner = Path(workspace) / "instance.main.lock.owner"
            mcp_owner = Path(workspace) / "instance.mcp.lock.owner"
            assert json.loads(main_owner.read_text(encoding="utf-8"))["role"] == "main"
            assert json.loads(mcp_owner.read_text(encoding="utf-8"))["role"] == "mcp"
        finally:
            main_lock.release()
            mcp_lock.release()


class Test参数校验:
    def test_未知角色明确拒绝(self, workspace):
        with pytest.raises(ValueError, match="未知角色"):
            InstanceLock(role="frontend", workspace_root=workspace)
