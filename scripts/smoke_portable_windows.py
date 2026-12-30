"""从只含一个 exe 的目录启动，验证隔离工作区中的 Windows 单文件产物。"""
import argparse
import asyncio
from contextlib import contextmanager
import json
import hashlib
import os
import secrets
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener, Request


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from portable_support import MCP_EXE, configure_cli_output, print_status, require_x64_exe
from test_support.runtime import OwnedTestWorkspace


def _get(url):
    with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
        return response.read()


def _wait(url, process, run_id, root):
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
        identity = data.get("identity", {})
        workspace_id = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf-8")).hexdigest()
        epoch = identity.get("restore_epoch")
        if (identity.get("protocol_version") != 2 or identity.get("workspace_id") != workspace_id
                or not isinstance(epoch, str) or not epoch
                or identity.get("instance_id") != hashlib.sha256(f"{workspace_id}:{epoch}".encode("ascii")).hexdigest()):
            raise RuntimeError("不能核实单文件测试工作区实际恢复代际及实例身份。")
        return identity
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


def _json(url, *, method="GET", data=None, headers=None):
    request = Request(url, data=json.dumps(data).encode("utf-8") if data is not None else None,
                      method=method, headers={"Content-Type": "application/json", **(headers or {})})
    with build_opener(ProxyHandler({})).open(request, timeout=20) as response:
        return json.load(response)


async def _probe_mcp(exe, environment, identity, expected_book=None):
    # No external-client settings or secret delivery. Only this exact synthetic
    # helper process is launched; the production DPAPI pairing code owns secrets.
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(command=str(exe), env=environment, cwd=str(exe.parent))
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            init = await session.initialize()
            if init.serverInfo.name != "inventory-mcp":
                raise RuntimeError("单文件版解出的程序不是进销存 MCP。")
            if not (await session.list_tools()).tools:
                raise RuntimeError("单文件版 MCP 没有提供工具。")
            result = await session.call_tool("get_connection_context", {})
            if expected_book is None:
                if not result.isError:
                    raise RuntimeError("未经批准或已撤回的设备不应发现任何账本。")
                return
            if result.isError:
                raise RuntimeError("真实合成配对后仍不能发现授权账本。")
            value = json.loads(result.content[0].text)
            if value.get("identity") != identity or len(value.get("accounts", [])) != 1:
                raise RuntimeError("实际 MCP 发现的实例或权限范围不匹配。")
            book = value["accounts"][0]
            if (book["id"], book["ledger_uid"]) != (expected_book["id"], expected_book["ledger_uid"]):
                raise RuntimeError("实际 MCP 选错账本。")
            bound = await session.call_tool("set_current_account", {
                "account_id": book["id"], "ledger_uid": book["ledger_uid"],
                "instance_id": identity["instance_id"],
            })
            if bound.isError:
                raise RuntimeError("实际授权账本无法选择。")
            read = await session.call_tool("list_products", {})
            if read.isError or json.loads(read.content[0].text).get("products") != []:
                raise RuntimeError("真实合成空账的授权只读结果不符。")


def _paired_smoke(url, helper, environment, identity):
    # Register a new synthetic administrator only after /health proved the
    # test-run marker, path-derived workspace identity, and restoration epoch.
    outer = {"X-Instance-ID": identity["instance_id"], "X-Operator": "user"}
    owner = _json(url + "/api/auth/register", method="POST", headers=outer, data={
        "username": "PortableSmoke", "password": "Test-" + secrets.token_urlsafe(20),
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    authenticated = {**outer, "Authorization": "Bearer " + owner["access_token"]}
    accounts = _json(url + "/api/accounts", headers=authenticated)
    if not isinstance(accounts, list) or len(accounts) != 1:
        raise RuntimeError("崭新合成账没有唯一初始账套。")
    book = accounts[0]
    selected = {**authenticated, "X-Account-ID": str(book["id"]), "X-Ledger-UID": book["ledger_uid"],
                "X-Ledger-Revision": str(book["lifecycle_revision"]),
                "X-Ledger-Grant": book["membership_generation"]}
    asyncio.run(asyncio.wait_for(_probe_mcp(helper, environment, identity), timeout=90))
    created = _json(url + "/api/mcp-access", method="POST", headers=selected,
                    data={"client_name": "单文件合成验收", "access": "read"})
    paired_id = created["pairing_id"]
    paired_environment = dict(environment, INVENTORY_MCP_PAIRING_ID=paired_id)
    try:
        if created["status"] != "pending" or len(created["code"]) != 8:
            raise RuntimeError("真实合成授权未进入待批准状态。")
        asyncio.run(asyncio.wait_for(_probe_mcp(helper, paired_environment, identity), timeout=90))
        approved = _json(url + f"/api/mcp-access/{paired_id}/approve", method="POST",
                         headers=selected, data={"code": created["code"]})
        if approved.get("status") != "approved" or approved.get("access") != "read":
            raise RuntimeError("真实合成只读授权未获批准。")
        asyncio.run(asyncio.wait_for(_probe_mcp(helper, paired_environment, identity, book), timeout=90))
    finally:
        # Real revoke and deletion of the one synthetic DPAPI entry created
        # by this script. Never remove another grant, or any global directory.
        removed = _json(url + f"/api/mcp-access/{paired_id}", method="DELETE", headers=authenticated)
        if removed.get("status") != "revoked" or removed.get("local_secret_removed") is not True:
            raise RuntimeError("本次合成测试授权未能确认撤回，停止验收。")
    asyncio.run(asyncio.wait_for(_probe_mcp(helper, paired_environment, identity), timeout=90))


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
        for name in ("SKIP_HARD_CONSTRAINTS", "INVENTORY_MCP_ACCESS_TOKEN", "INVENTORY_MCP_PAIRING_ID"):
            environment.pop(name, None)

        url = f"http://127.0.0.1:{port}"
        with _start(copied, environment) as app:
            first_identity = _wait(url, app, work.run_id, work.root)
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
                    _paired_smoke(url, helper, environment, first_identity)
                    break
                time.sleep(1)
            else:
                raise RuntimeError("没有找到单文件版解包的 MCP。")
            if not (work.root / "inventory.db").is_file():
                raise RuntimeError("指定测试工作区没有建立账本。")

        with _start(copied, environment) as app:
            if _wait(url, app, work.run_id, work.root) != first_identity:
                raise RuntimeError("重启后账本实例身份改变。")
        if any(item.name != copied.name for item in drop.iterdir()):
            raise RuntimeError("运行时在被拷贝 exe 的旁边生成了文件。")
    print_status("Windows 单文件冒烟通过：隔离账套、首页、实际 MCP 授权前拒绝、批准后仅本账只读、撤回后拒绝、重启身份一致；GUI 渲染仍需人工确认。")


if __name__ == "__main__":
    configure_cli_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    args = parser.parse_args()
    smoke(args.exe.resolve(strict=True))
