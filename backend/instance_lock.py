"""单实例排他锁 — 同一工作区同一角色只允许一个进程。

要解决的问题
------------
系统一套程序由三类进程组成：桌面版前端、HTTP 后端、MCP server（stdio，由 AI
工具拉起）。这三者**必须能同时存在**——它们是一个整体，缺一不可。

要拦的是**第二份同类进程**：又开一个桌面版、或 AI 工具重复拉起 MCP，
两个进程同时写同一个 `inventory.db`，账会互相踩。

锁的粒度
--------
两个维度：
- **工作区**：`instance_id` 由工作区路径派生（见 instance_identity），一个工作区
  一个实例；不同工作区（不同库）互不影响，可并行。
- **角色**：main（前端+后端主程序）、mcp（MCP server）各有一把独立的锁。
  角色之间不互斥，所以主程序与 MCP 可以同时跑；同一角色只能有一个。

为什么不用「一把总锁」
----------------------
一把总锁会让主程序和 MCP 互相排斥，那是把「一个实例的两个部件」当成「两个实例」，
反而让 AI 与界面不能同时用。

怎么保证「崩溃也能自动释放」
----------------------------
用操作系统级文件锁（Windows 的 msvcrt.locking / POSIX 的 fcntl.flock）：
进程退出（含被强杀）时操作系统自动释放，不会留下需要手工清理的死锁文件。
占用者的 PID 与用途写在旁边的 `.owner` 文件里，仅用于报错时告诉用户「是谁占着」——
不作为加锁依据：PID 文件那套做法在强杀时会留下假占用，正是要避免的。

为什么占用者信息不写进锁文件
----------------------------
Windows 的 msvcrt.locking 锁住文件后，别的进程连读都读不了。把占用者信息写进
锁文件，失败方就永远读不到「是谁占着」，提示只能退化成「另一个进程」。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

# 角色 → (锁文件后缀, 中文名)。中文名只用于提示文案。
ROLES: dict[str, tuple[str, str]] = {
    "main": ("main", "桌面版主程序（前端 + HTTP 后端）"),
    "mcp": ("mcp", "MCP server"),
}


class InstanceAlreadyRunning(RuntimeError):
    """同一工作区的同一角色已有进程持锁。携带持锁者信息，供提示文案使用。"""

    def __init__(self, holder: dict, lock_path: str, role: str):
        self.holder = holder
        self.lock_path = lock_path
        self.role = role
        label = ROLES.get(role, (role, role))[1]
        pid = holder.get("pid")
        super().__init__(f"{label}（PID {pid}）正在使用本工作区")


class InstanceLock:
    """按「工作区 + 角色」加排他锁。用 `with InstanceLock("mcp"):` 包住进程生命周期。

    锁在进入时获取、退出时释放；进程被强杀时由操作系统回收。
    """

    def __init__(self, role: str, workspace_root: Optional[str] = None):
        if role not in ROLES:
            raise ValueError(f"未知角色 {role!r}；合法角色：{sorted(ROLES)}")
        self.role = role
        self._workspace_root = workspace_root
        self._handle = None
        self._path: Optional[Path] = None

    def _resolve_path(self) -> Path:
        import workspace

        root = self._workspace_root or workspace.get_workspace_root()
        slug = ROLES[self.role][0]
        return Path(root) / f"instance.{slug}.lock"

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
            raise InstanceAlreadyRunning(holder, str(path), self.role) from None

        # 拿到锁之后才写自己的身份：先写后抢会让失败者覆盖成功者的信息。
        info = {"pid": os.getpid(), "role": self.role,
                "label": ROLES[self.role][1],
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
    """对锁文件加非阻塞排他锁；拿不到抛 OSError。

    锁文件只承载「有没有人持锁」这一件事，占用者信息在同名 .owner 里。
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


def _owner_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".owner")


def _read_holder(path: Path) -> dict:
    """读持锁者信息用于报错；读不到就返回空（不因为读不到而误报成没人占用）。"""
    try:
        with open(_owner_path(path), "rb") as reader:
            text = reader.read().decode("utf-8", "ignore").strip()
        return json.loads(text) if text else {}
    except (OSError, ValueError):
        return {}


def _write_holder(path: Path, info: dict) -> None:
    """把持锁者信息写到 sidecar；写失败不影响加锁（只是提示文案降级）。"""
    try:
        with open(_owner_path(path), "w", encoding="utf-8") as writer:
            writer.write(json.dumps(info, ensure_ascii=False))
    except OSError:
        pass


def acquire_or_exit(role: str, workspace_root: Optional[str] = None) -> InstanceLock:
    """获取角色锁；拿不到就打印可执行提示并退出（退出码 1）。

    主程序用这个入口：第二个主程序会被明确拒绝，并告诉用户「谁在占用、该怎么处理」，
    而不是带着能写的假象继续去写库。
    """
    try:
        return InstanceLock(role=role, workspace_root=workspace_root).acquire()
    except InstanceAlreadyRunning as running:
        holder = running.holder
        lines = [
            "",
            "=" * 62,
            f"  {ROLES.get(role, (role, role))[1]} 已在运行",
            f"  占用者：PID {holder.get('pid') or '未知'}",
            f"  工作区：{Path(running.lock_path).parent}",
            "",
            "  同一工作区同一角色只允许一个进程。请先关闭已运行的那个：",
            "    · 桌面版：关闭主程序窗口",
            "    · MCP：关闭正在使用它的 AI 工具（如 Qoder）",
            "",
            "  主程序与 MCP 可以同时运行，不受这条限制。",
            "=" * 62,
            "",
        ]
        print("\n".join(lines))
        sys.exit(1)
