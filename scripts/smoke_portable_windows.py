"""从只含一个 exe 的目录启动，验证隔离工作区中的 Windows 单文件产物。"""
import argparse
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from portable_support import MCP_EXE, configure_cli_output, print_status, require_x64_exe
from test_support.runtime import OwnedTestWorkspace


def _get(url):
    with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
        return response.read()


def _wait(url, process, run_id):
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"桌面程序提前退出，退出码：{process.returncode}")
        try:
            data = json.loads(_get(url + "/api/health"))
        except URLError:
            time.sleep(1)
            continue
        if data["test_run_id"] != run_id:
            raise RuntimeError("健康接口不属于本次测试，不会继续操作。")
        return data["identity"]
    raise TimeoutError("单文件桌面版未就绪。")


@contextmanager
def _start(exe, environment):
    process = subprocess.Popen([str(exe)], cwd=exe.parent, env=environment)
    try:
        yield process
    finally:
        if process.poll() is None:
            # 只结束此脚本亲自启动的测试程序树，避免 one-file 启动器残留后端。
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                check=False, capture_output=True, timeout=30,
            )
            process.wait(timeout=30)


async def _probe_mcp(exe, environment):
    # 与真实 AI 客户端使用同一个独立 stdio 入口；只握手及列出工具，不调用写账。
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(command=str(exe), env=environment)
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            init = await session.initialize()
            if init.serverInfo.name != "inventory-mcp":
                raise RuntimeError("单文件版解出的程序不是进销存 MCP。")
            if not (await session.list_tools()).tools:
                raise RuntimeError("单文件版 MCP 没有提供工具。")


async def _mcp_smoke(exe, environment):
    await asyncio.wait_for(_probe_mcp(exe, environment), timeout=90)


def smoke(exe):
    if sys.platform != "win32":
        raise RuntimeError("此验收必须在 Windows 上执行。")
    if exe.name != "进销存.exe":
        raise RuntimeError("主程序文件名必须是进销存.exe。")
    require_x64_exe(exe)

    with OwnedTestWorkspace() as work:
        drop = work.root / "单文件 拷贝目录"
        drop.mkdir()
        copied = drop / exe.name
        shutil.copy2(exe, copied)
        assert list(drop.iterdir()) == [copied]
        for name in ("appdata", "localappdata", "profile"):
            (work.root / name).mkdir()

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        environment = dict(work.environment(), INVENTORY_PORT=str(port),
                           APPDATA=str(work.root / "appdata"),
                           LOCALAPPDATA=str(work.root / "localappdata"),
                           USERPROFILE=str(work.root / "profile"))
        environment.pop("SKIP_HARD_CONSTRAINTS", None)

        url = f"http://127.0.0.1:{port}"
        with _start(copied, environment) as app:
            first_identity = _wait(url, app, work.run_id)
            html = _get(url + "/").decode("utf-8")
            js = re.search(r'src="(/assets/[^"]+\.js)"', html)
            if not js or not _get(url + js.group(1)):
                raise RuntimeError("内置前端脚本未能读取。")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if app.poll() is not None:
                    raise RuntimeError("单文件桌面窗口进程已提前退出。")
                helper = next((work.root / "portable-mcp").glob(f"*/{MCP_EXE}"), None)
                if helper is not None:
                    require_x64_exe(helper)
                    asyncio.run(_mcp_smoke(helper, environment))
                    break
                time.sleep(1)
            else:
                raise RuntimeError("没有找到单文件版解包的 MCP。")
            if not (work.root / "inventory.db").is_file():
                raise RuntimeError("指定测试工作区没有建立账本。")

        with _start(copied, environment) as app:
            if _wait(url, app, work.run_id) != first_identity:
                raise RuntimeError("重启后账本实例身份改变。")
        if any(item.name != copied.name for item in drop.iterdir()):
            raise RuntimeError("运行时在被拷贝 exe 的旁边生成了文件。")
    print_status("Windows 单文件冒烟通过：隔离账套、首页、MCP 握手与工具列表、重启身份一致；GUI 渲染仍需人工确认。")


if __name__ == "__main__":
    configure_cli_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    args = parser.parse_args()
    smoke(args.exe.resolve(strict=True))
