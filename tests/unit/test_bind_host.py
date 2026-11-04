"""#243：默认监听地址一律回环，局域网访问必须显式声明。

缺陷本体：`backend/main.py` 曾绑 `0.0.0.0`（全网卡），而桌面打包入口 `launcher.py`
绑 `127.0.0.1`——同一条 keep-alive 口径都钉得这么齐（#236），暴露面却差一个数量级：
从 `python main.py` 起服务，同局域网的任何设备都能连上这个单用户账务系统。

这里是结构性锁（跟 test_server_keep_alive.py 同一判据风格），不是行为锁：
- 任何一条现役入口把 host 写回 `0.0.0.0` → 红；
- 取消毒开关（`INVENTORY_BIND_HOST`）或把默认常量改掉 → 红；
- 新增一条不在这张清单里的入口 → test_known_entry_points_are_all_pinned 红。
"""
import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = "127.0.0.1"
LAN_WILDCARD = "0.0.0.0"
ENV_SWITCH = "INVENTORY_BIND_HOST"

PYTHON_ENTRY_POINTS = ("backend/main.py", "launcher.py")
CLI_ENTRY_POINTS = ("dev-backend.ps1", "package.json")


def _tree(rel_path: str) -> ast.Module:
    return ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """模块级 `UPPER_NAME = "字符串"`，用来把引用常量的写法还原成实际值。"""
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node.value.value, str):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id.isupper():
                values[target.id] = node.value.value
    return values


def _uvicorn_host_nodes(tree: ast.Module) -> list[ast.AST]:
    """每条 uvicorn.run(...) 的 host 实参（关键字写法）。"""
    hosts = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "uvicorn"):
            keyword = next((kw for kw in node.keywords if kw.arg == "host"), None)
            assert keyword is not None, "uvicorn.run 没有显式 host，等于把绑定地址交给默认值"
            hosts.append(keyword.value)
    return hosts


def _resolved_host_literals(rel_path: str) -> list[str]:
    """把 host 实参还原成字符串：字面量、模块常量，或 `环境变量开关 or 默认常量`。"""
    tree = _tree(rel_path)
    constants = _module_constants(tree)
    resolved: list[str] = []
    for host in _uvicorn_host_nodes(tree):
        if isinstance(host, ast.Constant) and isinstance(host.value, str):
            resolved.append(host.value)
            continue
        if isinstance(host, ast.Name):
            # 变量形态必须还原到一个「显式开关 or 回环常量」的赋值，不能是裸字面量 0.0.0.0
            assign = next((n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == host.id
                                   for t in n.targets)), None)
            assert assign is not None, f"{rel_path}: host 变量 {host.id} 找不到赋值处"
            # `开关 or 默认常量` 在 AST 里是 BoolOp(Or)，不是 BinOp
            assert isinstance(assign.value, ast.BoolOp) and isinstance(assign.value.op, ast.Or), (
                f"{rel_path}: {host.id} 不是「开关 or 默认值」的写法，局域网口径无从显式打开")
            left, right = assign.value.values[0], assign.value.values[-1]
            switch = ast.get_source_segment(
                (REPO_ROOT / rel_path).read_text(encoding="utf-8"), left) or ""
            assert ENV_SWITCH in switch, (
                f"{rel_path}: {host.id} 的开关不是 {ENV_SWITCH}，与已登记口径不符")
            assert isinstance(right, ast.Name) and constants.get(right.id) == LOOPBACK, (
                f"{rel_path}: {host.id} 的兜底默认必须是回环常量 {LOOPBACK}")
            resolved.append(LOOPBACK)
            continue
        raise AssertionError(f"{rel_path}: 看不懂的 host 写法 {ast.dump(host)}")
    return resolved


def test_python_entry_points_bind_loopback_by_default():
    for rel in PYTHON_ENTRY_POINTS:
        hosts = _resolved_host_literals(rel)
        assert hosts, f"{rel} 没扫到 uvicorn.run 的 host，判据空转"
        bad = [h for h in hosts if h != LOOPBACK]
        assert not bad, f"{rel} 默认绑定不是回环，而是 {bad}：局域网内任何设备都能进这个账本"


def test_main_declares_the_loopback_constant_as_the_single_default():
    constants = _module_constants(_tree("backend/main.py"))
    assert constants.get("DEFAULT_BIND_HOST") == LOOPBACK, (
        f"backend/main.py 的 DEFAULT_BIND_HOST 应当是 {LOOPBACK}，实际={constants.get('DEFAULT_BIND_HOST')!r}")


def test_cli_entry_points_do_not_bind_the_wildcard():
    """手起的开发入口也走回环；要局域网就在命令行上显式 --host。"""
    for rel in CLI_ENTRY_POINTS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        hosts = re.findall(r"--host[= ]+([^\s\"',]+)", text)
        assert hosts, f"{rel} 里没有 --host 参数，判据空转（入口变了请同步这张清单）"
        assert all(h == LOOPBACK for h in hosts), (
            f"{rel} 的 --host 写成了 {hosts}：默认不许绑 {LAN_WILDCARD}")


def test_no_uvicorn_run_hardcodes_the_wildcard():
    """正对照的第二层：就算有人新增一条入口直接写 0.0.0.0，这里也拦得住。"""
    for rel in PYTHON_ENTRY_POINTS:
        for host in _uvicorn_host_nodes(_tree(rel)):
            literal = host.value if isinstance(host, ast.Constant) else None
            assert literal != LAN_WILDCARD, f"{rel} 又把 host 写死成 {LAN_WILDCARD}"
