"""实例锁：同一工作区同一时刻只允许一个进程持锁。

判据不靠读代码推断：
- 第一个锁能拿到，第二个拿不到并抛 InstanceAlreadyRunning
- 占用者信息（PID/用途）能被失败方读到，用于提示文案
- 释放后可以重新拿到（进程退出即释放，不留死锁）
"""
import os
import tempfile
from pathlib import Path

import pytest

from instance_lock import (
    InstanceAlreadyRunning, InstanceLock, LOCK_FILE_NAME,
)


@pytest.fixture
def workspace(tmp_path):
    """独立工作区：每个用例一个临时目录，互不干扰。"""
    return str(tmp_path)


class Test排他:
    def test_第二个锁拿不到(self, workspace):
        first = InstanceLock(role="主程序", workspace_root=workspace).acquire()
        try:
            with pytest.raises(InstanceAlreadyRunning) as blocked:
                InstanceLock(role="MCP server", workspace_root=workspace).acquire()
            # 提示要能说清是谁占着，否则用户不知道该关哪个
            assert blocked.value.holder.get("role") == "主程序"
            assert blocked.value.holder.get("pid") == os.getpid()
        finally:
            first.release()

    def test_释放后可以重新拿到(self, workspace):
        first = InstanceLock(role="主程序", workspace_root=workspace).acquire()
        first.release()

        again = InstanceLock(role="MCP server", workspace_root=workspace).acquire()
        try:
            assert again.role == "MCP server"
        finally:
            again.release()

    def test_不同工作区互不影响(self, tmp_path):
        """锁的粒度是工作区：两个库各自可以有一个进程持锁。"""
        a = tmp_path / "ws-a"
        b = tmp_path / "ws-b"
        a.mkdir()
        b.mkdir()

        lock_a = InstanceLock(role="主程序", workspace_root=str(a)).acquire()
        lock_b = InstanceLock(role="MCP server", workspace_root=str(b)).acquire()
        try:
            assert lock_a.role == "主程序"
            assert lock_b.role == "MCP server"
        finally:
            lock_a.release()
            lock_b.release()


class Test占用者信息:
    def test_占用者信息落在sidecar而不是锁文件(self, workspace):
        """Windows 锁住文件后别的进程连读都读不了，所以身份必须写在旁边。"""
        lock = InstanceLock(role="主程序", workspace_root=workspace).acquire()
        try:
            lock_path = Path(workspace) / LOCK_FILE_NAME
            owner_path = lock_path.with_suffix(lock_path.suffix + ".owner")
            assert lock_path.exists()
            assert owner_path.exists(), "占用者信息应写在 .owner 文件"
            import json
            info = json.loads(owner_path.read_text(encoding="utf-8"))
            assert info["role"] == "主程序"
            assert info["pid"] == os.getpid()
        finally:
            lock.release()

    def test_锁文件只占一位不写内容(self, workspace):
        """锁文件只承载「有没有人持锁」，不写身份——写进去别人也读不到。"""
        lock = InstanceLock(role="主程序", workspace_root=workspace).acquire()
        try:
            lock_path = Path(workspace) / LOCK_FILE_NAME
            assert lock_path.stat().st_size <= 1
        finally:
            lock.release()
