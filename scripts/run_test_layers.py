"""测试分层入口：日常层（快）与合并层（全量）的统一命令。

分层纪律见 docs/规范/测试规范.md「分层执行策略」：
- quick 日常层：改完代码随手跑，约三到四分钟；
- full 合并层：进 master 后跑一次，红了当天修；
- last 修 bug 循环：只重跑上次失败的用例。

输出直接流到终端（不落盘、不接管道），失败时能立刻看到卡在哪条用例。
"""

import argparse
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


def main() -> int:
    parser = argparse.ArgumentParser(description="按分层纪律运行后端测试（quick 默认 / last / full）")
    parser.add_argument("layer", nargs="?", default="quick", choices=["quick", "last", "full"],
                        help="quick=日常层（默认），last=只重跑上次失败，full=全量合并层")
    parser.add_argument("extra", nargs="*", help="透传给 pytest 的额外参数，如 -k tax 或 --tb=short")
    options = parser.parse_args()

    if options.layer == "quick":
        return run_pytest("日常层 quick", [*QUICK_TARGETS, *options.extra])
    if options.layer == "full":
        return run_pytest("合并层 full", [*options.extra])
    # last：--lf 只认上次失败的用例；没有记录时直说，避免意外跑成全量
    if not has_last_failed():
        print("没有上次失败的记录（.pytest_cache 无 lastfailed）——没有可重跑的用例。", flush=True)
        print("先跑 quick 或 full 产生失败记录，或直接指定要跑的文件。", flush=True)
        return 2
    return run_pytest("重跑上次失败 last", ["--lf", *options.extra])


if __name__ == "__main__":
    sys.exit(main())
