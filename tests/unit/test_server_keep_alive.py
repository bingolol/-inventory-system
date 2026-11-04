"""#236：每一个服务启动入口都必须显式设 keep-alive 超时，且取值同口径。

缺陷本体：uvicorn 不指定 `timeout_keep_alive` 时落默认 **5 秒**——空闲 5 秒后服务端
单方面关掉那条池化连接，客户端下一次请求仍写在它上面，拿到的就是 `socket hang up`
（Playwright 报这个名，浏览器 fetch 报 net::ERR_/未定义错误）。前端 fetch 与
`page.request` 都复用连接池，而「一段纯 UI 操作后再取数」正常就超过 5 秒。

本用例是结构性锁，不是行为锁：它扫全仓启动入口，所以
- 新增一个启动入口而不设这项 → 直接红（原来就是这个漏法）；
- 已登记的缺口被修好却没删条目 → 也红（防过期）。
"""
import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TRUTH_FILE = "backend/main.py"
PROGRAMMATIC_FLAG = "timeout_keep_alive"
CLI_FLAG = "--timeout-keep-alive"

# 已知未覆盖的启动入口，按「相对路径 → 归属票」登记；修好后必须删掉条目，
# test_named_gaps_are_still_gaps 会盯着：条目指向的位置一旦已经设了这项，用例就红，
# 逼着清单跟着现实收口。
#
# 现在是空的——四条启动入口（backend/main.py、launcher.py、
# scripts/run_isolated_browser_tests.py、dev-backend.ps1）都已显式设这项，
# 全仓不留未覆盖入口。保持为空由 test_no_startup_gap_left_open 钉住：
# 谁新加一条不设 keep-alive 的入口，test_every_startup_entry_point_sets_keep_alive
# 直接红，除非他明确登记归属票，而登记本身又会因「清单没清空」红。
NAMED_GAPS: dict[str, str] = {}

# 全仓已知启动入口。少一条或多一条都会让上面两条用例红，所以这张清单不会和现实漂。
KNOWN_ENTRY_POINTS = frozenset({
    "backend/main.py",                                # python main.py（.bat 桌面路径）
    "launcher.py",                                    # PyInstaller 打包版 .exe 入口
    "scripts/run_isolated_browser_tests.py",          # e2e / CI 起服
    "dev-backend.ps1",                                # 开发手起 --reload
})

_SCAN_EXCLUDES = (".git", "node_modules", "__pycache__", "dist", ".agents", ".scratch", "ARCHIVE")
_SHELL_SUFFIXES = (".ps1", ".bat", ".cmd", ".sh")


def _iter_source_files():
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if any(part in _SCAN_EXCLUDES for part in rel.split("/")):
            continue
        if path.suffix == ".py" or path.suffix.lower() in _SHELL_SUFFIXES:
            yield rel, path


def _module_constants(tree: ast.Module) -> dict[str, int]:
    """模块级 `UPPER_NAME = <整数常量>`，用来把引用常量的写法还原成实际值。"""
    values: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        if not isinstance(value, ast.Constant) or not isinstance(value.value, int):
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id.isupper():
                values[target.id] = value.value
    return values


def _resolve_int(node: ast.AST, constants: dict[str, int]) -> int | None:
    """取该设置项的整数值：字面量、引用本模块常量，或包在 str() 里的同一形状。"""
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "str" and node.args:
        node = node.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _container_is_uvicorn_cli(node: ast.AST) -> bool:
    """列表/元组实参是不是 `-m uvicorn main:app` 这种命令行拼装。"""
    if not isinstance(node, (ast.List, ast.Tuple)):
        return False
    strings = [n.value for n in ast.walk(node)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return "uvicorn" in strings and "-m" in strings


def _cli_site(rel: str, container: ast.List | ast.Tuple, constants: dict[str, int]) -> dict:
    """把一段 `-m uvicorn ...` 的 argv 容器读成一个站点。"""
    elts = list(container.elts)
    flag_index = next((i for i, elt in enumerate(elts)
                       if isinstance(elt, ast.Constant) and elt.value == CLI_FLAG), None)
    following = elts[flag_index + 1] if flag_index is not None and flag_index + 1 < len(elts) else None
    return {
        "path": rel, "line": container.lineno, "kind": "uvicorn cli",
        "set": flag_index is not None,
        # 取 flag 后面那个元素的整数值：字面量、引用的模块常量、或包在 str() 里的同一形状
        "value": _resolve_int(following, constants) if following is not None else None,
    }


def _scan_python(rel: str, source: str) -> list[dict]:
    tree = ast.parse(source)
    constants = _module_constants(tree)
    sites: list[dict] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "uvicorn"):
            keyword = next((kw for kw in node.keywords if kw.arg == PROGRAMMATIC_FLAG), None)
            sites.append({
                "path": rel, "line": node.lineno, "kind": "uvicorn.run",
                "value": _resolve_int(keyword.value, constants) if keyword else None,
                "set": keyword is not None,
            })
            continue
        if not isinstance(node, ast.Call):
            continue
        # argv 既可能是先赋值再传，也可能直接内联在调用里，两种写法都要认
        for arg in list(node.args) + [kw.value for kw in node.keywords]:
            if _container_is_uvicorn_cli(arg):
                sites.append(_cli_site(rel, arg, constants))
    return sites


