"""单实例排他锁 — 同一工作区同一时刻只允许一个进程持有。

为什么需要它
------------
系统有两类进程会写同一个 `inventory.db`：桌面版主程序（含前端与 HTTP 后端）和
MCP server（stdio，由 AI 工具拉起）。原先的单实例保护只看 8000 端口，而 MCP
不占端口，所以它完全不受约束——两个进程可以同时写同一个库。

锁的粒度是**工作区**：`instance_id` 由工作区路径派生（见 instance_identity），
一个工作区就是一个实例。不同工作区（不同库）互不影响，可并行。

怎么保证「崩溃也能自动释放」
----------------------------
用操作系统级文件锁（Windows 的 msvcrt.locking / POSIX 的 fcntl.flock）：
进程退出（含被强杀）时操作系统自动释放，不会留下需要手工清理的死锁文件。
文件里写 PID 与用途，仅用于报错时告诉用户「是谁占着」，不作为加锁依据——
PID 文件那套做法在强杀时会留下假占用，正是要避免的。

拿不到锁时怎么办
----------------
抛 `InstanceAlreadyRunning`，由调用方决定文案与退出码。默认行为是打印一条
可执行的提示后退出：告诉用户当前是谁在跑、该怎么处理，而不是让第二个进程
带着「能跑」的假象继续去写库。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

LOCK_FILE_NAME = "instance.lock"


class InstanceAlreadyRunning(RuntimeError):
    """同一工作区已有进程持锁。携带持锁者的用途与 PID，供提示文案使用。"""

    def __init__(self, holder: dict, lock_path: str):
        self.holder = holder
        self.lock_path = lock_path
        role = holder.get("role") or "另一个进程"
        pid = holder.get("pid")
        super().__init__(f"{role}（PID {pid}）正在使用本工作区")


class InstanceLock:
    """工作区级排他锁。用 `with InstanceLock(role="mcp"):` 包住进程生命周期。

    锁在进入时获取、退出时释放；进程被强杀时由操作系统回收。
    """

    def __init__(self, role: str, workspace_root: Optional[str] = None):
        self.role = role
        self._workspace_root = workspace_root
        self._handle = None
        self._path: Optional[Path] = None

    def _resolve_path(self) -> Path:
        import workspace

        root = self._workspace_root or workspace.get_workspace_root()
        return Path(root) / LOCK_FILE_NAME

    def acquire(self) -> "InstanceLock":
        path = self._resolve_path()
        path.parent.mkdir(parents=True, exist_ok=True)

        # r+b 而不是 a+b：追加模式会把 seek 后的写入强制移到文件末尾。
        if not path.exists():
            path.touch()
        handle = open(path, "r+b")
        try:
            _lock_file(handle)
        except OSError:
            holder = _read_holder(path)
            handle.close()
            raise InstanceAlreadyRunning(holder, str(path)) from None

        # 拿到锁之后才写自己的身份：先写后抢会让失败者覆盖成功者的信息。
        # 身份写在 sidecar 文件里而不是锁文件里——Windows 的 msvcrt.locking
        # 锁住文件后别的进程连读都读不了，占用者信息放进锁文件就没人读得到。
        info = {"pid": os.getpid(), "role": self.role,
                "executable": sys.executable, "cwd": os.getcwd()}
        _write_holder(path, info)

        self._handle = handle
        self._path = path
        return self

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            _unlock_file(self._handle)
        finally:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def __enter__(self) -> "InstanceLock":
        return self.acquire()

    def __exit__(self, *exc_info) -> None:
        self.release()


def _lock_file(handle) -> None:
    """对文件末尾的保留字节加非阻塞排他锁；拿不到抛 OSError。

    锁文件只承载「有没有人持锁」这一件事，身份信息在同名 .owner 里。
    """
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        # 解锁失败不影响正确性：进程退出时操作系统会回收
        pass


def _read_holder(path: Path) -> dict:
    """读持锁者信息用于报错；读不到就返回空（不因为读不到而误报成没人占用）。

    身份信息存在与锁文件**分开**的 sidecar 文件里：Windows 的 msvcrt.locking
    锁住文件后，别的进程连读都读不了，所以占用者的 PID 与用途不能放在锁文件里。
    """
    try:
        sidecar = path.with_suffix(path.suffix + ".owner")
        with open(sidecar, "rb") as reader:
            text = reader.read().decode("utf-8", "ignore").strip()
        return json.loads(text) if text else {}
    except (OSError, ValueError):
        return {}


def _write_holder(path: Path, info: dict) -> None:
    """把持锁者信息写到 sidecar；写失败不影响加锁（只是提示文案降级）。"""
    try:
        sidecar = path.with_suffix(path.suffix + ".owner")
        with open(sidecar, "w", encoding="utf-8") as writer:
            writer.write(json.dumps(info, ensure_ascii=False))
    except OSError:
        pass


def acquire_or_exit(role: str, workspace_root: Optional[str] = None) -> InstanceLock:
    """获取实例锁；拿不到就打印可执行提示并退出（退出码 1）。

    MCP server 与桌面版主程序都用这个入口：两个进程谁先起谁持锁，
    后起的那个明确告诉用户「谁在占用、该怎么处理」，而不是带着能写的假象继续。
    """
    try:
        return InstanceLock(role=role, workspace_root=workspace_root).acquire()
    except InstanceAlreadyRunning as running:
        holder = running.holder
        lines = [
            "",
            "=" * 62,
            "  本工作区已有实例在运行",
            f"  占用者：{holder.get('role') or '未知'}（PID {holder.get('pid') or '未知'}）",
            f"  工作区：{Path(running.lock_path).parent}",
            "",
            "  同一工作区同一时间只允许一个进程写账。请先关闭已运行的实例：",
            "    · 桌面版：关闭主程序窗口",
            "    · MCP：关闭正在使用它的 AI 工具（如 Qoder）",
            "=" * 62,
            "",
        ]
        print("\n".join(lines))
        sys.exit(1)
