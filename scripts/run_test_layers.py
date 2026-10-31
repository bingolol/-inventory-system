"""测试分层入口：日常层（快）与合并层（全量）的统一命令。

分层纪律见 docs/规范/测试规范.md「分层执行策略」：
- quick 日常层：改完代码随手跑，预算 6 分钟（纪律 7），实测注见规范；
- full 合并层：业务票进 master 后跑一次，删除/重构/护栏票合并前跑（纪律 6），红了当天修；
- last 修 bug 循环：只重跑上次失败的用例。

quick/full 走 pytest-xdist 多进程并行（last 用例少不并行）：quick 用默认 load
分发；full 用 loadscope 按类分组分发，保住类内场景链（如税场景 test_01→test_04）
的建数顺序。每进程有独立 OwnedTestWorkspace 工作区，互不串扰；默认值写在透传
参数之前，`quick -n 0` / `full -n 0` 可强制串行。

输出直接流到终端（不落盘、不接管道），失败时能立刻看到卡在哪条用例。
"""

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUICK_TARGETS = ["tests/unit", "tests/guard", "tests/invariants"]
LAST_FAILED_CACHE = ROOT / ".pytest_cache" / "v" / "cache" / "lastfailed"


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


LAYERS = ("quick", "last", "full")


def parse_layer_args(argv: list[str]) -> tuple[str, list[str]]:
    """首参必须是层名，其余按原顺序透传给 pytest。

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
    if layer == "full":
        return run_pytest("合并层 full", ["-n", "auto", "--dist", "loadscope", *pytest_args])
    # last：--lf 只认上次失败的用例；没有记录时直说，避免意外跑成全量
    if not has_last_failed():
        print("没有上次失败的记录（.pytest_cache 无 lastfailed）——没有可重跑的用例。", flush=True)
        print("先跑 quick 或 full 产生失败记录，或直接指定要跑的文件。", flush=True)
        return 2
    return run_pytest("重跑上次失败 last", ["--lf", *pytest_args])


if __name__ == "__main__":
    sys.exit(main())