def _scan_shell(rel: str, text: str) -> list[dict]:
    """PowerShell / bat 里的 `python -m uvicorn ...` 也是启动入口，一行算一个站点。"""
    sites = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not re.search(r"[-/]m\s+uvicorn\b", line):
            continue
        # shell 引用不了 Python 常量，数值是写死的字面量——更要逐一对上口径，
        # 否则「设了但设成别的数」会一路绿到底，正是要防的漂法
        flag = re.search(re.escape(CLI_FLAG) + r"[= ]+(\d+)", line)
        sites.append({
            "path": rel, "line": lineno, "kind": "uvicorn cli (shell)",
            "set": flag is not None,
            "value": int(flag.group(1)) if flag else None,
        })
    return sites


def startup_sites() -> list[dict]:
    sites: list[dict] = []
    for rel, path in _iter_source_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        # 先按子串筛掉与启动无关的文件：全仓 AST 解析一遍要 30 秒以上，会把 quick 的预算吃掉一半
        if "uvicorn" not in text:
            continue
        if path.suffix == ".py":
            sites.extend(_scan_python(rel, text))
        else:
            sites.extend(_scan_shell(rel, text))
    return sites


def _truth_seconds() -> int:
    tree = ast.parse((REPO_ROOT / TRUTH_FILE).read_text(encoding="utf-8"))
    constants = _module_constants(tree)
    assert "KEEP_ALIVE_TIMEOUT_SECONDS" in constants, (
        f"{TRUTH_FILE} 里找不到模块级整数常量 KEEP_ALIVE_TIMEOUT_SECONDS，取值口径的锚点被移走了")
    return constants["KEEP_ALIVE_TIMEOUT_SECONDS"]


def test_scanner_actually_sees_every_known_entry_point():
    """正对照：每条已知入口都要真扫到站点，且总数对得上。

    这一条专门防「判据写错了、全仓一个站点都没扫到，于是『全部站点都合规』恒真」，
    以及「只认某种写法，另一个入口漏扫」——按入口计数，漏一条就红。
    """
    per_entry: dict[str, int] = {}
    for site in startup_sites():
        per_entry[site["path"]] = per_entry.get(site["path"], 0) + 1
    assert per_entry == {rel: 1 for rel in KNOWN_ENTRY_POINTS}, (
        f"启动入口站点数与预期不符（每条应恰好 1 个站点）：{per_entry}")


def test_every_startup_entry_point_sets_keep_alive():
    """每个启动入口都要显式设这项；不在已知缺口清单里的未设站点直接红。"""
    unset = [site for site in startup_sites() if not site["set"]]
    unlisted = sorted({f"{site['path']}:{site['line']} ({site['kind']})"
                       for site in unset if site["path"] not in NAMED_GAPS})
    assert not unlisted, (
        "以下服务启动入口没设 keep-alive 超时，会落 uvicorn 默认 5 秒，"
        "空闲后池化连接被服务端关闭、下一次请求吃 socket hang up（#236）：\n"
        + "\n".join(unlisted)
        + "\n要么显式设 timeout_keep_alive/--timeout-keep-alive，"
          "要么在 test_server_keep_alive.py 的 NAMED_GAPS 里登记归属票并说明为什么本轮不修。"
    )


def test_all_set_values_match_the_declared_constant():
    """已设的站点取值必须都等于 backend/main.py 里那一个口径，不许各写一个数。"""
    expected = _truth_seconds()
    drifted = [
        f"{site['path']}:{site['line']} ({site['kind']}) = {site['value']}，口径是 {expected}"
        for site in startup_sites()
        if site["set"] and site["value"] is not None and site["value"] != expected
    ]
    assert not drifted, "keep-alive 取值在多处漂了：\n" + "\n".join(drifted)


def test_no_startup_gap_left_open():
    """四条启动入口都已显式设这项，缺口清单必须是空的；同时证明扫描器真看得见这四条。

    NAMED_GAPS 空了以后，「所有站点都合规」这句话有没有意义，取决于站点是否真被扫到——
    所以这里把「已知入口清单」当断言的一部分：少一条就红，而不是让它空转成绿。
    """
    sites = startup_sites()
    found = {site["path"] for site in sites}
    assert found == KNOWN_ENTRY_POINTS, (
        f"启动入口清单与实际扫描结果不一致：少扫到 {KNOWN_ENTRY_POINTS - found}，"
        f"多出 {found - KNOWN_ENTRY_POINTS}（新增入口请一并设 keep-alive 并登记到这里）")
    unset = sorted(f"{site['path']}:{site['line']}" for site in sites if not site["set"])
    assert not unset, f"以下启动入口没设 keep-alive：{unset}"
    assert not NAMED_GAPS, (
        "全仓启动入口都已覆盖，NAMED_GAPS 应当是空的；"
        "往里加条目等于重新开启一份永久豁免清单（#236）")


def test_named_gaps_are_still_gaps():
    """过期防呆：登记过的缺口一旦被修好，必须把条目删掉，别让清单变成永久豁免。"""
    sites = startup_sites()
    for rel, ticket in NAMED_GAPS.items():
        matched = [site for site in sites if site["path"] == rel]
        assert matched, f"NAMED_GAPS 里登记的 {rel} 已经不是启动入口了，条目该删（{ticket}）"
        still_gap = [site for site in matched if not site["set"]]
        assert still_gap, (
            f"{rel} 已经设了 keep-alive，NAMED_GAPS 里的 {ticket} 条目过期，请删除（{ticket}）")
