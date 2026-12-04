"""测试分层入口：日常层（快）与合并层（全量）的统一命令。

分层纪律见 docs/规范/测试规范.md「分层执行策略」：
- quick 日常层：改完代码随手跑，预算 6 分钟（纪律 7），实测注见规范；
- affected 受影响层：按改动文件静态 import 闭包选靶，只跑受影响的测试；
  映射规则与盲区见 affected_selection.py 与测试规范「受影响选靶」节；
  `--from-git <基点>` 模式按分支 diff 自动取改动文件，是合并门禁（纪律 6）；
- full 合并层：删除/重构/护栏票合并前跑（纪律 6 三类例外）；
- e2e 界面层：手动运行自隔离 Playwright，不挂进 full；
- last 修 bug 循环：只重跑上次失败的用例。

quick/full 走 pytest-xdist 多进程并行（last 用例少不并行）：quick 用默认 load
分发；full 用 loadscope 按类分组分发，保住类内场景链（如税场景 test_01→test_04）
的建数顺序。每进程有独立 OwnedTestWorkspace 工作区，互不串扰；默认值写在透传
参数之前，`quick -n 0` / `full -n 0` 可强制串行。

full 在 pytest 之后追加前端整套单元测试门禁（vitest，靶子由 vite.config 的
include 限定为 tests/unit/**，不含 e2e）。缺 npm 或缺 frontend/node_modules 时
报错退出非 0 并打印补救命令，绝不静默跳过——静默跳过正是 #174 后前端单测红
能在 master 上活下来的根因（CI 只点名跑个别文件，quick 又不含 vitest）。

输出直接流到终端（不落盘、不接管道），失败时能立刻看到卡在哪条用例。
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_ROOT = ROOT / "frontend"
QUICK_TARGETS = ["tests/unit", "tests/guard", "tests/invariants", "tests/property"]
LAST_FAILED_CACHE = ROOT / ".pytest_cache" / "v" / "cache" / "lastfailed"
sys.path.insert(0, str(ROOT / "scripts"))
from affected_selection import build_graph, compute_impact  # noqa: E402


def has_last_failed() -> bool:
    """全绿时 pytest 也会留下空的 lastfailed 文件，必须看内容而不是只看存在。"""
    if not LAST_FAILED_CACHE.exists():
        return False
    try:
        return bool(json.loads(LAST_FAILED_CACHE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False


def run_pytest(label: str, pytest_args: list[str]) -> int:
    started = time.monotonic()
    result = subprocess.run([sys.executable, "-m", "pytest", *pytest_args])
    elapsed = time.monotonic() - started
    verdict = "通过" if result.returncode == 0 else "有失败"
    print(f"\n[test_layers] {label} 耗时 {int(elapsed // 60)}分{int(elapsed % 60):02d}秒：{verdict}", flush=True)
    return result.returncode


def frontend_gate_fail(reason: str, fix: str) -> int:
    """前端门禁的依赖缺失出口：报错 + 补救命令 + 非 0，绝不静默跳过（G-05 同口径）。"""
    print(f"\n[test_layers] 前端单测门禁：{reason}", file=sys.stderr, flush=True)
    print(f"[test_layers] 补救：{fix}", file=sys.stderr, flush=True)
    print("[test_layers] 本门禁不允许缺依赖时装绿跳过——静默跳过就是前端单测红能在 master "
          "活下来的根因。", file=sys.stderr, flush=True)
    return 1


def run_frontend_unit_tests() -> int:
    """合并层前端单测门禁：整套 vitest（vite.config 的 include 限定 tests/unit/**，不含 e2e）。

    实测约 13 秒（2026-11 本机 47 文件 257 条），只加进步骤、不改 quick 预算。
    输出直接流到终端，不落盘不接管道（开发规范 AP-26）。
    """
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        return frontend_gate_fail(
            "找不到 npm（Node.js 未安装或不在 PATH）。",
            "安装 Node.js LTS（如 winget install OpenJS.NodeJS.LTS）并确认 `npm --version` 可用后重跑 full",
        )
    if not (FRONTEND_ROOT / "node_modules" / "vitest").exists():
        return frontend_gate_fail(
            "frontend/node_modules 缺 vitest（新 worktree 里 node_modules 常完全不存在，不是主目录的 junction）。",
            "cd frontend && npm install --prefer-offline（约 1–2 分钟）后重跑 full",
        )
    started = time.monotonic()
    result = subprocess.run([npm, "run", "test"], cwd=FRONTEND_ROOT)
    elapsed = time.monotonic() - started
    verdict = "通过" if result.returncode == 0 else "有失败"
    print(f"\n[test_layers] 合并层 前端单测 vitest 耗时 {elapsed:.0f}秒：{verdict}", flush=True)
    return result.returncode


def run_e2e_tests(arguments: list[str]) -> int:
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_isolated_browser_tests.py"), *arguments],
        cwd=ROOT,
    )
    elapsed = time.monotonic() - started
    verdict = "通过" if result.returncode == 0 else "有失败"
    print(f"\n[test_layers] 界面层 e2e 耗时 {int(elapsed // 60)}分{int(elapsed % 60):02d}秒：{verdict}", flush=True)
    return result.returncode


LAYERS = ("quick", "affected", "last", "full", "e2e")


def resolve_changed_from_git(base: str) -> tuple[list[str], list[str], list[str], list[str]]:
    """分支 diff → (代码与测试改动[存在的], frontend 改动, 已删除文件, 与测试无关的文件)。

    已删除按 `--diff-filter=D` 精确判（不能用「磁盘上不存在」判——docs 等无关文件
    在干净检出里也不存在）；删除文件不进选靶（没有 importer 可命中，其覆盖证据按
    纪律 6 的三类例外由 full 兜底），但必须列出来提示人工确认票型。
    docs 等无关文件不进测试选靶，调用方打印数量，不静默。
    """
    def diff(filter_arg=None):
        cmd = ["git", "diff", "--name-only"]
        if filter_arg:
            cmd.append(filter_arg)
        cmd.append(f"{base}...HEAD")
        out = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
        if out.returncode != 0:
            raise SystemExit(f"git diff {base}...HEAD 失败：{out.stderr.strip()}")
        return [line.strip().replace("\\", "/") for line in out.stdout.splitlines() if line.strip()]

    all_changed = diff()
    deleted = diff("--diff-filter=D")
    frontend = [c for c in all_changed if c.startswith("frontend/")]
    deleted = [c for c in deleted if c not in frontend]
    code_and_tests = [
        c for c in all_changed
        if c not in frontend and c not in deleted
        and c.startswith(("backend/", "mcp_server/", "tests/"))
    ]
    ignored = [c for c in all_changed
               if c not in frontend and c not in deleted and c not in code_and_tests]
    return code_and_tests, frontend, deleted, ignored


def run_affected(changed_args: list[str]) -> int:
    """受影响层：静态 import 闭包选靶。参数是改动文件（相对仓库根或绝对路径）。

    与 quick/full 不同，affected 后面跟的是改动文件列表而非 pytest 透传；
    地基改动（命中过半或 conftest）转跑 quick——选靶等价全量时没有意义。
    `--from-git <基点>` 模式自动取该基点到 HEAD 的改动文件（合并门禁用），
    frontend 改动追加跑整套 vitest（约 12 秒，不选靶）。
    """
    frontend_changed: list[str] = []
    if changed_args and changed_args[0] == "--from-git":
        if len(changed_args) != 2:
            raise SystemExit(
                "用法：python scripts/run_test_layers.py affected --from-git <基点>\n"
                "例：python scripts/run_test_layers.py affected --from-git master"
            )
        code_changed, frontend_changed, deleted, ignored = resolve_changed_from_git(changed_args[1])
        if ignored:
            print(f"[test_layers] 与测试无关的改动 {len(ignored)} 个文件（不进选靶）："
                  + ", ".join(ignored[:5]) + ("…" if len(ignored) > 5 else ""), flush=True)
        if deleted:
            print(f"[test_layers] 分支含 {len(deleted)} 个已删除文件（不进选靶）：\n"
                  + "\n".join(f"  - {d}" for d in deleted), flush=True)
            print("[test_layers] 若本票属删除/重构/护栏类，按纪律 6 合并前仍须跑 full 全绿——"
                  "affected 对删除票会漏靶。", flush=True)
        if not code_changed:
            if frontend_changed:
                print(f"[test_layers] 无 backend/tests 改动，前端改动 {len(frontend_changed)} 个文件——跑 vitest。", flush=True)
                return run_frontend_unit_tests()
            print("[test_layers] 分支没有 backend/mcp_server/tests/frontend 改动（仅文档等）——无需跑测试。", flush=True)
            return 0
        changed_args = code_changed

    if not changed_args:
        raise SystemExit(
            "affected 层需要至少一个改动文件：\n"
            "  python scripts/run_test_layers.py affected backend/cost_engine.py\n"
            "  python scripts/run_test_layers.py affected --from-git master\n"
            "多个文件用空格分隔。affected 只认 backend/mcp_server 代码与 tests 文件，"
            "不支持 pytest 透传参数。"
        )
    changed = []
    for arg in changed_args:
        rel = arg.replace("\\", "/") if not os.path.isabs(arg) \
            else os.path.relpath(os.path.abspath(arg), ROOT).replace("\\", "/")
        if not (ROOT / rel).exists():
            raise SystemExit(f"改动文件不存在：{arg}（解析为 {rel}）")
        changed.append(rel)

    graph = build_graph(ROOT)
    impact = compute_impact(graph, changed_args)
    print(f"[test_layers] affected 改动：{', '.join(impact.changed)}", flush=True)
    if impact.is_ground:
        print(f"[test_layers] {impact.ground_reason}", flush=True)
        pytest_rc = run_pytest("日常层 quick（地基改动转跑）", [*QUICK_TARGETS, "-n", "auto"])
    else:
        print(f"[test_layers] 受影响模块 {len(impact.affected_modules)} 个，"
              f"命中测试文件 {len(impact.test_files)}/{graph.test_count} 个", flush=True)
        if not impact.test_files:
            print("[test_layers] 没有任何测试 import 本次改动——新增未接线文件？"
                  "确认无误后请跑 quick 兜底。", flush=True)
            pytest_rc = 0
        else:
            print("[test_layers] 选靶是静态 import 分析：动态 import、monkeypatch 间接依赖"
                  "不在射程；收口仍跑 quick。", flush=True)
            # loadscope 与 full 同口径：命中集常含 integration 的类内场景链（test_01→test_04），
            # load 分发会把类打散成缺前置数据的假红。
            pytest_rc = run_pytest("受影响层 affected",
                                   [*impact.test_files, "-n", "auto", "--dist", "loadscope"])
    if frontend_changed:
        print(f"[test_layers] 追加前端单测门禁（{len(frontend_changed)} 个前端文件改动）。", flush=True)
        return pytest_rc or run_frontend_unit_tests()
    return pytest_rc


def parse_layer_args(argv: list[str]) -> tuple[str, list[str]]:
    """首参必须是层名，其余按原顺序透传给 pytest；e2e 层透传给自隔离浏览器入口。

    e2e 参数示例：`e2e base` 或 `e2e products.spec.js`，不是 pytest 参数。

    不用 argparse：pytest 的 -k / --tb 不是本脚本定义的参数，parse_args 会把文档里的
    `quick -k tax` 判成 unrecognized arguments；parse_known_args 虽放行，却把 -k 归为
    未知名、tax 归为位置参数，顺序打乱后 pytest 会把 tax 当文件路径收集。
    """
    if argv and argv[0] in ("-h", "--help"):
        raise SystemExit(__doc__)
    if not argv:
        return "quick", []
    layer, *pytest_args = argv
    if layer not in LAYERS:
        raise SystemExit(
            f"未知分层「{layer}」。层名要写在最前面，可选：{' / '.join(LAYERS)}；"
            "其余参数原样透传给 pytest，如 quick -k tax。"
        )
    return layer, pytest_args


def main() -> int:
    layer, pytest_args = parse_layer_args(sys.argv[1:])
    if layer == "quick":
        return run_pytest("日常层 quick", [*QUICK_TARGETS, "-n", "auto", *pytest_args])
    if layer == "affected":
        return run_affected(pytest_args)
    if layer == "full":
        # 两步都跑再合并退出码：pytest 红了也要看到前端单测的状态，反之亦然
        pytest_rc = run_pytest("合并层 full", ["-n", "auto", "--dist", "loadscope", *pytest_args])
        frontend_rc = run_frontend_unit_tests()
        return pytest_rc or frontend_rc
    if layer == "e2e":
        return run_e2e_tests(pytest_args)
    # last：--lf 只认上次失败的用例；没有记录时直说，避免意外跑成全量
    if not has_last_failed():
        print("没有上次失败的记录（.pytest_cache 无 lastfailed）——没有可重跑的用例。", flush=True)
        print("先跑 quick 或 full 产生失败记录，或直接指定要跑的文件。", flush=True)
        return 2
    return run_pytest("重跑上次失败 last", ["--lf", *pytest_args])


if __name__ == "__main__":
    sys.exit(main())
