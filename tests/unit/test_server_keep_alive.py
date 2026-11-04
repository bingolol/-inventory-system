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
import os
import re
import subprocess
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

# 范围由 git 决定，不自己 rglob 再手抄一份跳过目录名（见 _git_visible_files）。
# 语言过滤留在这儿：这是「哪些后缀可能是启动脚本」，不是豁免清单。
_SHELL_SUFFIXES = (".ps1", ".bat", ".cmd", ".sh")
_SCANNED_SUFFIXES = frozenset({".py"} | set(_SHELL_SUFFIXES))


def _git_visible_files(root: Path) -> list[str]:
    """git 眼里的文件清单：已跟踪的 + 未跟踪但没被 .gitignore 排除的。

    为什么不能自己 rglob：仓库里的历史备份目录（`.gitignore:138` 的 `.rollback_backup/`，
    c2–c7 各阶段的脚本备份）里有当年启 uvicorn 的一次性脚本，rglob 会把它们当现役启动入口
    报红；而 CI 的干净检出里根本没有这些文件——于是「同一份代码，有的机器绿、有的机器红」。
    一条只在部分机器变红的护栏本身就是缺陷发生器，不是环境脏。

    取 `--cached --others --exclude-standard` 三个开关一起用，两个方向都不能少：
    - 排除 ignored 项 → 修掉上面那个假红，且新增的备份目录自动跟着排除，不必回来加名单；
    - 保留未跟踪的新文件 → 否则「有人新加一条不设 keep-alive 的启动脚本」这条正对照
      会因为新文件根本没被扫到而空转成绿，等于把护栏关掉还报通过。

    git 不可用或调用失败时必须炸，不能退化成空清单：空清单会让下面所有断言恒真。
    """
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z",
         "--cached", "--others", "--exclude-standard"],
        capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"git ls-files 失败，无法确定启动入口的扫描范围（宁可炸也不空扫）：{result.stderr.strip()}")
    return [rel for rel in result.stdout.split("\0") if rel]


def _iter_source_files(root: Path):
    """按 git 清单产出 (相对路径, 绝对路径)，只留可能是启动脚本的后缀。"""
    for rel in sorted(_git_visible_files(root)):
        if Path(rel).suffix.lower() not in _SCANNED_SUFFIXES:
            continue
        path = root / rel
        if not path.is_file():  # 已跟踪但工作区里已删除
            continue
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


def startup_sites(root: Path = REPO_ROOT) -> list[dict]:
    sites: list[dict] = []
    for rel, path in _iter_source_files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        # 先按子串筛掉与启动无关的文件：全仓 AST 解析一遍要 30 秒以上，会把 quick 的预算吃掉一半
        if "uvicorn" not in text:
            continue
        if path.suffix == ".py":
            sites.extend(_scan_python(rel, text))
        else:
            sites.extend(_scan_shell(rel, text))
    return sites


def test_ignored_startup_script_stays_out_of_scan_scope():
    """被 .gitignore 排除的启动脚本不许进扫描范围——这次回归的本体。

    主目录里有 `.rollback_backup/`（gitignore 命中），里面留着当年启 uvicorn 的一次性脚本；
    按文件系统枚举会把它们当现役启动入口报红，而 CI 的干净检出没有这些文件，
    于是同一份代码「主目录红、CI 绿」。范围只认 git，不认手抄的目录名清单，
    下一个备份目录出现时也不需要回来加跳过项。

    自己造一个命中 ignore 规则的文件来测，不依赖本机恰好存在历史备份目录：
    CI 干净检出里同样测得到。用 `tmp_*.py` 这条规则（.gitignore:55）。
    """
    rel = f"tmp_probe236_{os.getpid()}.py"
    probe = REPO_ROOT / rel
    probe.write_text(
        'import subprocess, sys\n'
        'subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", "8000"])\n',
        encoding="utf-8")
    try:
        ignored = subprocess.run(["git", "-C", str(REPO_ROOT), "check-ignore", "-q", "--", rel],
                                 capture_output=True, text=True, encoding="utf-8", check=False)
        assert ignored.returncode == 0, (
            f"仓库根已没有能匹配 {rel} 的 .gitignore 规则，这条用例失去被测对象；"
            "请把 probe 文件名改成仍被忽略的形状，别把它删掉了事")
        assert rel not in set(_git_visible_files(REPO_ROOT)), (
            "被忽略的文件进了扫描范围：主目录里的历史备份目录会被当成现役启动入口，"
            "CI 干净检出却没这文件——护栏会在部分机器上假红")
        assert not [site for site in startup_sites() if site["path"] == rel], (
            "被忽略的一次性脚本仍被当成现役启动入口报了出来")
    finally:
        probe.unlink(missing_ok=True)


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
